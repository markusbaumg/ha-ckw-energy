"""Rules about the code base itself: pure modules, translations, manifest."""

import ast
import json
from pathlib import Path
from typing import Any

import pytest

PACKAGE = Path(__file__).parent.parent / "custom_components" / "ckw_energy"

# Modules that must work without Home Assistant.
PURE_MODULES = (
    "auth",
    "backend",
    "const",
    "errors",
    "limiter",
    "logic",
    "model",
    "openenergy",
    "openenergy_parse",
    "portal",
    "portal_login",
    "portal_parse",
    "schedule",
    "settings",
)


def imported_modules(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return names


@pytest.mark.parametrize("module", PURE_MODULES)
def test_pure_modules_do_not_import_home_assistant(module: str) -> None:
    imports = imported_modules(PACKAGE / f"{module}.py")
    assert not {name for name in imports if name.startswith("homeassistant")}
    # ... and not indirectly through a sibling that does.
    siblings = {name.lstrip(".") for name in imports if name.startswith(".")}
    assert siblings <= set(PURE_MODULES) | {""}


def test_package_import_is_not_needed_by_pure_modules() -> None:
    for module in PURE_MODULES:
        tree = ast.parse((PACKAGE / f"{module}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level and not node.module:
                # "from . import x" is fine only for pure siblings.
                assert {alias.name for alias in node.names} <= set(PURE_MODULES)


def flatten(data: dict[str, Any], prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            flat.update(flatten(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def load(name: str) -> dict[str, Any]:
    return json.loads((PACKAGE / name).read_text(encoding="utf-8"))


def test_english_translation_is_the_strings_file() -> None:
    assert load("translations/en.json") == load("strings.json")


def test_german_translation_has_the_same_keys_and_placeholders() -> None:
    english = flatten(load("strings.json"))
    german = flatten(load("translations/de.json"))
    assert set(german) == set(english)
    for key, text in english.items():
        for placeholder in (
            "{docs_url}",
            "{redirect_uri}",
            "{title}",
            "{error}",
            "{message}",
            "{email}",
        ):
            assert (placeholder in text) == (placeholder in german[key]), key


def test_every_key_the_code_uses_is_translated() -> None:
    strings = load("strings.json")
    source = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    settings = (PACKAGE / "settings.py").read_text(encoding="utf-8")
    for reason in (
        "already_configured",
        "wrong_account",
        "no_meters",
        "forbidden",
        "invalid_auth",
        "rate_limited",
        "cannot_connect",
        "portal_forbidden",
        "no_time_zone",
    ):
        assert f'"{reason}"' in source
        assert reason in strings["config"]["abort"]
    # Home Assistant shows its own texts for these (the OAuth helper's shared
    # reasons and the default reason of a finished reauth); a text of ours
    # would never be displayed.
    for reason in (
        "reauth_successful",
        "missing_configuration",
        "no_url_available",
        "authorize_url_timeout",
        "oauth_error",
        "oauth_failed",
        "oauth_timeout",
        "oauth_unauthorized",
        "user_rejected_authorize",
    ):
        assert reason not in strings["config"]["abort"]
    for error in ("pause_spread", "gap_spread", "window_too_short", "invalid_options"):
        assert f'"{error}"' in settings
        assert error in strings["options"]["error"]
    assert "client_id_required" in strings["config"]["error"]
    for error in (
        "credentials_required",
        "code_required",
        "invalid_auth",
        "invalid_code",
        "login_expired",
        "login_failed",
        "unexpected_page",
        "cannot_connect",
        "account_unreachable",
    ):
        assert f'"{error}"' in source
        assert error in strings["config"]["error"]
        # Placeholders are only relied on in descriptions.
        assert "{" not in strings["config"]["error"][error]
    assert set(strings["config"]["step"]) == {
        "user",
        "openenergy",
        "portal",
        "portal_code",
        "reauth_confirm",
        "portal_reauth",
        "account_retry",
    }
    for step in ("portal", "portal_code", "portal_reauth"):
        # CKW's own error text is shown through this placeholder.
        assert "{message}" in strings["config"]["step"][step]["description"]
        assert f'"{step}"' in source or step == "portal"
    assert set(strings["config"]["step"]["user"]["menu_options"]) == {
        "openenergy",
        "portal",
    }


def test_nothing_is_left_of_the_stub() -> None:
    for path in PACKAGE.rglob("*"):
        if path.suffix in (".py", ".json"):
            text = path.read_text(encoding="utf-8")
            assert "STUB" not in text, path.name
            assert "not_implemented" not in text, path.name


def test_the_password_is_never_written_to_the_entry() -> None:
    """The form field names for password and code appear in the flow only."""
    for path in PACKAGE.glob("*.py"):
        if path.name in ("config_flow.py", "const.py"):
            continue
        text = path.read_text(encoding="utf-8")
        assert "FIELD_PASSWORD" not in text, path.name
        assert "FIELD_CODE" not in text, path.name
    flow = (PACKAGE / "config_flow.py").read_text(encoding="utf-8")
    # The only data a portal entry gets from the sign-in.
    assert (
        "auth_data={ c.CONF_EMAIL: self._portal_email, c.CONF_TOKEN: tokens.token, }"
        in " ".join(flow.split())
    )


def test_manifest() -> None:
    manifest = load("manifest.json")
    assert manifest["domain"] == "ckw_energy"
    assert manifest["config_flow"] is True
    assert manifest["requirements"] == []
    assert manifest["codeowners"] == []
    assert manifest["iot_class"] == "cloud_polling"
    assert manifest["integration_type"] == "service"
    assert "recorder" in manifest["dependencies"]
    assert manifest["documentation"] == "https://github.com/markusbaumg/ha-ckw-energy"
    assert manifest["issue_tracker"].startswith(manifest["documentation"])
    assert manifest["version"]


def test_portal_requests_have_no_way_around_the_limiter() -> None:
    """Each module has one place that touches the network, behind the limiter."""
    login = (PACKAGE / "portal_login.py").read_text(encoding="utf-8")
    assert login.count("session.request(") == 1
    # Its two callers: the login (inside `limiter.call`) and the refresh
    # function, which only the TokenManager runs, inside `limiter.call` too.
    assert login.count("_async_send(") == 3
    assert login.count("self._limiter.call(") == 1
    assert "lambda: _async_send(" in login

    portal = (PACKAGE / "portal.py").read_text(encoding="utf-8")
    assert portal.count("session.request(") == 1
    # The client is only ever called through the backend's `_request`.
    assert portal.count("self._client.async_") == portal.count("lambda token")
    backend = (PACKAGE / "backend.py").read_text(encoding="utf-8")
    assert "await self.limiter.call(" in backend
    auth = (PACKAGE / "auth.py").read_text(encoding="utf-8")
    assert "await self._limiter.call(" in auth
