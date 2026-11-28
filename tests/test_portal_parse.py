"""Pure parsing for sign-in method B: login pages and portal API answers."""

from datetime import UTC, date, datetime, timedelta
import itertools
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.ckw_energy.errors import CkwApiError
from custom_components.ckw_energy.logic import aggregate_hourly
from custom_components.ckw_energy.model import MeterKind
from custom_components.ckw_energy.portal_parse import (
    LoginPage,
    PageKind,
    PortalAccount,
    build_account,
    classify_page,
    collapse_locations,
    is_code_page,
    normalize_page_id,
    parse_accounts,
    parse_contracts,
    parse_login_page,
    parse_measurements,
    sms_code_form,
    unwrap,
)

from .conftest import GPNR, POINT_CONSUMPTION, POINT_RETURN
from .portal_fakes import (
    LOCATION_ID,
    WRONG_CODE_TEXT,
    WRONG_PASSWORD_TEXT,
    accounts_payload,
    contract,
    contracts_payload,
    kc_page,
    local_rows,
    measurements_payload,
)

ZURICH = ZoneInfo("Europe/Zurich")
ACTION = (
    "https://id.ckw.ch/realms/CKW-prod/login-actions/authenticate"
    "?session_code=sc&execution=pw&client_id=dtp-web&tab_id=t1"
)

# --- login pages --------------------------------------------------------------


def test_login_page_in_the_recorded_shape() -> None:
    page = parse_login_page(kc_page("login.ftl", ACTION))
    assert page == LoginPage(page_id="login", login_action=ACTION)
    assert classify_page(page) is PageKind.CREDENTIALS
    assert not is_code_page(page)


def test_page_id_prefers_the_assignment_over_the_inline_values() -> None:
    text = (
        'const kcContext = {"pageId": "inline", "templateName": "template.ftl",};\n'
        'kcContext.pageId = "assigned.ftl";'
    )
    assert parse_login_page(text).page_id == "assigned"
    assert parse_login_page(text.split("\n")[0]).page_id == "template"
    assert parse_login_page('const kcContext = {"pageId": "inline",};').page_id == (
        "inline"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("login.ftl", "login"),
        (" Login-OTP.FTL ", "login-otp"),
        ("", None),
        (None, None),
    ],
)
def test_normalize_page_id(raw: str | None, expected: str | None) -> None:
    assert normalize_page_id(raw) == expected


def test_relative_and_escaped_login_action() -> None:
    text = 'kcContext = {"url": {"loginAction": "\\/realms\\/x\\/login-actions\\/authenticate?a=1&amp;b=2",},};'  # noqa: E501
    assert parse_login_page(text).login_action == (
        "/realms/x/login-actions/authenticate?a=1&b=2"
    )


def test_wrong_password_message_comes_from_the_field_messages() -> None:
    page = parse_login_page(
        kc_page("login.ftl", ACTION, field_error=WRONG_PASSWORD_TEXT)
    )
    assert page.message == "Ungültiger Benutzername oder Passwort."
    assert page.message_type == "error"
    assert classify_page(page) is PageKind.CREDENTIALS


def test_message_summary_is_decoded_and_reduced_to_plain_text() -> None:
    page = parse_login_page(kc_page("login-sms.ftl", ACTION, message=WRONG_CODE_TEXT))
    assert page.message == "Der Code ist ungültig."
    assert page.message_type == "error"

    html_message = "<b>Too many<\\/b>\\n   attempts &amp; errors"
    page = parse_login_page(kc_page("error.ftl", None, message=html_message))
    assert page.message == "Too many attempts & errors"

    long = parse_login_page(kc_page("error.ftl", None, message="x" * 1000))
    assert len(long.message or "") == 300
    assert (long.message or "").endswith("…")


def test_escaped_quote_in_a_field_message() -> None:
    page = parse_login_page(kc_page("login.ftl", ACTION, field_error="Don\\'t \\u00FC"))
    assert page.message == "Don't ü"


