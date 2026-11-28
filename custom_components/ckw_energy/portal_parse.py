"""Turn what the myCKW portal sends into the internal model.

No Home Assistant imports and no I/O. Two kinds of input:

* the Keycloak login pages (HTML with a `kcContext` JavaScript object), and
* the JSON answers of the portal's data API.

Everything known about both is in docs/portal-api.md. Which page asks for
the SMS code and what its form posts is taken from CKW's public login theme
(`is_code_page`, `sms_code_form`); what the server answers to it has not been
observed.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from enum import StrEnum
import html
import json
import re
from typing import Any

from .errors import CkwApiError
from .logic import localize_naive
from .model import (
    Account,
    DiscoveredMeter,
    IntervalRow,
    MeterKind,
    MeterSeries,
    parse_date,
    parse_number,
)

INTERVAL_MINUTES = 15

# Keys of `DiscoveredMeter.extra` for a portal contract.
EXTRA_GPNR = "gpnr"
EXTRA_LOCATION_ID = "location_id"
EXTRA_METER_GROUP = "meter_group_type"

# --- Login pages ---------------------------------------------------------------

# A JSON string literal, as Keycloak writes it into the page.
_STRING = r'"((?:[^"\\]|\\.)*)"'
_PAGE_ID_ASSIGNED = re.compile(r"kcContext\.pageId\s*=\s*" + _STRING)
_TEMPLATE_NAME = re.compile(r'"templateName"\s*:\s*' + _STRING)
_PAGE_ID_INLINE = re.compile(r'"pageId"\s*:\s*' + _STRING)
_LOGIN_ACTION = re.compile(r'"loginAction"\s*:\s*' + _STRING)
_MESSAGE_BLOCK = re.compile(r'"message"\s*:\s*\{([^{}]*)\}')
_SUMMARY = re.compile(r'"summary"\s*:\s*' + _STRING)
_TYPE = re.compile(r'"type"\s*:\s*' + _STRING)
_FIELD_GET = re.compile(r'"get"\s*:\s*function[^\n]*')
_RETURN_TEXT = re.compile(r"return\s+'((?:[^'\\]|\\.)*)'")
_INPUT_NAME = re.compile(
    r"""<input\b[^>]*?\bname\s*=\s*["']([^"']+)["']""", re.IGNORECASE
)
_JS_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")

MESSAGE_MAX_LENGTH = 300

PAGE_LOGIN = "login"
PAGE_ERROR = "error"
PAGE_EXPIRED = "login-page-expired"

PAGE_SMS = "login-sms"
PAGE_OTP = "login-otp"
# The pages that ask for a one-time code. `login-sms` is the SMS step of CKW's
# theme; `login-otp` is Keycloak's own page for a code from an authenticator
# app, which the theme can also render (not expected for the portal, kept in
# case an account is set up that way).
CODE_PAGES = frozenset({PAGE_SMS, PAGE_OTP})


class PageKind(StrEnum):
    """What a login page asks for."""

    CREDENTIALS = "credentials"
    CODE = "code"
    EXPIRED = "expired"
    ERROR = "error"
    OTHER = "other"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LoginPage:
    """The parts of a Keycloak login page this integration looks at."""

    # Template name without ".ftl", lower case ("login", "login-otp"); None
    # when the page has no kcContext.
    page_id: str | None = None
    # Where the page's form is posted to. May be relative.
    login_action: str | None = None
    # Text Keycloak shows to the user (an error, usually), plain text.
    message: str | None = None
    message_type: str | None = None
    # Names of <input> elements, if the page has any (CKW's theme renders its
    # forms with JavaScript, so there are normally none).
    field_names: tuple[str, ...] = ()


def _json_string(raw: str) -> str:
    """Decode the inside of a JSON string literal; HTML entities included."""
    try:
        value = json.loads(f'"{raw}"')
    except ValueError:
        value = raw.replace("\\/", "/")
    return html.unescape(str(value))


def _js_string(raw: str) -> str:
    """Decode the inside of a single-quoted JavaScript string literal."""

    def _replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token[0] == "u" and len(token) == 5:
            return chr(int(token[1:], 16))
        return {"n": "\n", "t": "\t", "r": "\r"}.get(token, token)

    return html.unescape(_JS_ESCAPE.sub(_replace, raw))


def _plain(text: str | None) -> str | None:
    """Return a message as one short line of plain text, or None if empty."""
    if not text:
        return None
    cleaned = _SPACE.sub(" ", _TAG.sub("", text)).strip()
    if not cleaned:
        return None
    if len(cleaned) > MESSAGE_MAX_LENGTH:
        cleaned = cleaned[: MESSAGE_MAX_LENGTH - 1].rstrip() + "…"
    return cleaned


def normalize_page_id(value: str | None) -> str | None:
    """Return "login" for "login.ftl", "Login.FTL" and "login"."""
    if not value:
        return None
    cleaned = value.strip().lower().removesuffix(".ftl")
    return cleaned or None


def parse_login_page(text: str) -> LoginPage:
    """Read page id, form target and message out of a Keycloak login page.

    The `kcContext` object in the page is a JavaScript literal with functions
    and trailing commas, not JSON, so single values are picked out instead of
    parsing the whole thing. The page id is taken from the assignment
    `kcContext.pageId = "login.ftl"`, else from `"templateName"`, else from an
    inline `"pageId"`.

    An error can appear in two places: `"message": {"summary", "type"}`, or as
    a per-field text inside the `messagesPerField.get` function (that is where
    Keycloak puts "invalid username or password").
    """
    page_id: str | None = None
    for pattern in (_PAGE_ID_ASSIGNED, _TEMPLATE_NAME, _PAGE_ID_INLINE):
        if match := pattern.search(text):
            page_id = normalize_page_id(_json_string(match.group(1)))
            if page_id:
                break

    action_match = _LOGIN_ACTION.search(text)
    login_action = _json_string(action_match.group(1)) if action_match else None

    message: str | None = None
    message_type: str | None = None
    if block := _MESSAGE_BLOCK.search(text):
        if summary := _SUMMARY.search(block.group(1)):
            message = _plain(_json_string(summary.group(1)))
        if kind := _TYPE.search(block.group(1)):
            message_type = _json_string(kind.group(1)).lower() or None
    if message is None and (getter := _FIELD_GET.search(text)):
        for found in _RETURN_TEXT.finditer(getter.group(0)):
            if field_message := _plain(_js_string(found.group(1))):
                message = field_message
                message_type = "error"
                break

    names = tuple(dict.fromkeys(_INPUT_NAME.findall(text)))
    return LoginPage(
        page_id=page_id,
        login_action=login_action or None,
        message=message,
        message_type=message_type,
        field_names=names,
    )


def is_code_page(page: LoginPage) -> bool:
    """Return True if the page asks for a one-time code.

    Only the two pages known to do so count. Every other page that follows
    the password (the theme has, for instance, `phone-number-form` for an
    account without a mobile number) asks for something this integration
    cannot answer, and the login ends with a message that names the page.
    """
    return page.page_id in CODE_PAGES and bool(page.login_action)


def sms_code_form(page: LoginPage, code: str) -> dict[str, str]:
    """Return the form fields to post for the one-time code.

    `login-sms` (CKW's theme): the field `code` and the submit button
    `login`, which a browser sends without a value. `login-otp` (Keycloak's
    own page): the field `otp`.
    """
    if page.page_id == PAGE_OTP:
        return {"otp": code}
    return {"code": code, "login": ""}


def classify_page(page: LoginPage) -> PageKind:
    """Decide which step of the login a page is."""
    if page.page_id is None:
        return PageKind.UNKNOWN
    if page.page_id == PAGE_LOGIN:
        return PageKind.CREDENTIALS if page.login_action else PageKind.UNKNOWN
    if page.page_id == PAGE_EXPIRED:
        return PageKind.EXPIRED
    if page.page_id == PAGE_ERROR:
        return PageKind.ERROR
    if page.page_id in CODE_PAGES:
        return PageKind.CODE if page.login_action else PageKind.UNKNOWN
    return PageKind.OTHER


# --- Data API --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PortalAccount:
    """One customer account (`gpnr`) the login can see."""

    gpnr: str
    main: bool = False


@dataclass(frozen=True, slots=True)
class ParsedPortalMeasurements:
    """Result of parsing one measurement answer (one location)."""

    # What the answer says it measures; None if it does not say or the word
    # is not known.
    kind: MeterKind | None
    rows: tuple[IntervalRow, ...]
    # Rows that could not be used. Counted, never logged with their content.
    skipped_rows: int


# `body.type` of a measurement answer. Only "consumption" was observed; the
# other spellings are guesses.
_KIND_BY_TYPE = {
    "consumption": MeterKind.CONSUMPTION,
    "feedin": MeterKind.RETURN,
    "return": MeterKind.RETURN,
    "production": MeterKind.PRODUCTION,
}


def unwrap(payload: Any) -> Any:
    """Return the `body` of a portal answer, or raise if it reports an error.

    Every answer is `{"status": {"type": "SUCCESS" | "ERROR", ...}, "body"}`.
    The status message is not put into the error: it could repeat request
    details.
    """
    if not isinstance(payload, Mapping):
        raise CkwApiError("portal answer is not an object")
    status = payload.get("status")
    status_type = (
        str(status.get("type") or "").upper() if isinstance(status, Mapping) else ""
    )
    if status_type != "SUCCESS":
        raise CkwApiError(f"portal answer has status {status_type or 'missing'}")
    return payload.get("body")


def _flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def parse_accounts(body: Any) -> list[PortalAccount]:
    """Parse the body of GET /account-api/api/v1/account."""
    if not isinstance(body, Mapping) or not isinstance(body.get("accounts"), list):
        raise CkwApiError("account answer has no account list")
    accounts: dict[str, PortalAccount] = {}
    for item in body["accounts"]:
        if not isinstance(item, Mapping):
            continue
        gpnr = str(item.get("gpnr") or "").strip()
        if gpnr and gpnr not in accounts:
            accounts[gpnr] = PortalAccount(gpnr, _flag(item.get("mainAccount")))
    if not accounts:
        raise CkwApiError("account answer lists no account")
    return list(accounts.values())


def parse_contracts(body: Any, gpnr: str) -> list[DiscoveredMeter]:
    """Parse the body of GET /account-api/api/v2/account/contracts.

    Active contracts only. A contract becomes one delivery point; what is
    needed to fetch its measurements later goes into `extra`.
    """
    if not isinstance(body, Mapping):
        raise CkwApiError("contract answer is not an object")
    meters: dict[str, DiscoveredMeter] = {}
    for item in body.get("activeContracts") or []:
        if not isinstance(item, Mapping):
            continue
        point = str(item.get("meterId") or "").strip()
        location = str(item.get("locationId") or "").strip()
        if not point or not location or point in meters:
            continue
        if _flag(item.get("isFeedIn")):
            kind = MeterKind.RETURN
        elif _flag(item.get("isProduction")):
            kind = MeterKind.PRODUCTION
        else:
            kind = MeterKind.CONSUMPTION
        meters[point] = DiscoveredMeter(
            id=point,
            kind=kind,
            supply_start=parse_date(item.get("supplyStartDate")),
            supply_end=parse_date(item.get("supplyEndDate")),
            extra={
                EXTRA_GPNR: gpnr,
                EXTRA_LOCATION_ID: location,
                EXTRA_METER_GROUP: str(item.get("activeMeterGroupType") or "BASIC"),
            },
        )
    return list(meters.values())


def collapse_locations(
    meters: Sequence[DiscoveredMeter],
) -> tuple[list[DiscoveredMeter], int]:
    """Keep one delivery point per location, meter group and kind.

    A measurement request names a location and a meter group, not a contract,
    and its answer is a single series. Two contracts of the same kind at one
    location therefore cannot be told apart in the data: the first one stands
    for the location, the others are left out. Returns the kept meters and
    how many were left out.
    """
    kept: dict[tuple[str, str, str, MeterKind], DiscoveredMeter] = {}
    for meter in meters:
        key = (
            meter.extra.get(EXTRA_GPNR, ""),
            meter.extra.get(EXTRA_LOCATION_ID, ""),
            meter.extra.get(EXTRA_METER_GROUP, ""),
            meter.kind,
        )
        kept.setdefault(key, meter)
    return list(kept.values()), len(meters) - len(kept)


def build_account(
    accounts: Sequence[PortalAccount], meters: Sequence[DiscoveredMeter]
) -> Account:
    """Combine all customer accounts of a login into one `Account`.

    The id is the customer number of the main account (the first one if none
    is marked), so it stays the same from login to login.
    """
    if not accounts:
        raise CkwApiError("no account")
    main = next((item for item in accounts if item.main), accounts[0])
    unique: dict[str, DiscoveredMeter] = {}
    for meter in meters:
        unique.setdefault(meter.id, meter)
    return Account(id=main.gpnr, meters=tuple(unique.values()))


def _naive_start(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace(" ", "T"))
    except ValueError:
        return None
    if parsed.minute % INTERVAL_MINUTES or parsed.second or parsed.microsecond:
        return None
    return parsed


def parse_measurements(body: Any, tz: tzinfo) -> ParsedPortalMeasurements:
    """Parse the body of POST .../measurements/location (FIFTEEN_MINUTES).

    `timestampStartOfPeriod` is local wall-clock time without an offset. The
    rows are converted to UTC in the order CKW sent them, which is what tells
    the two passes through the repeated hour of the 25-hour day apart (see
    `logic.localize_naive`). Every row with a readable timestamp takes part in
    that, also one whose energy is missing: it is dropped only afterwards, so
    it cannot shift the rows of the second pass into the first. A timestamp
    that does not exist on the 23-hour day is dropped. `energy` is kWh,
    `amount.total` CHF.
    """
    if not isinstance(body, Mapping):
        raise CkwApiError("measurement answer is not an object")
    items = body.get("measurements")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise CkwApiError("measurement answer has no measurement list")

    skipped = 0
    timed: list[tuple[datetime, float | None, float | None]] = []
    for item in items:
        if not isinstance(item, Mapping):
            skipped += 1
            continue
        start = _naive_start(item.get("timestampStartOfPeriod"))
        if start is None:
            skipped += 1
            continue
        amount = item.get("amount")
        cost = (
            parse_number(amount.get("total")) if isinstance(amount, Mapping) else None
        )
        timed.append((start, parse_number(item.get("energy")), cost))

    rows: list[IntervalRow] = []
    starts = localize_naive([start for start, _, _ in timed], tz)
    for start_utc, (_, energy, cost) in zip(starts, timed, strict=True):
        if start_utc is None or energy is None:
            skipped += 1
            continue
        rows.append(IntervalRow(start_utc=start_utc, energy_kwh=energy, cost_chf=cost))

    kind = _KIND_BY_TYPE.get(
        str(body.get("type") or "").lower().replace("_", "").replace("-", "")
    )
    return ParsedPortalMeasurements(
        kind=kind,
        rows=tuple(sorted(rows, key=lambda row: row.start_utc)),
        skipped_rows=skipped,
    )


def series_for(point_id: str, parsed: ParsedPortalMeasurements) -> MeterSeries:
    """Wrap parsed rows as the series of one delivery point."""
    return MeterSeries(
        delivery_point_id=point_id,
        rows=parsed.rows,
        interval_minutes=INTERVAL_MINUTES,
    )
