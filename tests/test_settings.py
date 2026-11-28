"""Options: defaults, safe limits and the rules that involve two fields."""

from datetime import time
from typing import Any

import pytest

from custom_components.ckw_energy import const as c
from custom_components.ckw_energy.settings import EntrySettings, validate_options


def valid_options(**overrides: Any) -> dict[str, Any]:
    options: dict[str, Any] = {
        c.CONF_PAUSE_MIN: c.DEFAULT_PAUSE_MIN,
        c.CONF_PAUSE_MAX: c.DEFAULT_PAUSE_MAX,
        c.CONF_DAILY_CAP: c.DEFAULT_DAILY_CAP,
        c.CONF_HISTORY_DAYS: c.DEFAULT_HISTORY_DAYS,
        c.CONF_BACKFILL_GAP_MIN: c.DEFAULT_BACKFILL_GAP_MIN,
        c.CONF_BACKFILL_GAP_MAX: c.DEFAULT_BACKFILL_GAP_MAX,
        c.CONF_OVERLAP_DAYS: c.DEFAULT_OVERLAP_DAYS,
        c.CONF_CHUNK_DAYS: c.DEFAULT_CHUNK_DAYS,
        c.CONF_WINDOW_START: c.DEFAULT_WINDOW_START,
        c.CONF_WINDOW_END: c.DEFAULT_WINDOW_END,
    }
    options.update(overrides)
    return options


def test_defaults_are_the_documented_ones() -> None:
    settings = EntrySettings.from_options({})
    assert (settings.pause_min, settings.pause_max) == (5, 20)
    assert settings.daily_cap == 40
    assert settings.window_start == time(5, 0)
    assert settings.window_end == time(9, 0)
    assert settings == EntrySettings()


def test_values_below_the_safe_minimum_are_raised_to_it() -> None:
    settings = EntrySettings.from_options(
        valid_options(
            **{
                c.CONF_PAUSE_MIN: 0,
                c.CONF_PAUSE_MAX: 0,
                c.CONF_DAILY_CAP: 100_000,
                c.CONF_BACKFILL_GAP_MIN: 0,
                c.CONF_BACKFILL_GAP_MAX: 0,
                c.CONF_OVERLAP_DAYS: 0,
                c.CONF_CHUNK_DAYS: 10_000,
                c.CONF_HISTORY_DAYS: -5,
            }
        )
    )
    assert settings.pause_min == c.MIN_PAUSE_MIN
    assert settings.pause_max >= settings.pause_min + c.MIN_PAUSE_SPREAD
    assert settings.pause_max >= c.MIN_PAUSE_MAX
    assert settings.daily_cap == c.MAX_DAILY_CAP
    assert settings.backfill_gap_min == c.MIN_BACKFILL_GAP_MIN
    assert (
        settings.backfill_gap_max
        >= settings.backfill_gap_min + c.MIN_BACKFILL_GAP_SPREAD
    )
    assert settings.overlap_days == c.MIN_OVERLAP_DAYS
    assert settings.chunk_days == c.MAX_CHUNK_DAYS
    assert settings.history_days == c.MIN_HISTORY_DAYS


def test_the_pause_always_stays_random() -> None:
    settings = EntrySettings.from_options(
        valid_options(**{c.CONF_PAUSE_MIN: 60, c.CONF_PAUSE_MAX: 10})
    )
    assert settings.pause_min == 60
    assert settings.pause_max == 60 + c.MIN_PAUSE_SPREAD


def test_garbage_falls_back_to_defaults() -> None:
    settings = EntrySettings.from_options(
        {
            c.CONF_PAUSE_MIN: "fast",
            c.CONF_DAILY_CAP: None,
            c.CONF_WINDOW_START: "soon",
            c.CONF_WINDOW_END: 7,
        }
    )
    assert settings == EntrySettings()


def test_a_window_that_is_too_short_or_reversed_is_replaced_by_the_default() -> None:
    for start, end in (("08:00:00", "08:30:00"), ("09:00:00", "05:00:00")):
        settings = EntrySettings.from_options(
            {c.CONF_WINDOW_START: start, c.CONF_WINDOW_END: end}
        )
        assert settings.window_start == time(5, 0)
        assert settings.window_end == time(9, 0)


def test_limiter_settings_carry_pause_and_cap() -> None:
    limiter = EntrySettings.from_options(
        valid_options(
            **{c.CONF_PAUSE_MIN: 10, c.CONF_PAUSE_MAX: 30, c.CONF_DAILY_CAP: 12}
        )
    ).limiter_settings()
    assert (limiter.pause_min, limiter.pause_max, limiter.daily_cap) == (10.0, 30.0, 12)


def test_validate_accepts_the_defaults() -> None:
    assert validate_options(valid_options()) == {}


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {c.CONF_PAUSE_MIN: 10, c.CONF_PAUSE_MAX: 11},
            {c.CONF_PAUSE_MAX: "pause_spread"},
        ),
        (
            {c.CONF_BACKFILL_GAP_MIN: 10, c.CONF_BACKFILL_GAP_MAX: 10},
            {c.CONF_BACKFILL_GAP_MAX: "gap_spread"},
        ),
        (
            {c.CONF_WINDOW_START: "06:00:00", c.CONF_WINDOW_END: "06:59:00"},
            {c.CONF_WINDOW_END: "window_too_short"},
        ),
        (
            {c.CONF_WINDOW_START: "22:00:00", c.CONF_WINDOW_END: "02:00:00"},
            {c.CONF_WINDOW_END: "window_too_short"},
        ),
        ({c.CONF_WINDOW_START: "whenever"}, {"base": "invalid_options"}),
        ({c.CONF_PAUSE_MIN: None}, {"base": "invalid_options"}),
    ],
)
def test_validate_reports_rules_between_two_fields(
    overrides: dict[str, Any], expected: dict[str, str]
) -> None:
    assert validate_options(valid_options(**overrides)) == expected


def test_validate_rejects_missing_fields() -> None:
    assert validate_options({}) == {"base": "invalid_options"}