def test_page_without_kccontext() -> None:
    page = parse_login_page("<html><body>Just a moment...</body></html>")
    assert page == LoginPage()
    assert classify_page(page) is PageKind.UNKNOWN
    assert classify_page(parse_login_page("")) is PageKind.UNKNOWN


@pytest.mark.parametrize(
    ("page_id", "action", "kind"),
    [
        ("login.ftl", ACTION, PageKind.CREDENTIALS),
        ("login.ftl", None, PageKind.UNKNOWN),
        ("login-sms.ftl", ACTION, PageKind.CODE),
        ("login-otp.ftl", ACTION, PageKind.CODE),
        ("login-sms.ftl", None, PageKind.UNKNOWN),
        # Pages of CKW's theme and of Keycloak that have a form but do not
        # ask for an SMS code: never taken for the code step.
        ("phone-number-form.ftl", ACTION, PageKind.OTHER),
        ("login-reset-phone-number.ftl", ACTION, PageKind.OTHER),
        ("code.ftl", ACTION, PageKind.OTHER),
        ("login-reset-otp.ftl", ACTION, PageKind.OTHER),
        ("login-recovery-authn-code-input.ftl", ACTION, PageKind.OTHER),
        ("delete-credential.ftl", ACTION, PageKind.OTHER),
        ("idp-review-user-profile.ftl", ACTION, PageKind.OTHER),
        ("webauthn-authenticate.ftl", ACTION, PageKind.OTHER),
        ("sms-validation.ftl", ACTION, PageKind.OTHER),
        ("something-new.ftl", ACTION, PageKind.OTHER),
        ("login-page-expired.ftl", None, PageKind.EXPIRED),
        ("error.ftl", None, PageKind.ERROR),
        ("login-update-password.ftl", ACTION, PageKind.OTHER),
        ("login-config-totp.ftl", ACTION, PageKind.OTHER),
        ("terms.ftl", ACTION, PageKind.OTHER),
        ("info.ftl", None, PageKind.OTHER),
    ],
)
def test_classification(page_id: str, action: str | None, kind: PageKind) -> None:
    assert classify_page(parse_login_page(kc_page(page_id, action))) is kind


@pytest.mark.parametrize(
    ("page", "recognised"),
    [
        (LoginPage(page_id="login", login_action=ACTION), False),
        (LoginPage(page_id=None), False),
        (LoginPage(page_id="login-sms", login_action=ACTION), True),
        (LoginPage(page_id="login-otp", login_action=ACTION), True),
        (LoginPage(page_id="login-sms"), False),
        (LoginPage(page_id="mfa-step", login_action=ACTION), False),
        (LoginPage(page_id="phone-number-form", login_action=ACTION), False),
        (
            LoginPage(
                page_id="something", login_action=ACTION, field_names=("smsCode",)
            ),
            False,
        ),
        (
            LoginPage(
                page_id="login-config-totp", login_action=ACTION, field_names=("totp",)
            ),
            False,
        ),
    ],
)
def test_is_code_page(page: LoginPage, recognised: bool) -> None:
    assert is_code_page(page) is recognised


def test_inputs_are_found_for_the_debug_log() -> None:
    text = (
        kc_page("custom.ftl", ACTION)
        + '<form><input type="text" name="smsCode"><input NAME=\'other\' /></form>'
    )
    page = parse_login_page(text)
    assert page.field_names == ("smsCode", "other")
    # An input with a familiar name does not make an unknown page a code page.
    assert not is_code_page(page)
    assert classify_page(page) is PageKind.OTHER


def test_code_form_for_keycloaks_own_otp_page() -> None:
    assert sms_code_form(LoginPage(page_id="login-otp"), "123456") == {"otp": "123456"}


def test_code_form_for_ckws_sms_page_is_what_the_theme_posts() -> None:
    # docs/portal-api.md [T]: the hidden input `code` and the valueless
    # submit button `login`, nothing else.
    form = sms_code_form(LoginPage(page_id="login-sms"), "123456")
    assert form == {"code": "123456", "login": ""}


