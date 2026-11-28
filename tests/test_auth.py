"""Token handling: when to refresh, rotation, serialisation, session end."""

import asyncio
import random
from typing import Any

import pytest

from custom_components.ckw_energy.auth import (
    ACCESS_TOKEN_MARGIN_SECONDS,
    TokenManager,
    stamp_token,
)
from custom_components.ckw_energy.errors import (
    CircuitOpenError,
    CkwAuthError,
    CkwForbiddenError,
    CkwTransientError,
)
from custom_components.ckw_energy.limiter import LimiterSettings, RequestLimiter

START = 1_800_000_000.0


class FakeClock:
    def __init__(self) -> None:
        self.now = START
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Keycloak:
    """A fake token endpoint with rotating refresh tokens."""

    def __init__(self) -> None:
        self.valid_refresh_token = "refresh-0"
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self.refresh_expires_in: int | None = 1800

    async def refresh(self, token: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(token["refresh_token"])
        await asyncio.sleep(0)
        if self.fail_with is not None:
            raise self.fail_with
        if token["refresh_token"] != self.valid_refresh_token:
            raise CkwAuthError("refresh token rejected")
        number = len(self.calls)
        self.valid_refresh_token = f"refresh-{number}"
        answer: dict[str, Any] = {
            "access_token": f"access-{number}",
            "refresh_token": self.valid_refresh_token,
            "expires_in": 300,
        }
        if self.refresh_expires_in is not None:
            answer["refresh_expires_in"] = self.refresh_expires_in
        return {**token, **answer}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def keycloak() -> Keycloak:
    return Keycloak()


def make(
    clock: FakeClock, keycloak: Keycloak, **token: Any
) -> tuple[TokenManager, list[dict[str, Any]], RequestLimiter]:
    limiter = RequestLimiter(
        LimiterSettings(), clock=clock, sleep=clock.sleep, rng=random.Random(7)
    )
    stored: list[dict[str, Any]] = []
    start = {
        "access_token": "access-0",
        "refresh_token": "refresh-0",
        "expires_at": clock.now + 300,
        "refresh_expires_at": clock.now + 1800,
    }
    start.update(token)
    manager = TokenManager(
        start,
        refresh=keycloak.refresh,
        persist=stored.append,
        limiter=limiter,
        clock=clock,
    )
    return manager, stored, limiter


def test_stamp_token_adds_absolute_times() -> None:
    stamped = stamp_token({"expires_in": 300, "refresh_expires_in": 1800}, START)
    assert stamped["expires_at"] == START + 300
    assert stamped["refresh_expires_at"] == START + 1800
    assert stamped["refreshed_at"] == START


@pytest.mark.parametrize("value", [None, 0, "0", "soon"])
def test_stamp_token_unknown_session_lifetime(value: Any) -> None:
    token: dict[str, Any] = {"expires_in": "300"}
    if value is not None:
        token["refresh_expires_in"] = value
    stamped = stamp_token(token, START)
    assert stamped["expires_at"] == START + 300
    assert stamped["refresh_expires_at"] is None


def test_stamp_token_does_not_change_its_input() -> None:
    token = {"expires_in": 300}
    stamp_token(token, START)
    assert token == {"expires_in": 300}


async def test_valid_access_token_is_used_without_a_request(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak)
    assert await manager.async_get_access_token() == "access-0"
    assert keycloak.calls == []
    assert stored == []


async def test_access_token_is_replaced_before_the_longest_pause_could_outlive_it(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, _, limiter = make(clock, keycloak)
    margin = ACCESS_TOKEN_MARGIN_SECONDS + limiter.settings.pause_max
    clock.now = START + 300 - margin - 1
    assert await manager.async_get_access_token() == "access-0"
    clock.now = START + 300 - margin + 1
    assert await manager.async_get_access_token() == "access-1"
    assert keycloak.calls == ["refresh-0"]


async def test_rotated_refresh_token_is_persisted_before_listeners_run(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak)
    seen: list[str] = []
    manager.add_listener(lambda: seen.append(stored[-1]["refresh_token"]))

    await manager.async_refresh()

    assert [item["refresh_token"] for item in stored] == ["refresh-1"]
    assert seen == ["refresh-1"]
    assert manager.token["refresh_token"] == "refresh-1"
    assert manager.token["access_token"] == "access-1"
    assert stored[0]["expires_at"] == clock.now + 300
    assert manager.session_expires_at == clock.now + 1800

    # The next refresh uses the rotated token, never the old one again.
    await manager.async_refresh()
    assert keycloak.calls == ["refresh-0", "refresh-1"]
    assert [item["refresh_token"] for item in stored] == ["refresh-1", "refresh-2"]


async def test_concurrent_callers_cause_one_refresh(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak, expires_at=START - 1)
    tokens = await asyncio.gather(*(manager.async_get_access_token() for _ in range(5)))
    assert set(tokens) == {"access-1"}
    assert keycloak.calls == ["refresh-0"]
    assert len(stored) == 1


async def test_forced_refreshes_are_serialised_and_each_uses_the_newest_token(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, _, _ = make(clock, keycloak)
    await asyncio.gather(manager.async_refresh(), manager.async_refresh())
    assert keycloak.calls == ["refresh-0", "refresh-1"]


async def test_refreshes_are_paced_but_do_not_use_the_data_budget(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, _, limiter = make(clock, keycloak)
    await manager.async_refresh()
    await manager.async_refresh()
    assert len(clock.sleeps) == 1
    assert 5.0 <= clock.sleeps[0] <= 20.0
    assert limiter.data_requests_last_day() == 0


async def test_expired_session_needs_no_request_to_fail(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak)
    clock.now = START + 1801
    assert manager.session_remaining == pytest.approx(-1)
    with pytest.raises(CkwAuthError):
        await manager.async_refresh()
    assert keycloak.calls == []
    assert stored == []


async def test_missing_refresh_token_is_an_auth_error(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, _, _ = make(clock, keycloak, refresh_token="", expires_at=0)
    with pytest.raises(CkwAuthError):
        await manager.async_get_access_token()
    assert keycloak.calls == []


async def test_rejected_refresh_keeps_the_old_token_and_stores_the_rejection(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak)
    keycloak.valid_refresh_token = "someone-else-rotated-it"
    with pytest.raises(CkwAuthError):
        await manager.async_refresh()
    assert manager.token["refresh_token"] == "refresh-0"
    assert manager.rejected
    # The mark goes into the config entry with the unchanged token ...
    assert len(stored) == 1
    assert stored[0]["refresh_token"] == "refresh-0"
    assert stored[0]["rejected"] is True

    # ... so a manager built from it after a restart sends nothing.
    sent = len(keycloak.calls)
    restarted = TokenManager(
        stored[0],
        refresh=keycloak.refresh,
        persist=stored.append,
        limiter=RequestLimiter(clock=clock, sleep=clock.sleep),
        clock=clock,
    )
    with pytest.raises(CkwAuthError):
        await restarted.async_refresh()
    with pytest.raises(CkwAuthError):
        await restarted.async_get_access_token()
    assert len(keycloak.calls) == sent


def test_stamp_token_leaves_out_what_is_not_needed() -> None:
    stamped = stamp_token(
        {
            "access_token": "a",
            "id_token": "holds name and e-mail",
            "session_state": "keycloak-session-id",
            "expires_in": 300,
        },
        1000.0,
    )
    assert "id_token" not in stamped
    assert "session_state" not in stamped
    assert stamped["expires_at"] == 1300.0


async def test_answer_without_access_token_is_an_auth_error(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    async def refresh(token: dict[str, Any]) -> dict[str, Any]:
        return {**token, "access_token": ""}

    manager, stored, _ = make(clock, keycloak)
    manager._refresh = refresh
    with pytest.raises(CkwAuthError):
        await manager.async_refresh()
    # Nothing new was stored, only the mark that this session is over.
    assert [item["access_token"] for item in stored] == ["access-0"]
    assert stored[0]["rejected"] is True


async def test_transient_failure_is_retried_by_the_limiter(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak)
    keycloak.fail_with = CkwTransientError("503")

    async def recover(seconds: float) -> None:
        keycloak.fail_with = None
        await clock.sleep(seconds)

    manager._limiter._sleep = recover
    await manager.async_refresh()
    assert keycloak.calls == ["refresh-0", "refresh-0"]
    assert len(stored) == 1


async def test_a_403_on_refresh_stops_everything(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, _, limiter = make(clock, keycloak)
    keycloak.fail_with = CkwForbiddenError("403")
    with pytest.raises(CkwForbiddenError):
        await manager.async_refresh()
    keycloak.fail_with = None
    with pytest.raises(CircuitOpenError):
        await manager.async_refresh()
    assert limiter.blocked_until is not None
    assert len(keycloak.calls) == 1


async def test_unknown_session_lifetime(clock: FakeClock, keycloak: Keycloak) -> None:
    keycloak.refresh_expires_in = None
    manager, _, _ = make(clock, keycloak, refresh_expires_at=None)
    assert manager.session_expires_at is None
    assert manager.session_remaining is None
    await manager.async_refresh()
    assert manager.session_expires_at is None


# --- does a refresh move the end of the session? --------------------------------


def previous_token(end: float, **extra: Any) -> dict[str, Any]:
    return {"refresh_expires_at": end, "refreshed_at": START, **extra}


def test_first_token_says_nothing_about_the_session_end() -> None:
    assert stamp_token({"refresh_expires_in": 1800}, START)["session_end_fixed"] is None


def test_session_end_that_moves_along_is_not_fixed() -> None:
    # Refreshed 1000 s later, 1800 s again: the end moved by 1000 s.
    stamped = stamp_token(
        {"refresh_expires_in": 1800}, START + 1000, previous_token(START + 1800)
    )
    assert stamped["session_end_fixed"] is False


def test_session_end_that_stays_is_fixed() -> None:
    # A day later CKW reports a day less: the same end.
    month = 30 * 86400
    stamped = stamp_token(
        {"refresh_expires_in": month - 86400},
        START + 86400,
        previous_token(START + month),
    )
    assert stamped["session_end_fixed"] is True


@pytest.mark.parametrize("known", [None, True, False])
def test_refreshes_close_together_keep_the_earlier_verdict(known: bool | None) -> None:
    stamped = stamp_token(
        {"refresh_expires_in": 1795},
        START + 5,
        previous_token(START + 1800, session_end_fixed=known),
    )
    assert stamped["session_end_fixed"] is known


async def test_manager_reports_a_fixed_session_end(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    manager, stored, _ = make(clock, keycloak, refreshed_at=START)
    assert manager.session_end_fixed is False  # not known yet
    clock.now += 600
    keycloak.refresh_expires_in = 1200  # the end did not move
    await manager.async_refresh()
    assert manager.session_end_fixed is True
    assert stored[-1]["session_end_fixed"] is True


async def test_rejected_refresh_token_is_not_sent_again(
    clock: FakeClock, keycloak: Keycloak
) -> None:
    keycloak.valid_refresh_token = "rotated-elsewhere"
    manager, _, _ = make(clock, keycloak, expires_at=clock.now - 1)
    with pytest.raises(CkwAuthError):
        await manager.async_refresh()
    with pytest.raises(CkwAuthError):
        await manager.async_refresh()
    with pytest.raises(CkwAuthError):
        await manager.async_get_access_token()
    assert keycloak.calls == ["refresh-0"]


async def test_next_caller_waits_for_the_answer_a_cancelled_refresh_left_behind(
    clock: FakeClock,
) -> None:
    """After a cancelled refresh nobody sends the old refresh token again."""
    answer = asyncio.Event()
    sent: list[str] = []

    async def refresh(token: dict[str, Any]) -> dict[str, Any]:
        sent.append(token["refresh_token"])
        await answer.wait()
        return {
            **token,
            "access_token": f"access-{len(sent)}",
            "refresh_token": f"refresh-{len(sent)}",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        }

    stored: list[dict[str, Any]] = []
    manager = TokenManager(
        {"access_token": "access-0", "refresh_token": "refresh-0", "expires_at": 0},
        refresh=refresh,
        persist=stored.append,
        limiter=RequestLimiter(LimiterSettings(), clock=clock, sleep=clock.sleep),
        clock=clock,
    )
    first = asyncio.create_task(manager.async_refresh())
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(manager.async_get_access_token())
    await asyncio.sleep(0)
    assert not second.done()
    answer.set()
    assert await second == "access-1"
    assert sent == ["refresh-0"]
    assert [item["refresh_token"] for item in stored] == ["refresh-1"]
