"""A fake CKW that counts every request, for the traffic simulations.

Everything here is made up. `FakeCkw` answers Home Assistant's mocked HTTP
sessions for both sign-in methods: the Keycloak login pages and the token
endpoint, the account lookups and the measurement requests. Each request is
logged with the simulated time, the sign-in method it belongs to and its
kind:

* `login`: a step of a sign-in (login page, password, SMS code, the exchange
  of the authorization code);
* `token`: a refresh of the login session;
* `discovery`: an account or contract lookup;
* `data`: a measurement request.

Unlike the simpler fake in test_traffic_simulation.py it behaves like a
token-checking server: access tokens live 300 s and a request with an older
(or unknown) one is answered with 401; refresh tokens rotate and a stale one
is answered with 400.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import itertools
import json
import math
import os
import re
from typing import Any
from zoneinfo import ZoneInfo

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.auth import stamp_token
from custom_components.ckw_energy.throttle import DATA_LIMITER, async_get_limiter

from .conftest import CUSTOMER_URL, GPNR, USER_ID, customer_payload, entry_data
from .portal_fakes import (
    ACCOUNT_URL,
    CONTRACTS_URL,
    MEASUREMENTS_URL,
    FakeKeycloak,
    accounts_payload,
    contracts_payload,
    local_rows,
    measurements_payload,
    portal_entry_data,
)
from .test_init import days_payload, stored_state

A = c.METHOD_OPENENERGY
B = c.METHOD_PORTAL
METHODS = [A, B]

ZURICH = ZoneInfo("Europe/Zurich")
START = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)  # Friday noon in Zurich
DAY = 86400.0
STEP_SECONDS = 60
SEED = 7

ACCESS_LIFETIME = 300
# docs/portal-api.md: the portal session ends about 30.4 days after the login.
PORTAL_SESSION_SECONDS = 30.4 * DAY
# Not known for OpenEnergy; a session that every refresh extends by 30 days.
OPENENERGY_REFRESH_SECONDS = 30 * DAY

OPENENERGY_DATA = re.compile(r".*/v1/smartmeter/measurement/.*")

# Lines for the report that conftest prints when CKW_TRAFFIC_REPORT is set.
REPORT: list[str] = []


@dataclass(frozen=True, slots=True)
class Stats:
    """The traffic of one stretch of simulated time."""

    name: str
    days: float
    total: int
    kinds: dict[str, int]
    mean_per_day: float
    max_per_day: int
    max_capped_per_day: int
    min_gap: float

    def line(self) -> str:
        """Return the report line."""
        kinds = ", ".join(
            f"{kind} {count}" for kind, count in sorted(self.kinds.items())
        )
        gap = "-" if math.isinf(self.min_gap) else f"{self.min_gap:.1f} s"
        return (
            f"{self.name:<44} {self.days:5.1f} d  total {self.total:4d}  "
            f"per 24 h: max {self.max_per_day:3d}, mean {self.mean_per_day:6.2f}  "
            f"capped/24 h max {self.max_capped_per_day:3d}  min gap {gap:>9}  "
            f"[{kinds}]"
        )


def _max_in_window(times: list[float], seconds: float) -> int:
    best = first = 0
    for last, stamp in enumerate(times):
        while stamp - times[first] >= seconds:
            first += 1
        best = max(best, last - first + 1)
    return best


class FakeCkw:
    """CKW's login, token endpoint and both data APIs, with a request log."""

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        self._mock = aioclient_mock
        self.log: list[tuple[float, str, str]] = []
        # How the data endpoints and the token endpoint answer.
        self.data_status = 200
        self.token_status = 200
        self.headers: dict[str, str] = {}
        # True: an expired access token is answered with 401 even while the
        # data endpoint is failing (the gateway checks the token first).
        self.auth_first = False
        # Persistent 401 from the data endpoints, whatever the token.
        self.data_unauthorized = False
        # Local hour from which yesterday's values are published.
        self.publish_hour = 0
        # Largest number of days one OpenEnergy request may cover (None: any;
        # 0: every request is "too big").
        self.max_days: int | None = None
        # Requests that start before this day are answered with 400 (CKW has
        # no values that old and says so with an error instead of an empty
        # answer). None: every day can be asked for.
        self.oldest_day: date | None = None
        self.refresh_lifetime: dict[str, float | None] = {
            A: OPENENERGY_REFRESH_SECONDS,
            B: None,
        }
        self.session_end: dict[str, float | None] = {A: None, B: None}
        self.revoked: set[str] = set()
        self.ranges: list[tuple[date, date]] = []
        # The same with the time of each request: (time, first day, last day).
        self.asked: list[tuple[float, date, date]] = []
        self._access: dict[str, float] = {}
        self._refresh: dict[str, str] = {}
        self._counter = 0
        self.keycloak = _Keycloak(self)
        self._register()

    # -- the log -----------------------------------------------------------------

    @staticmethod
    def now() -> float:
        return dt_util.utcnow().timestamp()

    def note(self, backend: str, kind: str) -> None:
        self.log.append((self.now(), backend, kind))

    def times(
        self,
        *,
        kinds: tuple[str, ...] | None = None,
        backend: str | None = None,
        since: float = -math.inf,
        until: float = math.inf,
    ) -> list[float]:
        return [
            stamp
            for stamp, who, kind in self.log
            if since <= stamp < until
            and (kinds is None or kind in kinds)
            and (backend is None or who == backend)
        ]

    def max_in(self, seconds: float, **which: Any) -> int:
        """Return the largest number of requests in any window of that length."""
        return _max_in_window(self.times(**which), seconds)

    def min_gap(self, **which: Any) -> float:
        """Return the shortest time between two consecutive requests."""
        return min(
            (b - a for a, b in itertools.pairwise(self.times(**which))),
            default=math.inf,
        )

    def stats(
        self,
        name: str,
        since: float,
        until: float,
        *,
        backend: str | None = None,
    ) -> Stats:
        """Summarise the requests between two instants (epoch seconds)."""
        rows = [
            (stamp, kind)
            for stamp, who, kind in self.log
            if since <= stamp < until and (backend is None or who == backend)
        ]
        times = [stamp for stamp, _ in rows]
        kinds: dict[str, int] = {}
        for _, kind in rows:
            kinds[kind] = kinds.get(kind, 0) + 1
        days = (until - since) / DAY
        # The pause is between any two requests, whoever sent them.
        everything = self.times(since=since, until=until)
        stats = Stats(
            name=name,
            days=days,
            total=len(times),
            kinds=kinds,
            mean_per_day=len(times) / days if days else 0.0,
            max_per_day=_max_in_window(times, DAY),
            max_capped_per_day=_max_in_window(
                [stamp for stamp, kind in rows if kind in ("data", "discovery")], DAY
            ),
            min_gap=min(
                (b - a for a, b in itertools.pairwise(everything)), default=math.inf
            ),
        )
        REPORT.append(stats.line())
        return stats

    # -- tokens ------------------------------------------------------------------

    def login(self, backend: str) -> dict[str, Any]:
        """Start a new login session and return its first token answer."""
        self.revoked.discard(backend)
        self.session_end[backend] = (
            self.now() + PORTAL_SESSION_SECONDS if backend == B else None
        )
        return self._issue(backend)

    def grant(self, backend: str) -> dict[str, Any]:
        """Return stored token data of a session that has just been opened."""
        return stamp_token(self.login(backend), self.now())

    def _lifetime(self, backend: str) -> float | None:
        lifetime = self.refresh_lifetime[backend]
        end = self.session_end[backend]
        if end is not None:
            left = end - self.now()
            lifetime = left if lifetime is None else min(lifetime, left)
        return lifetime

    def _issue(self, backend: str) -> dict[str, Any]:
        self._counter += 1
        access = f"{backend}-access-{self._counter}"
        self._access[access] = self.now()
        self._refresh[backend] = f"{backend}-refresh-{self._counter}"
        answer: dict[str, Any] = {
            "access_token": access,
            "refresh_token": self._refresh[backend],
            "token_type": "Bearer",
            "expires_in": ACCESS_LIFETIME,
        }
        lifetime = self._lifetime(backend)
        if lifetime is not None:
            answer["refresh_expires_in"] = int(lifetime)
        return answer

    def _token_ok(self) -> bool:
        headers = self._mock.mock_calls[-1][3] or {}
        token = str(headers.get("authorization", "")).removeprefix("Bearer ")
        issued = self._access.get(token)
        return issued is not None and self.now() - issued < ACCESS_LIFETIME

    # -- endpoints ---------------------------------------------------------------

    def _answer(
        self, method: str, url: Any, status: int, **kwargs: Any
    ) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(method, url, status=status, **kwargs)

    async def _token(self, method: str, url: Any, data: Any) -> Any:
        form = dict(data or {})
        backend = B if form.get("client_id") == c.PORTAL_CLIENT_ID else A
        if form.get("grant_type") == "authorization_code":
            self.note(backend, "login")
            if self.token_status != 200:
                return self._answer(
                    method, url, self.token_status, text="", headers=self.headers
                )
            if backend == B:
                status, headers, body = self.keycloak.handle(method, url, form, {})
                return self._answer(method, url, status, text=body, headers=headers)
            return self._answer(method, url, 200, json=self.login(A))

        self.note(backend, "token")
        if self.token_status != 200:
            return self._answer(
                method, url, self.token_status, text="", headers=self.headers
            )
        lifetime = self._lifetime(backend)
        if (
            backend in self.revoked
            or (lifetime is not None and lifetime <= 0)
            or form.get("refresh_token") != self._refresh.get(backend)
        ):
            return self._answer(method, url, 400, json={"error": "invalid_grant"})
        return self._answer(method, url, 200, json=self._issue(backend))

    async def _login_step(self, method: str, url: Any, data: Any) -> Any:
        self.note(B, "login")
        status, headers, body = self.keycloak.handle(method, url, dict(data or {}), {})
        return self._answer(method, url, status, text=body, headers=headers)

    def _refused(self, method: str, url: Any) -> AiohttpClientMockResponse | None:
        """Return the error answer of a data endpoint, if it has one to give."""
        failing = self.data_status != 200
        if self.data_unauthorized or (
            (self.auth_first or not failing) and not self._token_ok()
        ):
            return self._answer(method, url, 401, text="")
        if failing:
            return self._answer(
                method, url, self.data_status, text="", headers=self.headers
            )
        return None

    def _newest_day(self) -> date:
        local = dt_util.utcnow().astimezone(ZURICH)
        days = 1 if local.hour >= self.publish_hour else 2
        return local.date() - timedelta(days=days)

    async def _openenergy(self, method: str, url: Any, data: Any) -> Any:
        self.note(A, "data")
        if (refused := self._refused(method, url)) is not None:
            return refused
        first, last = str(url).split("/measurement/")[1].split("/")[:2]
        start = datetime.strptime(first, "%Y%m%d").replace(tzinfo=UTC).date()
        asked_end = datetime.strptime(last, "%Y%m%d").replace(tzinfo=UTC).date()
        self.ranges.append((start, asked_end))
        self.asked.append((self.now(), start, asked_end))
        if self.oldest_day is not None and start < self.oldest_day:
            return self._answer(method, url, 400, text="")
        if self.max_days is not None and (asked_end - start).days + 1 > self.max_days:
            return self._answer(
                method,
                url,
                400,
                text="response too big, please adjust aggregation or duration",
            )
        end = min(asked_end, self._newest_day())
        payload = days_payload(start, end) if end >= start else []
        return self._answer(method, url, 200, json=payload)

    async def _portal(self, method: str, url: Any, data: Any) -> Any:
        self.note(B, "data")
        if (refused := self._refused(method, url)) is not None:
            return refused
        body = data if isinstance(data, dict) else json.loads(data)
        start = date.fromisoformat(body["startDate"])
        asked_end = date.fromisoformat(body["endDate"])
        self.ranges.append((start, asked_end))
        self.asked.append((self.now(), start, asked_end))
        if self.oldest_day is not None and start < self.oldest_day:
            return self._answer(method, url, 400, text="")
        end = min(asked_end, self._newest_day())
        rows = local_rows(start, end) if end >= start else []
        return self._answer(method, url, 200, json=measurements_payload(rows))

    def _discovery(self, backend: str, payload: Any) -> Any:
        async def _handler(method: str, url: Any, data: Any) -> Any:
            self.note(backend, "discovery")
            if (refused := self._refused(method, url)) is not None:
                return refused
            return self._answer(method, url, 200, json=payload)

        return _handler

    def _register(self) -> None:
        mock, keycloak = self._mock, self.keycloak
        mock.post(c.OAUTH_TOKEN_URL, side_effect=self._token)
        mock.get(keycloak.auth_url, side_effect=self._login_step)
        mock.get(keycloak.action_url, side_effect=self._login_step)
        mock.post(keycloak.action_url, side_effect=self._login_step)
        mock.get(CUSTOMER_URL, side_effect=self._discovery(A, customer_payload()))
        mock.get(ACCOUNT_URL, side_effect=self._discovery(B, accounts_payload()))
        mock.get(CONTRACTS_URL, side_effect=self._discovery(B, contracts_payload()))
        mock.get(OPENENERGY_DATA, side_effect=self._openenergy)
        mock.post(MEASUREMENTS_URL, side_effect=self._portal)