# --- accounts and contracts ---------------------------------------------------


def test_unwrap() -> None:
    assert unwrap({"status": {"type": "SUCCESS"}, "body": {"a": 1}}) == {"a": 1}
    for broken in (
        None,
        [],
        {"body": {}},
        {"status": None, "body": {}},
        {"status": {"type": "ERROR", "message": "secret detail"}, "body": None},
    ):
        with pytest.raises(CkwApiError) as caught:
            unwrap(broken)
        assert "secret detail" not in str(caught.value)


def test_accounts() -> None:
    body = unwrap(accounts_payload("0000002", GPNR))
    assert parse_accounts(body) == [
        PortalAccount("0000002", main=True),
        PortalAccount(GPNR, main=False),
    ]


@pytest.mark.parametrize("body", [None, {}, {"accounts": None}, {"accounts": []}])
def test_accounts_broken(body: Any) -> None:
    with pytest.raises(CkwApiError):
        parse_accounts(body)


def test_accounts_skip_entries_without_a_number_and_duplicates() -> None:
    body = {"accounts": [{"gpnr": ""}, "x", {"gpnr": GPNR}, {"gpnr": GPNR}]}
    assert parse_accounts(body) == [PortalAccount(GPNR)]


def test_contracts_become_delivery_points_with_what_a_fetch_needs() -> None:
    body = unwrap(
        contracts_payload(
            contract(),
            contract(POINT_RETURN, isFeedIn=True, supplyEndDate="2030-12-31"),
            contract(
                "CH1003600000000000000000000000003",
                "900002",
                isProduction="true",
                activeMeterGroupType=None,
                supplyStartDate="not a date",
            ),
        )
    )
    first, second, third = parse_contracts(body, GPNR)
    assert first.id == POINT_CONSUMPTION
    assert first.kind is MeterKind.CONSUMPTION
    assert first.supply_start == date(2020, 1, 1)
    assert first.supply_end is None
    assert first.extra == {
        "gpnr": GPNR,
        "location_id": LOCATION_ID,
        "meter_group_type": "BASIC",
    }
    assert second.kind is MeterKind.RETURN
    assert second.supply_end == date(2030, 12, 31)
    assert third.kind is MeterKind.PRODUCTION
    assert third.supply_start is None
    assert third.extra["location_id"] == "900002"
    assert third.extra["meter_group_type"] == "BASIC"


def test_contracts_skip_expired_incomplete_and_repeated_ones() -> None:
    body = {
        "activeContracts": [
            contract(),
            contract(),
            contract(meterId=""),
            contract(POINT_RETURN, locationId=None),
            "x",
        ],
        "expiredContracts": [contract(POINT_RETURN)],
    }
    assert [meter.id for meter in parse_contracts(body, GPNR)] == [POINT_CONSUMPTION]
    assert parse_contracts({}, GPNR) == []
    with pytest.raises(CkwApiError):
        parse_contracts([], GPNR)


def test_account_id_is_the_main_customer_number() -> None:
    meters = parse_contracts(unwrap(contracts_payload()), GPNR)
    account = build_account(
        [PortalAccount("0000002"), PortalAccount(GPNR, main=True)], meters + meters
    )
    assert account.id == GPNR
    assert [meter.id for meter in account.meters] == [POINT_CONSUMPTION]
    assert build_account([PortalAccount("0000002")], []).id == "0000002"
    with pytest.raises(CkwApiError):
        build_account([], [])


# --- measurements -------------------------------------------------------------


def body_of(rows: list[dict[str, Any]], kind: str | None = "consumption") -> Any:
    return unwrap(measurements_payload(rows, kind))


