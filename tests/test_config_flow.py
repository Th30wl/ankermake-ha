"""Unit tests for the AnkerMake M5 config flow's pure helpers.

Covers credential-form parsing (login.json / token / email+password
priority) and the captcha extraction from login API errors. No Home
Assistant runtime needed — same stub style as the other test files.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from custom_components.ankermake import config_flow  # noqa: E402
from custom_components.ankermake.config_flow import (  # noqa: E402
    _captcha_from_api_error,
    _parse_credential_form,
)
from libflagship.httpapi import APIError  # noqa: E402


# ------------------------------------------------------- credential form parse


def test_token_path():
    errors, resolved = _parse_credential_form(
        {"auth_token": "***", "region": "us"}
    )
    assert errors == {}
    assert resolved["auth_token"] == "***"
    assert resolved["region"] == "us"
    assert resolved["email"] == ""
    assert resolved["password"] == ""  # no password in this form


def test_email_password_path():
    errors, resolved = _parse_credential_form(
        {"email": "a@b.c", "password": "***", "region": "eu"}
    )
    assert errors == {}
    assert resolved["auth_token"] == ""
    assert resolved["email"] == "a@b.c"
    assert resolved["password"] == "***"


def test_empty_form_needs_credentials():
    errors, _ = _parse_credential_form({})
    assert errors.get("base") == "no_credentials"


def test_email_without_password_is_incomplete():
    errors, _ = _parse_credential_form({"email": "a@b.c"})
    assert errors.get("base") == "no_credentials"


def test_login_json_wins_over_token_and_email():
    login_json = (
        '{"data": {"auth_token": "***", "ab_code": "RS", "email": "x@y.z"}}'
    )
    errors, resolved = _parse_credential_form(
        {
            "login_json": login_json,
            "auth_token": "***",
            "email": "a@b.c",
            "password": "***",
        }
    )
    assert errors == {}
    # RS -> eu (guess_region: US/CA/MX/BR/AR/CU/BS/AU/NZ are us, else eu)
    assert resolved["auth_token"] == "***"
    assert resolved["region"] == "eu"


def test_login_json_us_ab_code():
    login_json = '{"data": {"auth_token": "***", "ab_code": "US"}}'
    errors, resolved = _parse_credential_form({"login_json": login_json})
    assert errors == {}
    assert resolved["auth_token"] == "***"
    assert resolved["region"] == "us"


def test_garbage_login_json_is_rejected():
    errors, resolved = _parse_credential_form({"login_json": "not json"})
    assert errors.get("base") == "invalid_login_json"
    assert resolved["auth_token"] == ""


def test_unknown_region_falls_back_to_eu():
    errors, resolved = _parse_credential_form({"auth_token": "***", "region": "zz"})
    assert errors == {}
    assert resolved["region"] == "eu"


# ------------------------------------------------------------------- captcha


def test_mro_entry_steps_not_shadowed():
    """The mixin's entry steps must win over ConfigFlow's base versions."""
    from custom_components.ankermake.config_flow import (
        AnkerMakeConfigFlow,
        AnkerMakeOptionsFlow,
        _AnkerMakeFlowBase,
    )

    assert AnkerMakeConfigFlow.async_step_user is _AnkerMakeFlowBase.async_step_user
    assert AnkerMakeOptionsFlow.async_step_init is _AnkerMakeFlowBase.async_step_init
    assert AnkerMakeConfigFlow.async_step_captcha is _AnkerMakeFlowBase.async_step_captcha


def test_captcha_extracted_from_api_error():
    err = APIError(
        "captcha required",
        json={
            "code": 2,
            "msg": "captcha",
            "data": {"captcha_id": "abc123", "item": "https://x/c.png"},
        },
    )
    assert _captcha_from_api_error(err) == {
        "id": "abc123",
        "img": "https://x/c.png",
    }


def test_captcha_absent_for_plain_error():
    err = APIError("bad credentials", json={"code": 401, "msg": "nope", "data": {}})
    assert _captcha_from_api_error(err) is None


def test_captcha_absent_without_json():
    assert _captcha_from_api_error(APIError("boom")) is None


# ------------------------------------------------- region / password / url


def test_login_json_without_ab_code_keeps_selected_region():
    login_json = '{"data": {"auth_token": "***"}}'
    errors, resolved = _parse_credential_form(
        {"login_json": login_json, "region": "us"}
    )
    assert errors == {}
    assert resolved["region"] == "us"  # not silently forced to "eu"


def test_region_from_ab_code():
    assert config_flow._region_from_ab_code("US", "eu") == "us"
    assert config_flow._region_from_ab_code("DE", "us") == "eu"
    assert config_flow._region_from_ab_code("", "us") == "us"
    assert config_flow._region_from_ab_code(None, "us") == "us"


def test_password_is_not_stripped():
    errors, resolved = _parse_credential_form(
        {"email": " a@b.c ", "password": " pw with spaces "}
    )
    assert errors == {}
    assert resolved["email"] == "a@b.c"
    assert resolved["password"] == " pw with spaces "


def test_captcha_image_url():
    url = config_flow._captcha_image_url
    assert url("https://x/c.png", "eu") == "https://x/c.png"
    assert url("data:image/png;base64,AAAA", "eu") == "data:image/png;base64,AAAA"
    assert url("/c.png", "us") == "https://make-app.ankermake.com/c.png"
    assert url("c.png", "zz") == "https://make-app-eu.ankermake.com/c.png"
    assert url("", "eu") == ""


# ------------------------------------------------------- flow-level harness


class _FakeEntry:
    entry_id = "e1"
    title = "My M5"
    data = {
        "email": "a@b.c",
        "password": "stored-pw",
        "region": "eu",
        "printer_sn": "SN1",
    }


def _options_flow():
    class _Flow(config_flow.AnkerMakeOptionsFlow):
        config_entry = _FakeEntry  # bypass the hass-backed property

    flow = _Flow()
    flow.flow_id = "f1"
    flow.handler = "e1"
    return flow


def test_options_empty_submit_with_prefilled_email_relogs_in():
    """The form prefills the stored email; that still counts as 'empty'."""
    flow = _options_flow()
    calls = []

    async def fake_login(email, password, region, **kwargs):
        calls.append((email, password, region))
        return "fresh-token", "eu"

    async def fake_continue(resolved, errors):
        calls.append(resolved["auth_token"])
        return {"type": "create_entry"}

    flow._async_login = fake_login
    flow._async_continue = fake_continue
    result = asyncio.run(
        flow.async_step_init({"email": "a@b.c", "region": "eu"})
    )
    assert result == {"type": "create_entry"}
    assert calls == [("a@b.c", "stored-pw", "eu"), "fresh-token"]


def test_options_other_email_without_password_is_rejected():
    flow = _options_flow()
    result = asyncio.run(flow.async_step_init({"email": "other@x.y"}))
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "no_credentials"}


def test_options_flow_only_offers_its_own_printer():
    flow = _options_flow()
    printers = [{"station_sn": "SN0"}, {"station_sn": "SN1"}]
    assert flow._filter_printers(printers) == [{"station_sn": "SN1"}]
    assert flow._no_printer_error == "printer_not_found"
    # The config flow keeps every printer.
    cfg = config_flow.AnkerMakeConfigFlow()
    assert cfg._filter_printers(printers) == printers


def test_captcha_step_auth_error_returns_to_credential_form():
    flow = _options_flow()
    flow._captcha = config_flow._CaptchaNeeded("cid", "/c.png")
    flow._pending = {"email": "a@b.c", "password": "bad", "region": "eu"}

    async def fake_login(*args, **kwargs):
        raise APIError("wrong password")

    flow._async_login = fake_login
    result = asyncio.run(flow.async_step_captcha({"captcha_answer": "x"}))
    assert result["step_id"] == "init"
    assert result["errors"] == {"base": "invalid_auth"}


def test_captcha_retry_shows_new_captcha():
    flow = _options_flow()
    flow._captcha = config_flow._CaptchaNeeded("cid", "/old.png")
    flow._pending = {"email": "a@b.c", "password": "pw", "region": "us"}

    async def fake_login(*args, **kwargs):
        raise config_flow._CaptchaNeeded("cid2", "/new.png")

    flow._async_login = fake_login
    result = asyncio.run(flow.async_step_captcha({"captcha_answer": "x"}))
    assert result["step_id"] == "captcha"
    assert result["errors"] == {"captcha_answer": "invalid_captcha"}
    assert result["description_placeholders"]["captcha_url"] == (
        "https://make-app.ankermake.com/new.png"
    )
    assert flow._captcha.captcha_id == "cid2"


def test_strings_and_translation_parity():
    base = ROOT / "custom_components" / "ankermake"
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((base / "translations" / "en.json").read_text(encoding="utf-8"))
    assert strings == en
    # Every error key the flows can raise is translated for both flows.
    for flow in ("config", "options"):
        for key in ("invalid_auth", "invalid_login_json", "invalid_captcha",
                    "no_printers", "no_credentials"):
            assert key in strings[flow]["error"], (flow, key)
    assert "printer_not_found" in strings["options"]["error"]


if __name__ == "__main__":  # standalone run
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok  {name}")
            except Exception as err:  # noqa: BLE001
                failures += 1
                print(f"  FAIL {name}: {err!r}")
    sys.exit(1 if failures else 0)