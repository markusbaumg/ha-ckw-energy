"""Decide when to fetch, fetch through the backend, import, feed the sensors.

Three independent timers, all randomised (see `schedule.py`):

* the daily update inside the morning window, with one retry later that day.
  It sends one fetch, for the newest days;
* the history backfill, one chunk per wake-up, newest data first; the same
  timer fetches everything else that lies before the newest days: the rest
  of the re-import window, days that were missed during a long interruption
  and days CKW published late;
* the session keep-alive.

A failed sign-in never stops the daily timer: as long as the user has not
signed in again, every daily run fails without a request and makes sure the
prompt to sign in is (still) there.

Nothing here runs during setup: Home Assistant starts without contacting CKW.
Progress is kept in a `Store`, so a restart continues where it stopped and a
restart loop cannot multiply requests.
"""

import asyncio
from collections.abc import Callable
from datetime import date, datetime, timedelta, tzinfo
import logging
import random
from typing import Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .backend import CkwBackend
from .const import (
    BACKFILL_EMPTY_DAYS_STOP,
    CATCH_UP_MAX_DAYS,
    CONF_DELIVERY_POINTS,
    DOMAIN,
    MIN_CHUNK_DAYS,
    STORAGE_KEY_ENTRY,
    STORAGE_VERSION,
)
from .errors import (
    CkwApiError,
    CkwAuthError,
    CkwError,
    CkwResponseTooBigError,
    CkwThrottledError,
)
from .limiter import RequestLimiter
from .logic import (
    aggregate_hourly,
    covers_day,
    detect_end_exclusive,
    latest_interval_end,
    next_backfill_chunk,
)
from .model import DeliveryPoint, MeterSeries, parse_date
from .schedule import (
    CATCH_UP_DELAY_SECONDS,
    backfill_gap_seconds,
    keepalive_delay_seconds,
    pick_retry_time,
    plan_daily_run,
)
from .settings import EntrySettings
from .statistics import MeterSummary, StatisticsImporter

_LOGGER = logging.getLogger(__name__)

OUTCOME_OK = "ok"
OUTCOME_INCOMPLETE = "incomplete"
OUTCOME_ERROR = "error"
OUTCOME_AUTH = "auth"

# After a failed backfill chunk the next one waits this many times the usual
# gap (with the shortest gap the options allow: 8 minutes or more).
BACKFILL_FAILURE_GAP_FACTOR = 4.0
# Daily fetches the history import leaves room for: the update and its retry,
# of two days (a rolling 24 hours can hold both pairs).
DAILY_FETCHES_TO_LEAVE = 4

# The two kinds of work the backfill timer does, newest gap first.
JOB_CATCH_UP = "catch_up"
JOB_BACKFILL = "backfill"

# A chunk that CKW refuses outright (an unexpected 4xx, an unreadable answer,
# "too big" for a single day) while the daily update works is asked for once
# a day, this many times in all, and then given up.
CHUNK_REFUSALS_STOP = 3
# What a job remembers about such a chunk: how often it was refused, the last
# day of the refused range, and when to ask again.
REFUSAL_KEYS = ("refused", "refused_end", "retry_at")
REFUSED_CHUNK_RETRY_SECONDS = (20 * 3600.0, 28 * 3600.0)
# Days before the re-import window for which CKW has not delivered anything
# yet are asked for again after 1, 2, 4, ... days, at most this far apart.
LAG_PROBE_MAX_DAYS = 8