def test_a_normal_day_is_96_rows_converted_from_local_time() -> None:
    parsed = parse_measurements(
        body_of(local_rows(date(2026, 11, 21), date(2026, 11, 21))), ZURICH
    )
    assert parsed.kind is MeterKind.CONSUMPTION
    assert parsed.skipped_rows == 0
    assert len(parsed.rows) == 96
    # Midnight in Zurich is 23:00 UTC the day before in winter.
    assert parsed.rows[0].start_utc == datetime(2026, 11, 20, 23, 0, tzinfo=UTC)
    assert parsed.rows[-1].start_utc == datetime(2026, 11, 21, 22, 45, tzinfo=UTC)
    assert parsed.rows[0].energy_kwh == pytest.approx(0.25)
    assert parsed.rows[0].cost_chf == pytest.approx(0.05)


def test_summer_time_offset() -> None:
    parsed = parse_measurements(
        body_of(local_rows(date(2026, 7, 1), date(2026, 7, 1))), ZURICH
    )
    assert parsed.rows[0].start_utc == datetime(2026, 6, 30, 22, 0, tzinfo=UTC)


def rows_from(stamps: list[str]) -> list[dict[str, Any]]:
    return [
        {"timestampStartOfPeriod": stamp, "energy": "0.25", "amount": {"total": "0.05"}}
        for stamp in stamps
    ]


def quarter_stamps(day: str, hours: list[int]) -> list[str]:
    return [
        f"{day}T{hour:02d}:{minute:02d}" for hour in hours for minute in (0, 15, 30, 45)
    ]


def test_the_25_hour_day_keeps_both_passes_through_the_repeated_hour() -> None:
    """2026-10-25: 02:00-02:59 happens twice, so the day has 100 quarter hours."""
    hours = [0, 1, 2, 2, *range(3, 24)]
    parsed = parse_measurements(
        body_of(rows_from(quarter_stamps("2026-10-25", hours))), ZURICH
    )
    assert parsed.skipped_rows == 0
    assert len(parsed.rows) == 100
    starts = [row.start_utc for row in parsed.rows]
    assert starts[0] == datetime(2026, 10, 24, 22, 0, tzinfo=UTC)
    # First 02:00 is summer time (00:00 UTC), second 02:00 winter time (01:00 UTC).
    assert starts[8] == datetime(2026, 10, 25, 0, 0, tzinfo=UTC)
    assert starts[12] == datetime(2026, 10, 25, 1, 0, tzinfo=UTC)
    assert starts[-1] == datetime(2026, 10, 25, 22, 45, tzinfo=UTC)
    # No gap and no repeat: 100 consecutive quarter hours, 25 complete hours.
    assert {b - a for a, b in itertools.pairwise(starts)} == {timedelta(minutes=15)}
    hourly = aggregate_hourly(parsed.rows, 15)
    assert len(hourly) == 25
    assert all(hour.energy_kwh == pytest.approx(1.0) for hour in hourly)


def test_the_25_hour_day_with_the_repeated_hour_sent_only_once() -> None:
    """Then the later hour stays empty; nothing is counted twice or shifted."""
    parsed = parse_measurements(
        body_of(rows_from(quarter_stamps("2026-10-25", list(range(24))))), ZURICH
    )
    assert len(parsed.rows) == 96
    starts = {row.start_utc for row in parsed.rows}
    assert datetime(2026, 10, 25, 0, 0, tzinfo=UTC) in starts
    assert datetime(2026, 10, 25, 1, 0, tzinfo=UTC) not in starts
    assert datetime(2026, 10, 25, 2, 0, tzinfo=UTC) in starts
    assert len(aggregate_hourly(parsed.rows, 15)) == 24


def test_the_23_hour_day() -> None:
    """2026-03-29: 02:00-02:59 does not exist, so the day has 92 quarter hours."""
    hours = [0, 1, *range(3, 24)]
    parsed = parse_measurements(
        body_of(rows_from(quarter_stamps("2026-03-29", hours))), ZURICH
    )
    assert parsed.skipped_rows == 0
    assert len(parsed.rows) == 92
    starts = [row.start_utc for row in parsed.rows]
    assert starts[0] == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
    # 01:45 winter time is followed directly by 03:00 summer time.
    assert starts[7] == datetime(2026, 3, 29, 0, 45, tzinfo=UTC)
    assert starts[8] == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
    assert starts[-1] == datetime(2026, 3, 29, 21, 45, tzinfo=UTC)
    assert len(aggregate_hourly(parsed.rows, 15)) == 23


