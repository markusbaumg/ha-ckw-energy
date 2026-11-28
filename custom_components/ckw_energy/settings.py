"""The user's options as a typed object, with their safe limits.

No Home Assistant imports.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from typing import Any

from . import const as c
from .limiter import LimiterSettings

_DEFAULT_WINDOW_START = time.fromisoformat(c.DEFAULT_WINDOW_START)
_DEFAULT_WINDOW_END = time.fromisoformat(c.DEFAULT_WINDOW_END)


def _parse_time(value: Any, default: str) -> time:
    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return time.fromisoformat(default)


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except TypeError, ValueError:
        number = default
    return max(low, min(high, number))


@dataclass(frozen=True, slots=True)
class EntrySettings:
    """Options of one config entry, already forced into their allowed ranges."""

    pause_min: int = c.DEFAULT_PAUSE_MIN
    pause_max: int = c.DEFAULT_PAUSE_MAX
    daily_cap: int = c.DEFAULT_DAILY_CAP
    window_start: time = _DEFAULT_WINDOW_START
    window_end: time = _DEFAULT_WINDOW_END
    history_days: int = c.DEFAULT_HISTORY_DAYS
    backfill_gap_min: int = c.DEFAULT_BACKFILL_GAP_MIN
    backfill_gap_max: int = c.DEFAULT_BACKFILL_GAP_MAX
    overlap_days: int = c.DEFAULT_OVERLAP_DAYS
    chunk_days: int = c.DEFAULT_CHUNK_DAYS

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> EntrySettings:
        """Build from stored options.

        Values outside the allowed range (for example from a hand-edited
        storage file) are pulled back into it, so the limits hold no matter how
        the options were written.
        """
        pause_min = _clamp(
            options.get(c.CONF_PAUSE_MIN),
            c.DEFAULT_PAUSE_MIN,
            c.MIN_PAUSE_MIN,
            c.MAX_PAUSE_MIN,
        )
        pause_max = _clamp(
            options.get(c.CONF_PAUSE_MAX),
            c.DEFAULT_PAUSE_MAX,
            max(c.MIN_PAUSE_MAX, pause_min + c.MIN_PAUSE_SPREAD),
            max(c.MAX_PAUSE_MAX, pause_min + c.MIN_PAUSE_SPREAD),
        )
        gap_min = _clamp(
            options.get(c.CONF_BACKFILL_GAP_MIN),
            c.DEFAULT_BACKFILL_GAP_MIN,
            c.MIN_BACKFILL_GAP_MIN,
            c.MAX_BACKFILL_GAP_MIN,
        )
        gap_max = _clamp(
            options.get(c.CONF_BACKFILL_GAP_MAX),
            c.DEFAULT_BACKFILL_GAP_MAX,
            max(c.MIN_BACKFILL_GAP_MAX, gap_min + c.MIN_BACKFILL_GAP_SPREAD),
            max(c.MAX_BACKFILL_GAP_MAX, gap_min + c.MIN_BACKFILL_GAP_SPREAD),
        )
        window_start = _parse_time(
            options.get(c.CONF_WINDOW_START, c.DEFAULT_WINDOW_START),
            c.DEFAULT_WINDOW_START,
        )
        window_end = _parse_time(
            options.get(c.CONF_WINDOW_END, c.DEFAULT_WINDOW_END), c.DEFAULT_WINDOW_END
        )
        if _window_minutes(window_start, window_end) < c.MIN_WINDOW_MINUTES:
            window_start = time.fromisoformat(c.DEFAULT_WINDOW_START)
            window_end = time.fromisoformat(c.DEFAULT_WINDOW_END)
        return cls(
            pause_min=pause_min,
            pause_max=pause_max,
            daily_cap=_clamp(
                options.get(c.CONF_DAILY_CAP),
                c.DEFAULT_DAILY_CAP,
                c.MIN_DAILY_CAP,
                c.MAX_DAILY_CAP,
            ),
            window_start=window_start,
            window_end=window_end,
            history_days=_clamp(
                options.get(c.CONF_HISTORY_DAYS),
                c.DEFAULT_HISTORY_DAYS,
                c.MIN_HISTORY_DAYS,
                c.MAX_HISTORY_DAYS,
            ),
            backfill_gap_min=gap_min,
            backfill_gap_max=gap_max,
            overlap_days=_clamp(
                options.get(c.CONF_OVERLAP_DAYS),
                c.DEFAULT_OVERLAP_DAYS,
                c.MIN_OVERLAP_DAYS,
                c.MAX_OVERLAP_DAYS,
            ),
            chunk_days=_clamp(
                options.get(c.CONF_CHUNK_DAYS),
                c.DEFAULT_CHUNK_DAYS,
                c.MIN_CHUNK_DAYS,
                c.MAX_CHUNK_DAYS,
            ),
        )

    def limiter_settings(self) -> LimiterSettings:
        """Return the part the request limiter needs."""
        return LimiterSettings(
            pause_min=float(self.pause_min),
            pause_max=float(self.pause_max),
            daily_cap=self.daily_cap,
        )


def _window_minutes(start: time, end: time) -> int:
    return (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)


def validate_options(options: Mapping[str, Any]) -> dict[str, str]:
    """Check what the options form submitted; return {field: error key}.

    The form's number fields already enforce each field's own range. This
    checks the rules that involve two fields.
    """
    errors: dict[str, str] = {}
    try:
        if (
            int(options[c.CONF_PAUSE_MAX])
            < int(options[c.CONF_PAUSE_MIN]) + c.MIN_PAUSE_SPREAD
        ):
            errors[c.CONF_PAUSE_MAX] = "pause_spread"
        if (
            int(options[c.CONF_BACKFILL_GAP_MAX])
            < int(options[c.CONF_BACKFILL_GAP_MIN]) + c.MIN_BACKFILL_GAP_SPREAD
        ):
            errors[c.CONF_BACKFILL_GAP_MAX] = "gap_spread"
        start = time.fromisoformat(str(options[c.CONF_WINDOW_START]))
        end = time.fromisoformat(str(options[c.CONF_WINDOW_END]))
    except KeyError, TypeError, ValueError:
        return {"base": "invalid_options"}
    if _window_minutes(start, end) < c.MIN_WINDOW_MINUTES:
        errors[c.CONF_WINDOW_END] = "window_too_short"
    return errors
