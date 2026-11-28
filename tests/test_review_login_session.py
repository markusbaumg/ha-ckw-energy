"""Review findings on the login session, each as a test.

Added by the login-and-secrets review as failing tests; the defects are fixed
and the tests now guard against their return.
"""

import asyncio
import random
from typing import Any

import pytest

from custom_components.ckw_energy.auth import TokenManager
from custom_components.ckw_energy.limiter import LimiterSettings, RequestLimiter
from custom_components.ckw_energy.schedule import keepalive_delay_seconds

START = 1_800_000_000.0


async def test_rotated_refresh_token_survives_a_cancelled_refresh() -> None:
    """The task that refreshes is cancelled while CKW's answer is on its way.

    Home Assistant cancels an entry's background tasks when the entry is
    reloaded (options changed) or Home Assistant stops. CKW has already
    rotated the refresh token at that moment, so the answer must still be
    taken and stored; otherwise the stored token is dead and the user has to
    sign in with password and SMS code again.
    """
    answer_may_arrive = asyncio.Event()
    request_received = asyncio.Event()
    persisted: list[dict[str, Any]] = []

    async def refresh(token: dict[str, Any]) -> dict[str, Any]:
        assert token["refresh_token"] == "refresh-0"
        request_received.set()  # from here on only "refresh-1" is valid at CKW
        await answer_may_arrive.wait()
        return {
            **token,
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        }

    async def no_sleep(_seconds: float) -> None:
        return None

    tokens = TokenManager(
        {"access_token": "access-0", "refresh_token": "refresh-0", "expires_at": 0},
        refresh=refresh,
        persist=persisted.append,
        limiter=RequestLimiter(LimiterSettings(), clock=lambda: START, sleep=no_sleep),
        clock=lambda: START,
    )

    task = asyncio.create_task(tokens.async_refresh())
    await request_received.wait()
    task.cancel()
    answer_may_arrive.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(10):
        await asyncio.sleep(0)

    assert persisted, "the rotated refresh token was thrown away"
    assert persisted[-1]["refresh_token"] == "refresh-1"
    assert tokens.token["refresh_token"] == "refresh-1"


@pytest.mark.parametrize("seed", range(5))
def test_keepalive_does_not_chase_a_session_end_that_cannot_move(seed: int) -> None:
    """The portal session has an absolute end that a refresh does not move.

    (docs/portal-api.md: about 30 days after the login.) Refreshing at 50-80 %
    of what is left would come ever closer to the end: seven to eight
    refreshes in the last twelve hours, the last ones with seconds to spare,
    none of which keeps the session alive any longer. Once a refresh has
    shown that the end is fixed, none is scheduled before it.
    """
    rng = random.Random(seed)
    remaining = 12 * 3600.0
    refreshes = 0
    while True:
        remaining -= keepalive_delay_seconds(remaining, rng, end_is_fixed=True)
        if remaining <= 0:
            break
        refreshes += 1

    assert refreshes == 0