def test_the_23_hour_day_with_rows_for_the_hour_that_does_not_exist() -> None:
    parsed = parse_measurements(
        body_of(rows_from(quarter_stamps("2026-03-29", list(range(24))))), ZURICH
    )
    assert parsed.skipped_rows == 4
    assert len(parsed.rows) == 92


def test_rows_that_cannot_be_used_are_counted_and_left_out() -> None:
    rows = [
        {"timestampStartOfPeriod": "2026-11-21T00:00", "energy": "0.5"},
        {"timestampStartOfPeriod": "2026-11-21T00:15", "energy": None},
        {"timestampStartOfPeriod": "2026-11-21T00:20", "energy": "1"},
        {"timestampStartOfPeriod": "yesterday", "energy": "1"},
        {"timestampStartOfPeriod": "2026-11-21T00:45", "energy": "nan"},
        {"timestampStartOfPeriod": "2026-11-21T01:00", "energy": ""},
        {"energy": "1"},
        "x",
        {
            "timestampStartOfPeriod": "2026-11-21T01:15:00",
            "energy": 0.75,
            "amount": {"total": "not a number"},
        },
        {"timestampStartOfPeriod": "2026-11-21T01:30", "energy": "1", "amount": "x"},
    ]
    parsed = parse_measurements(body_of(rows), ZURICH)
    assert parsed.skipped_rows == 7
    assert [(row.energy_kwh, row.cost_chf) for row in parsed.rows] == [
        (0.5, None),
        (0.75, None),
        (1.0, None),
    ]


def test_rows_are_returned_in_time_order() -> None:
    rows = rows_from(["2026-11-21T00:15", "2026-11-21T00:00"])
    parsed = parse_measurements(body_of(rows), ZURICH)
    assert parsed.rows[0].start_utc < parsed.rows[1].start_utc


@pytest.mark.parametrize(
    ("word", "kind"),
    [
        ("consumption", MeterKind.CONSUMPTION),
        ("CONSUMPTION", MeterKind.CONSUMPTION),
        ("feed_in", MeterKind.RETURN),
        ("feedIn", MeterKind.RETURN),
        ("production", MeterKind.PRODUCTION),
        ("something else", None),
        (None, None),
    ],
)
def test_kind_of_an_answer(word: str | None, kind: MeterKind | None) -> None:
    assert parse_measurements(body_of([], word), ZURICH).kind is kind


def test_an_answer_for_today_is_empty_not_an_error() -> None:
    parsed = parse_measurements(body_of([]), ZURICH)
    assert parsed.rows == ()
    assert parse_measurements({"type": "consumption"}, ZURICH).rows == ()


@pytest.mark.parametrize("body", [None, [], {"measurements": "x"}])
def test_measurements_broken(body: Any) -> None:
    with pytest.raises(CkwApiError):
        parse_measurements(body, ZURICH)


def test_same_kind_contracts_of_one_location_become_one_delivery_point() -> None:
    """A measurement request names a location, not a contract."""
    second = "CH1003600000000000000000000000005"
    meters = parse_contracts(
        contracts_payload(
            contract(),
            contract(second, locationWithMultipleContracts=True),
            contract(POINT_RETURN, isFeedIn=True),
            contract("CH1003600000000000000000000000006", "900002"),
        )["body"],
        GPNR,
    )
    kept, merged = collapse_locations(meters)
    assert merged == 1
    assert [meter.id for meter in kept] == [
        POINT_CONSUMPTION,
        POINT_RETURN,
        "CH1003600000000000000000000000006",
    ]
    assert collapse_locations(kept) == (kept, 0)