class _Keycloak(FakeKeycloak):
    """The scripted login pages; its tokens come from the fake CKW."""

    def __init__(self, ckw: FakeCkw) -> None:
        super().__init__()
        self._ckw = ckw

    def _tokens(self) -> tuple[int, dict[str, str], str]:
        return (
            200,
            {"content-type": "application/json"},
            json.dumps(self._ckw.login(B)),
        )


# --- the simulated Home Assistant ---------------------------------------------


class Sim:
    """Home Assistant on a frozen clock that is stepped in one-minute ticks."""

    def __init__(
        self,
        hass: HomeAssistant,
        freezer: FrozenDateTimeFactory,
        hass_storage: dict[str, Any],
        ckw: FakeCkw,
    ) -> None:
        self.hass = hass
        self.freezer = freezer
        self.storage = hass_storage
        self.ckw = ckw

    async def begin(self) -> None:
        self.freezer.move_to(START)
        await self.hass.config.async_set_time_zone("Europe/Zurich")

    @staticmethod
    def at(day: float) -> float:
        """Return the epoch seconds `day` days after the start."""
        return START.timestamp() + day * DAY

    @staticmethod
    def day() -> float:
        return (dt_util.utcnow() - START).total_seconds() / DAY

    async def run_to(self, day: float) -> None:
        """Advance the clock until `day` days after the start."""
        end = self.at(day)
        while dt_util.utcnow().timestamp() < end:
            self.freezer.tick(STEP_SECONDS)
            async_fire_time_changed(self.hass, dt_util.utcnow())
            await self.hass.async_block_till_done(wait_background_tasks=True)

    async def run(self, days: float) -> None:
        await self.run_to(self.day() + days)

    def entry(
        self, method: str, options: dict[str, Any] | None = None
    ) -> MockConfigEntry:
        """Return an entry whose session the fake CKW has just opened."""
        token = self.ckw.grant(method)
        if method == A:
            data = entry_data(self.ckw.now())
            unique_id = f"{A}_{USER_ID}"
        else:
            data = portal_entry_data(self.ckw.now())
            unique_id = f"{B}_{GPNR}"
        data[c.CONF_TOKEN] = token
        return MockConfigEntry(
            domain=c.DOMAIN,
            title=f"CKW Energy ({method})",
            unique_id=unique_id,
            data=data,
            options=options or {},
        )

    async def add(
        self, entry: MockConfigEntry, state: dict[str, Any] | None = None
    ) -> Any:
        """Set an entry up, optionally with stored progress."""
        entry.add_to_hass(self.hass)
        if state is not None:
            key = c.STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
            self.storage[key] = stored_state(entry, state)
        assert await self.hass.config_entries.async_setup(entry.entry_id)
        await self.hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        return entry.runtime_data.coordinator

    async def restart(self) -> None:
        """Stop and start Home Assistant, as far as this integration can tell.

        Every entry is unloaded, the shared limiter is written to its store
        (what Home Assistant's final write does at a clean stop) and thrown
        away, then the entries are set up again from what is stored.
        """
        hass = self.hass
        entries = hass.config_entries.async_entries(c.DOMAIN)
        limiter = await async_get_limiter(hass)
        for entry in entries:
            assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        self.storage[c.STORAGE_KEY_LIMITER] = {
            "version": c.STORAGE_VERSION,
            "minor_version": 1,
            "key": c.STORAGE_KEY_LIMITER,
            "data": json.loads(json.dumps(limiter.as_dict())),
        }
        hass.data.pop(DATA_LIMITER)
        for entry in entries:
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for entry in entries:
            assert entry.state is ConfigEntryState.LOADED


def steady_state(day: float = 0.0) -> dict[str, Any]:
    """Progress of an entry whose history is complete; next update tomorrow."""
    now = START + timedelta(days=day)
    today = now.astimezone(ZURICH).date()
    return {
        "daily": {
            "last_attempt_day": today.isoformat(),
            "last_outcome": "ok",
            "is_retry": False,
            "next_run": (now + timedelta(hours=18, minutes=30)).timestamp(),
            "fetched_until": (today - timedelta(days=1)).isoformat(),
        },
        "backfill": {
            "next_end": "2024-11-01",
            "target_start": "2024-11-20",
            "empty_days": 0,
            "done": True,
            "exhausted": False,
        },
        "end_exclusive": False,
    }


def backfilling_state(day: float = 0.0) -> dict[str, Any]:
    """Progress of an entry in the middle of its history import."""
    state = steady_state(day)
    state["backfill"] = {
        "next_end": "2026-06-30",
        "target_start": "2024-11-20",
        "empty_days": 0,
        "done": False,
        "exhausted": False,
    }
    return state


def report_wanted() -> bool:
    """Return True when the traffic report should be printed after the run."""
    return bool(os.environ.get("CKW_TRAFFIC_REPORT"))