class CkwCoordinator(DataUpdateCoordinator[dict[str, MeterSummary]]):
    """Own the schedule and the import for one config entry."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        backend: CkwBackend,
        limiter: RequestLimiter,
        ckw_tz: tzinfo,
        *,
        rng: random.Random | None = None,
    ) -> None:
        """Set up without doing any I/O.

        `ckw_tz` is the time zone of CKW's calendar days (Europe/Zurich).
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            # No fixed interval: the timers below decide when to refresh.
            update_interval=None,
        )
        self.backend = backend
        self.limiter = limiter
        self.settings = EntrySettings.from_options(entry.options)
        self.delivery_points: list[DeliveryPoint] = [
            DeliveryPoint.from_dict(item)
            for item in entry.data.get(CONF_DELIVERY_POINTS, [])
        ]
        self._rng = rng or random.Random()
        self._importer = StatisticsImporter(hass)
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY_ENTRY.format(entry_id=entry.entry_id)
        )
        self._state: dict[str, Any] = {}
        self._ckw_tz = ckw_tz
        self._work_lock = asyncio.Lock()
        self._outcome = OUTCOME_ERROR
        self._got_data = False
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._budget_warned = False

    # -- lifecycle -----------------------------------------------------------

    async def async_initialize(self) -> None:
        """Load progress, show what is already imported, start the timers."""
        self._state = await self._store.async_load() or {}
        self.async_set_updated_data(await self._async_read_summaries())
        self.backend.tokens.add_listener(self._handle_token_refreshed)
        self._apply_history_depth()
        self._schedule_daily()
        self._schedule_backfill()
        self._schedule_keepalive()

    @callback
    def async_shutdown_timers(self) -> None:
        """Cancel every pending timer and the work in progress (entry unload).

        A token refresh that is already on the wire is not affected: see
        `TokenManager`.
        """
        for cancel in self._timers.values():
            cancel()
        self._timers.clear()
        for task in list(self._tasks):
            task.cancel()

    @property
    def state(self) -> dict[str, Any]:
        """Return the persisted progress (for diagnostics)."""
        return self._state

    # -- helpers -------------------------------------------------------------

    def _local_tz(self) -> tzinfo:
        return dt_util.get_default_time_zone()

    def _ckw_today(self) -> date:
        return dt_util.utcnow().astimezone(self._ckw_tz).date()

    def _chunk_days(self) -> int:
        stored = self._state.get("chunk_days")
        if isinstance(stored, int):
            return max(MIN_CHUNK_DAYS, min(stored, self.settings.chunk_days))
        return self.settings.chunk_days

    def _halve_chunk_days(self) -> None:
        self._state["chunk_days"] = max(MIN_CHUNK_DAYS, self._chunk_days() // 2)
        _LOGGER.info(
            "CKW says the date range is too large; using %d days per request",
            self._state["chunk_days"],
        )

    def _end_exclusive(self) -> bool:
        if self.backend.end_date_inclusive is not None:
            return not self.backend.end_date_inclusive
        return bool(self._state.get("end_exclusive"))

    async def _async_save(self) -> None:
        await self._store.async_save(self._state)

    def _set_timer(self, name: str, when: datetime, action: Callable[[], Any]) -> None:
        if cancel := self._timers.pop(name, None):
            cancel()

        @callback
        def _fire(_now: datetime) -> None:
            self._timers.pop(name, None)
            task = self.config_entry.async_create_background_task(
                self.hass, action(), f"{DOMAIN} {name}"
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        self._timers[name] = async_track_point_in_utc_time(self.hass, _fire, when)

    # -- fetching and importing ------------------------------------------------

    async def _async_fetch(
        self, start: date, end: date, *, learn_end_semantics: bool = False
    ) -> list[MeterSeries]:
        """Fetch local days start..end (both wanted) from the backend."""
        api_end = end + timedelta(days=1) if self._end_exclusive() else end
        series = await self.backend.async_fetch(self.delivery_points, start, api_end)
        if (
            learn_end_semantics
            and self.backend.end_date_inclusive is None
            and not self._state.get("end_exclusive")
        ):
            # Judged by where the data ends, not by the date of its last row:
            # an API that cuts days in UTC ends an hour or two into the next
            # local day. "Inclusive" is only a first impression: any later
            # answer about past days that stops at the start of its end day
            # overrules it.
            newest = max(
                (
                    end_of_rows
                    for item in series
                    if (
                        end_of_rows := latest_interval_end(
                            item.rows, item.interval_minutes
                        )
                    )
                    is not None
                ),
                default=None,
            )
            verdict = detect_end_exclusive(end, newest, self._ckw_tz)
            if verdict or (
                verdict is False and self._state.get("end_exclusive") is None
            ):
                self._state["end_exclusive"] = verdict
                _LOGGER.debug("End date of a request is exclusive: %s", verdict)
        return series

    async def _async_import(self, series: list[MeterSeries]) -> datetime | None:
        """Import fetched rows; return the end of the newest interval seen."""
        points = {point.id: point for point in self.delivery_points}
        newest: datetime | None = None
        for item in series:
            point = points.get(item.delivery_point_id)
            if point is None or not item.rows:
                continue
            end = latest_interval_end(item.rows, item.interval_minutes)
            if end is not None and (newest is None or end > newest):
                newest = end
            hours = aggregate_hourly(item.rows, item.interval_minutes)
            await self._importer.async_import(point, hours)
        return newest

    async def _async_read_summaries(self) -> dict[str, MeterSummary]:
        return {
            point.id: await self._importer.async_read_summary(point, self._ckw_tz)
            for point in self.delivery_points
        }

    # -- daily update ----------------------------------------------------------

    def _first_recent_day(self, yesterday: date) -> date:
        """Return the first day of what the daily update fetches itself."""
        days = min(self.settings.overlap_days, self._chunk_days())
        return yesterday - timedelta(days=days - 1)

    @override
    async def _async_update_data(self) -> dict[str, MeterSummary]:
        """Fetch the newest days and import them.

        The re-import window reaches `overlap_days` back from yesterday, so
        values CKW corrected after the fact are rewritten. This run sends a
        single fetch, for the newest days of the window (all of it, unless
        one request cannot cover it). Whatever else is due goes to the
        backfill timer, which spaces its requests by minutes
        (`_note_fetched`).
        """
        self._outcome = OUTCOME_ERROR
        self._got_data = False
        yesterday = self._ckw_today() - timedelta(days=1)
        start = yesterday - timedelta(days=self.settings.overlap_days - 1)
        first = self._first_recent_day(yesterday)
        # The retry looks for yesterday only; the rest was handed over by the
        # run before it.
        is_retry = bool(self._state.get("daily", {}).get("is_retry"))
        try:
            async with self._work_lock:
                series = await self._async_fetch(first, yesterday)
                newest = await self._async_import(series)
        except CkwAuthError as err:
            self._outcome = OUTCOME_AUTH
            raise ConfigEntryAuthFailed("CKW login session ended") from err
        except CkwResponseTooBigError as err:
            self._halve_chunk_days()
            raise UpdateFailed("CKW refused the date range as too large") from err
        except CkwThrottledError as err:
            raise UpdateFailed(f"Not sent: {err}") from err
        except CkwError as err:
            raise UpdateFailed(f"CKW request failed: {err}") from err

        self._note_fetched(start, first, yesterday, newest, with_rest=not is_retry)
        self._note_data(newest)
        self._got_data = newest is not None
        self._outcome = (
            OUTCOME_OK
            if covers_day(newest, yesterday, self._ckw_tz)
            else OUTCOME_INCOMPLETE
        )
        return await self._async_read_summaries()

    def _fetched_until(self) -> date | None:
        """Return the last day the previous successful daily run asked for."""
        return parse_date(self._state.get("daily", {}).get("fetched_until"))

    def _complete_day(self, newest: datetime | None) -> date | None:
        """Return the last local day that data ending at `newest` completes."""
        if newest is None:
            return None
        return newest.astimezone(self._ckw_tz).date() - timedelta(days=1)

    def _note_data(self, newest: datetime | None) -> None:
        """Remember how far CKW's data reaches (`daily.complete_until`).

        Judged by the newest interval of any delivery point. Days after it
        that drop out of the re-import window are asked for again later
        (`_note_fetched`).
        """
        day = self._complete_day(newest)
        if day is None:
            return
        daily = self._state.setdefault("daily", {})
        known = parse_date(daily.get("complete_until"))
        if known is None or day > known:
            daily["complete_until"] = day.isoformat()
            # CKW is delivering: look at what is still missing without delay.
            daily.pop("lag_probe", None)

    def _lag_probe_due(self, daily: dict[str, Any], moved: bool) -> bool:
        """Decide whether to ask again for days CKW has not delivered yet.

        Right away when this run showed newer data than known before.
        Otherwise after 1, 2, 4, ... days (at most `LAG_PROBE_MAX_DAYS`), so
        that a meter that has stopped reporting for good is not asked about
        every day.
        """
        today = self._ckw_today()
        probe = daily.get("lag_probe") or {}
        due = parse_date(probe.get("next"))
        if not moved and due is not None and today < due:
            return False
        step = 1
        if not moved and due is not None:
            step = min(max(int(probe.get("step") or 1), 1) * 2, LAG_PROBE_MAX_DAYS)
        daily["lag_probe"] = {
            "next": (today + timedelta(days=step)).isoformat(),
            "step": step,
        }
        return True

    def _note_fetched(
        self,
        start: date,
        first: date,
        end: date,
        newest: datetime | None,
        *,
        with_rest: bool = True,
    ) -> None:
        """Record a daily run that was answered; hand over what it left out.

        The run fetched `first`..`end`; the re-import window began at `start`.
        Days before `first` that are due go to the backfill timer as one
        range (the "catch-up" job). There are three reasons for such days:

        * The run could not cover the whole window with one request: the
          rest of the window (`start` to the day before `first`).
        * Daily runs were missed (Home Assistant off, CKW down, a sign-in
          left waiting): the days since the last run, including the days the
          missed runs would have fetched again, at most `CATCH_UP_MAX_DAYS`
          (or the history depth, if that is more) back.
        * CKW answered but had no data yet: the days after
          `daily.complete_until` that have left the window since, at most
          `CATCH_UP_MAX_DAYS` back, asked for at growing intervals
          (`_lag_probe_due`).
        """
        daily = self._state.setdefault("daily", {})
        today = self._ckw_today()
        gap_end = first - timedelta(days=1)
        starts: list[date] = []
        missed = False

        if with_rest and first > start:
            starts.append(start)

        previous = self._fetched_until()
        if previous is not None:
            limit = today - timedelta(
                days=max(self.settings.history_days, CATCH_UP_MAX_DAYS)
            )
            candidate = max(
                previous - timedelta(days=self.settings.overlap_days - 2), limit
            )
            if candidate < start:
                starts.append(candidate)
                missed = True

        complete = parse_date(daily.get("complete_until"))
        if complete is None:
            # First run: what lies before its window is the history's.
            complete = start - timedelta(days=1)
            daily["complete_until"] = complete.isoformat()
        lag_start = max(
            complete + timedelta(days=1), today - timedelta(days=CATCH_UP_MAX_DAYS)
        )
        if lag_start < start:
            seen = self._complete_day(newest)
            if self._lag_probe_due(daily, seen is not None and seen > complete):
                starts.append(lag_start)
                missed = True
        else:
            daily.pop("lag_probe", None)

        if starts:
            gap_start = min(starts)
            backfill = self._state.get(JOB_BACKFILL)
            if backfill and not backfill.get("done"):
                # The history backfill has not been there yet and will come.
                history_end = parse_date(backfill.get("next_end"))
                if history_end is not None:
                    gap_start = max(gap_start, history_end + timedelta(days=1))
            if gap_start <= gap_end:
                known = self._state.get(JOB_CATCH_UP) or {}
                known_start = parse_date(known.get("target_start"))
                known_end = parse_date(known.get("next_end"))
                job: dict[str, Any] = {}
                if known_start is not None and known_end is not None:
                    gap_start = min(gap_start, known_start)
                    if known_end >= gap_end:
                        # Still at the same chunk: keep what is known about it.
                        job = dict(known)
                        gap_end = known_end
                    else:
                        # Newer days come first, without waiting. A range
                        # CKW refused is still part of the job: its count
                        # goes on, so that it is given up in the end.
                        job = {
                            key: known[key]
                            for key in ("refused", "refused_end")
                            if key in known
                        }
                job.update(
                    next_end=gap_end.isoformat(), target_start=gap_start.isoformat()
                )
                self._state[JOB_CATCH_UP] = job
                _LOGGER.log(
                    logging.INFO if missed else logging.DEBUG,
                    "%d earlier day(s) will be fetched",
                    (gap_end - gap_start).days + 1,
                )
        daily["fetched_until"] = end.isoformat()

    def _schedule_daily(self) -> None:
        daily = self._state.setdefault("daily", {})
        now = dt_util.utcnow()
        stored = daily.get("next_run")
        if isinstance(stored, (int, float)):
            when = dt_util.utc_from_timestamp(stored)
            if when <= now:
                # Was due while Home Assistant was not running.
                local_tz = self._local_tz()
                if when.astimezone(local_tz).date() < now.astimezone(local_tz).date():
                    # A retry that belonged to an earlier day: the run that
                    # follows is today's first attempt and has its own retry.
                    daily["is_retry"] = False
                when = now + timedelta(
                    seconds=self._rng.uniform(*CATCH_UP_DELAY_SECONDS)
                )
        else:
            when = plan_daily_run(
                now,
                parse_date(daily.get("last_attempt_day")),
                self.settings.window_start,
                self.settings.window_end,
                self._local_tz(),
                self._rng,
            )
        daily["next_run"] = when.timestamp()
        self._set_timer("daily", when, self._async_run_daily)

    async def _async_run_daily(self) -> None:
        daily = self._state.setdefault("daily", {})
        was_retry = bool(daily.get("is_retry"))
        await self.async_refresh()
        # After OUTCOME_AUTH the prompt to sign in is showing and the entry
        # reloads once the user has signed in. The timer goes on all the
        # same: if the user closes the prompt or the sign-in fails, tomorrow's
        # run (which sends nothing while the session is dead) brings it back.
        auth_failed = self._outcome == OUTCOME_AUTH

        now = dt_util.utcnow()
        local_tz = self._local_tz()
        today = now.astimezone(local_tz).date()
        daily["last_attempt_day"] = today.isoformat()
        daily["last_outcome"] = self._outcome
        retry = None
        if self._outcome != OUTCOME_OK and not was_retry and not auth_failed:
            retry = pick_retry_time(now, local_tz, self._rng)
        if retry is not None:
            daily["next_run"] = retry.timestamp()
            daily["is_retry"] = True
        else:
            daily["next_run"] = plan_daily_run(
                now,
                today,
                self.settings.window_start,
                self.settings.window_end,
                local_tz,
                self._rng,
            ).timestamp()
            daily["is_retry"] = False

        if self._got_data:
            self._start_backfill()
        await self._async_save()
        self._schedule_daily()
        if not auth_failed:
            self._schedule_backfill()
        # A run that failed like the one before it does not notify by itself.
        self.async_update_listeners()

    # -- history backfill ------------------------------------------------------

    def _backfill_target(self) -> date:
        target = self._ckw_today() - timedelta(days=self.settings.history_days)
        starts = [point.supply_start for point in self.delivery_points]
        if starts and all(start is not None for start in starts):
            target = max(target, min(start for start in starts if start))
        return target

    def _start_backfill(self) -> None:
        if JOB_BACKFILL in self._state or self.settings.history_days <= 0:
            return
        # Everything before what the daily update fetches itself is the
        # backfill's from here on.
        self._state.pop(JOB_CATCH_UP, None)
        first_recent = self._first_recent_day(self._ckw_today() - timedelta(days=1))
        self._state[JOB_BACKFILL] = {
            "next_end": (first_recent - timedelta(days=1)).isoformat(),
            "target_start": self._backfill_target().isoformat(),
            "empty_days": 0,
            "done": False,
            "exhausted": False,
        }

    def _apply_history_depth(self) -> None:
        """Bring a stored history job in line with the "History to import" option.

        The option can change while a job exists (saving options reloads the
        entry). A running job gets the new target and ends at once when it
        has already passed it, or when no history is wanted any more; it
        then remembers how far it came. A finished job is opened again when
        more history is wanted than it loaded. A job that ended because CKW
        has nothing older stays closed.
        """
        backfill = self._state.get(JOB_BACKFILL)
        if not backfill or backfill.get("exhausted"):
            return
        wanted = self.settings.history_days > 0
        new_target = self._backfill_target()
        next_end = parse_date(backfill.get("next_end"))
        if not backfill.get("done"):
            if next_end is None:
                return
            if not wanted or next_end < new_target:
                backfill.update(
                    target_start=(next_end + timedelta(days=1)).isoformat(),
                    done=True,
                )
                self._forget_refusal(backfill)
            else:
                backfill["target_start"] = new_target.isoformat()
            return
        old_target = parse_date(backfill.get("target_start"))
        if wanted and old_target is not None and new_target < old_target:
            backfill.update(
                next_end=(old_target - timedelta(days=1)).isoformat(),
                target_start=new_target.isoformat(),
                empty_days=0,
                done=False,
            )

    def _pending_job(self) -> tuple[str, dict[str, Any]] | None:
        """Return what the backfill timer has to do next: missed days first."""
        catch_up = self._state.get(JOB_CATCH_UP)
        if catch_up:
            return JOB_CATCH_UP, catch_up
        backfill = self._state.get(JOB_BACKFILL)
        if backfill and not backfill.get("done"):
            return JOB_BACKFILL, backfill
        return None

    @staticmethod
    def _forget_refusal(progress: dict[str, Any]) -> None:
        for key in REFUSAL_KEYS:
            progress.pop(key, None)

    def _finish_job(self, name: str, progress: dict[str, Any]) -> None:
        if name == JOB_CATCH_UP:
            self._state.pop(JOB_CATCH_UP, None)
            _LOGGER.info("Missed days fetched")
        else:
            progress["done"] = True
            _LOGGER.info("History backfill finished")

    def _schedule_backfill(self, delay: float | None = None) -> None:
        job = self._pending_job()
        if job is None:
            return
        if delay is None:
            delay = backfill_gap_seconds(
                self.settings.backfill_gap_min,
                self.settings.backfill_gap_max,
                self._rng,
            )
        # A chunk CKW refused is not asked for again before its time, also
        # not after a restart.
        retry_at = job[1].get("retry_at")
        if isinstance(retry_at, (int, float)) and not isinstance(retry_at, bool):
            delay = max(delay, retry_at - dt_util.utcnow().timestamp())
        when = dt_util.utcnow() + timedelta(seconds=delay)
        self._set_timer("backfill", when, self._async_run_backfill)

    def _requests_to_leave(self, per_fetch: int) -> int:
        """Return how much of the 24 h budget the backfill must not touch.

        Enough for the daily update and its one retry (one fetch each) of
        two days: the cap is over a rolling 24 hours, which can hold
        yesterday's update and retry as well as today's. With a cap too low
        for that plus one backfill fetch, the reserve shrinks so that the
        backfill still gets its turn when the whole budget is free.
        """
        wanted = DAILY_FETCHES_TO_LEAVE * per_fetch
        cap = self.limiter.settings.daily_cap
        reserve = min(wanted, max(0, cap - per_fetch))
        if reserve < wanted and not self._budget_warned:
            self._budget_warned = True
            _LOGGER.warning(
                "The cap of %d requests per 24 hours is low for this setup: the "
                "daily updates and retries within 24 hours need up to %d, one "
                "history request %d more. History loads slowly and the daily "
                "update can run into the cap; raise the cap in the options",
                cap,
                wanted,
                per_fetch,
            )
        return reserve

    async def _async_run_backfill(self) -> None:
        """Fetch and import one chunk of history or of missed days, then sleep."""
        job = self._pending_job()
        if job is None:
            return
        name, progress = job
        gap = backfill_gap_seconds(
            self.settings.backfill_gap_min, self.settings.backfill_gap_max, self._rng
        )
        next_end = parse_date(progress.get("next_end"))
        target = parse_date(progress.get("target_start"))
        chunk = (
            next_backfill_chunk(next_end, target, self._chunk_days())
            if next_end and target
            else None
        )
        if chunk is None:
            self._finish_job(name, progress)
            await self._async_save()
            self._schedule_backfill(gap)
            return

        per_fetch = self.backend.requests_per_fetch(self.delivery_points)
        if per_fetch > self.limiter.settings.daily_cap:
            # Can never be sent; `_requests_to_leave` has said so in the log.
            self._requests_to_leave(per_fetch)
            return
        needed = self._requests_to_leave(per_fetch) + per_fetch
        if self.limiter.remaining_budget() < needed:
            # Leave the rest of today's budget to the daily update.
            wait = self.limiter.next_budget_time(needed) - dt_util.utcnow().timestamp()
            self._schedule_backfill(max(wait, 0.0) + gap)
            return

        start, end = chunk
        was_exclusive = self._end_exclusive()
        try:
            async with self._work_lock:
                series = await self._async_fetch(start, end, learn_end_semantics=True)
                newest = await self._async_import(series)
        except CkwAuthError:
            # The daily timer keeps asking; this one rests until the reload.
            self.config_entry.async_start_reauth(self.hass)
            return
        except CkwResponseTooBigError:
            if self._chunk_days() > MIN_CHUNK_DAYS:
                self._halve_chunk_days()
                await self._async_save()
                self._schedule_backfill(gap)
            else:
                # Too big even for a single day.
                await self._async_chunk_refused(name, progress, gap)
            return
        except CkwThrottledError as err:
            wait = err.retry_at - dt_util.utcnow().timestamp()
            self._schedule_backfill(max(wait, 0.0) + gap)
            self.async_update_listeners()
            return
        except CkwApiError as err:
            _LOGGER.debug("Backfill chunk refused: %s", type(err).__name__)
            await self._async_chunk_refused(name, progress, gap)
            return
        except CkwError as err:
            _LOGGER.debug("Backfill chunk failed: %s", type(err).__name__)
            self._schedule_backfill(gap * BACKFILL_FAILURE_GAP_FACTOR)
            self.async_update_listeners()
            return

        # If this very answer showed that CKW leaves out the end day, that day
        # is still missing: keep `next_end` and fetch the chunk again, this
        # time asking for one day more. Nothing is finished in that case.
        self._note_data(newest)
        if was_exclusive or not self._end_exclusive():
            progress["next_end"] = (start - timedelta(days=1)).isoformat()
            refused_end = parse_date(progress.get("refused_end"))
            if refused_end is None or start <= refused_end:
                # Not while newer days of a job are fetched that still has a
                # refused range ahead of it (`_note_fetched`).
                self._forget_refusal(progress)
            if name == JOB_BACKFILL:
                progress["empty_days"] = (
                    0
                    if newest is not None
                    else int(progress.get("empty_days") or 0) + (end - start).days + 1
                )
                if progress["empty_days"] >= BACKFILL_EMPTY_DAYS_STOP:
                    progress["exhausted"] = True
                    self._finish_job(name, progress)
            if target is not None and start <= target and self._pending_job() == job:
                self._finish_job(name, progress)
        if name == JOB_CATCH_UP and newest is not None:
            # The first data may arrive this way (CKW publishing after the
            # daily update and its retry); the history starts from there.
            self._start_backfill()
        await self._async_save()
        self.async_set_updated_data(await self._async_read_summaries())
        self._schedule_backfill(gap)

    async def _async_chunk_refused(
        self, name: str, progress: dict[str, Any], gap: float
    ) -> None:
        """CKW refused this very range; do not ask for it over and over.

        The range is asked for again about a day later. A refusal counts when
        the latest daily update was answered, which tells a range CKW will
        not deliver from a general failure. After `CHUNK_REFUSALS_STOP` of
        them the job ends: for the history that is taken as its end, for
        missed days it leaves a hole, and a warning says so.
        """
        daily_outcome = self._state.get("daily", {}).get("last_outcome")
        if daily_outcome in (OUTCOME_OK, OUTCOME_INCOMPLETE):
            progress["refused"] = int(progress.get("refused") or 0) + 1
            if progress.get("next_end"):
                progress["refused_end"] = progress["next_end"]
        if int(progress.get("refused") or 0) >= CHUNK_REFUSALS_STOP:
            progress.pop("retry_at", None)
            if name == JOB_BACKFILL:
                progress["exhausted"] = True
            _LOGGER.warning(
                "CKW refused a date range %d times while newer days could be read; %s",
                CHUNK_REFUSALS_STOP,
                "the history import ends there"
                if name == JOB_BACKFILL
                else "these missed days are left out",
            )
            self._finish_job(name, progress)
        else:
            progress["retry_at"] = dt_util.utcnow().timestamp() + self._rng.uniform(
                *REFUSED_CHUNK_RETRY_SECONDS
            )
        await self._async_save()
        self._schedule_backfill(gap)
        self.async_update_listeners()

    # -- session keep-alive ----------------------------------------------------

    def _schedule_keepalive(self) -> None:
        tokens = self.backend.tokens
        delay = keepalive_delay_seconds(
            tokens.session_remaining, self._rng, end_is_fixed=tokens.session_end_fixed
        )
        when = dt_util.utcnow() + timedelta(seconds=delay)
        self._set_timer("keepalive", when, self._async_run_keepalive)

    async def _async_run_keepalive(self) -> None:
        try:
            await self.backend.async_keep_alive()
        except CkwAuthError:
            # The daily timer keeps asking; this one rests until the reload.
            self.config_entry.async_start_reauth(self.hass)
        except CkwError as err:
            _LOGGER.debug("Session refresh failed: %s", type(err).__name__)
            # Not before the keep-alive's own shortest interval (10 minutes).
            self._schedule_keepalive()
        # On success the token listener below has already rescheduled.

    @callback
    def _handle_token_refreshed(self) -> None:
        """Any refresh, whoever asked for it, restarts the keep-alive timer."""
        self._schedule_keepalive()
        self.async_update_listeners()
