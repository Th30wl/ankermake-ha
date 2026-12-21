"""Config flow for the AnkerMake M5 integration.

Three credential paths, in priority order:

1. a pasted ``login.json`` / ``login_info.json`` (AnkerMake Slicer or
   eufyMake Studio) — the region is derived from its ``ab_code``;
2. a bare API auth token;
3. a **direct email + password login** against ``/v2/passport/login``
   (ECDH-encrypted password), including the captcha round-trip the API
   may demand. The password is stored on the entry so the options flow
   can silently re-login when the token expires.

The options flow re-runs the same steps so an expired token can be
refreshed; submitting it empty re-logs in with the stored credentials.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

# Make the vendored libflagship package importable: the integration dir has
# to be on sys.path BEFORE libflagship is imported (handover spec section 1).
_VENDOR_DIR = str(Path(__file__).parent)
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

from libflagship import logincache
from libflagship.httpapi import (
    APIError,
    AnkerHTTPApi,
    AnkerHTTPAppApiV1,
    AnkerHTTPPassportApiV1,
    AnkerHTTPPassportApiV2,
)

try:  # HA >= 2026.x validates with probatio (voluptuous-compatible API)
    import probatio as vol
except ImportError:  # pragma: no cover - older HA cores
    import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.helpers import selector

from .const import (
    CONF_AUTH_TOKEN,
    CONF_EMAIL,
    CONF_MQTT_KEY,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_USERNAME,
    CONF_P2P_DUID,
    CONF_P2P_KEY,
    CONF_PASSWORD,
    CONF_PRINTER_IP,
    CONF_PRINTER_MODEL,
    CONF_PRINTER_NAME,
    CONF_PRINTER_SN,
    CONF_REGION,
    CONF_USER_ID,
    DOMAIN,
    ENTRY_VERSION,
    REGIONS,
)
from .models import extract_dsk_key

_LOGGER = logging.getLogger(__name__)

FALLBACK_TITLE = "AnkerMake M5"

# Printer-dict field the DSK (camera live-view) key is merged into.
DSK_KEY_FIELD = "_dsk_key"

REGION_OPTIONS: list[selector.SelectOptionDict] = [
    selector.SelectOptionDict(value="eu", label="EU"),
    selector.SelectOptionDict(value="us", label="US"),
]


class _CaptchaNeeded(Exception):
    """The login API answered with a captcha challenge instead of a token."""

    def __init__(self, captcha_id: str, img: str) -> None:
        super().__init__(f"captcha required (id={captcha_id})")
        self.captcha_id = captcha_id
        self.img = img


def _captcha_from_api_error(err: APIError) -> dict[str, str] | None:
    """Extract ``{"id", "img"}`` from a login :class:`APIError`, if present."""
    jsn = getattr(err, "json", None)
    if isinstance(jsn, dict):
        data = jsn.get("data")
        if isinstance(data, dict) and "captcha_id" in data:
            return {"id": str(data["captcha_id"]), "img": str(data.get("item") or "")}
    return None


def _region_from_ab_code(ab_code: Any, fallback: str) -> str:
    """Derive the region from an ``ab_code`` country code.

    ``logincache.guess_region`` maps *anything* unknown (including a missing
    code) to ``eu``; only trust it when a code is actually present, so a
    user-selected ``us`` region is not silently replaced.
    """
    code = str(ab_code or "").strip()
    return logincache.guess_region(code) if code else fallback


def _captcha_image_url(img: str, region: str) -> str:
    """Absolute captcha image URL (relative paths resolved per region)."""
    if not img or img.startswith(("http://", "https://", "data:")):
        return img
    host = AnkerHTTPApi.hosts.get(region) or AnkerHTTPApi.hosts["eu"]
    return f"https://{host}{img if img.startswith('/') else '/' + img}"


def _parse_credential_form(
    user_input: dict[str, Any],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Pure parse of the credential form -> (errors, resolved).

    ``resolved`` always carries ``auth_token`` (possibly ``""``), ``region``,
    ``email`` and ``password``. A pasted ``login.json`` wins over a typed
    token; both win over email+password login.
    """
    errors: dict[str, str] = {}
    login_json = (user_input.get("login_json") or "").strip()
    auth_token = (user_input.get("auth_token") or "").strip()
    email = (user_input.get("email") or "").strip()
    # Passwords are used verbatim: leading/trailing spaces may be real.
    password = user_input.get("password") or ""
    region = str(user_input.get("region") or "eu")
    resolved: dict[str, Any] = {
        "auth_token": auth_token,
        "region": region,
        "email": email,
        "password": password,
    }

    if login_json:
        auth_token = ""
        try:
            cache = logincache.load(login_json)
            if isinstance(cache, dict) and isinstance(cache.get("data"), dict):
                cache = cache["data"]
            auth_token = str(cache.get("auth_token") or "").strip()
            region = _region_from_ab_code(cache.get("ab_code"), region)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        if not auth_token:
            errors["base"] = "invalid_login_json"
        resolved["auth_token"] = auth_token
        resolved["region"] = region
    elif not auth_token and not (email and password):
        errors["base"] = "no_credentials"

    if region not in REGIONS:
        region = "eu"
    resolved["region"] = region
    return errors, resolved


def _build_entry_data(
    resolved: dict[str, Any], printer: dict[str, Any]
) -> dict[str, Any]:
    """Map the API results onto the config entry data keys (const.py).

    Mirrors ``cli/config.py:load_config_from_api``: the MQTT key is the
    printer's ``secret_key`` (stored hex-encoded), the MQTT username is
    ``eufy_<user_id>`` and the MQTT password is the account email.
    """
    profile = resolved["profile"]
    user_id = profile.get("user_id")
    email = str(profile.get("email") or "")
    sn = str(printer.get("station_sn") or "")
    name = str(printer.get("station_name") or "") or FALLBACK_TITLE
    return {
        CONF_AUTH_TOKEN: resolved["auth_token"],
        CONF_REGION: resolved["region"],
        CONF_USER_ID: user_id,
        CONF_EMAIL: email,
        CONF_PASSWORD: str(resolved.get("password") or ""),
        CONF_PRINTER_SN: sn,
        CONF_PRINTER_NAME: name,
        CONF_PRINTER_MODEL: str(printer.get("station_model") or "") or FALLBACK_TITLE,
        CONF_MQTT_KEY: str(printer.get("secret_key") or ""),
        CONF_MQTT_USERNAME: f"eufy_{user_id}",
        CONF_MQTT_PASSWORD: email,
        CONF_PRINTER_IP: printer.get("ip_addr"),
        CONF_P2P_DUID: printer.get("p2p_did"),
        CONF_P2P_KEY: printer.get(DSK_KEY_FIELD),
    }


class _AnkerMakeFlowBase:
    """Shared credential/printer handling for the config and options flows.

    Mixed into ``AnkerMakeConfigFlow`` (entry step ``user``) and
    ``AnkerMakeOptionsFlow`` (entry step ``init``). Subclasses implement
    ``_async_create_for_printer`` to finish the flow.
    """

    # Entry step id of the concrete flow ("user" / "init").
    _entry_step = "user"

    # Stashed between steps (always re-assigned, never mutated in place).
    _printers: list[dict[str, Any]] = []
    _resolved: dict[str, Any] = {}
    _captcha: _CaptchaNeeded | None = None
    _pending: dict[str, Any] = {}

    # ------------------------------------------------------------ form schema

    def _form_schema(
        self, default_region: str = "eu", default_email: str = ""
    ) -> vol.Schema:
        """Return the credential form schema (json / token / email+password)."""
        return vol.Schema(
            {
                vol.Optional("login_json"): selector.TextSelector(
                    selector.TextSelectorConfig(multiline=True)
                ),
                vol.Optional("auth_token"): selector.TextSelector(),
                vol.Optional("email", default=default_email): selector.TextSelector(),
                vol.Optional("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional("region", default=default_region): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=REGION_OPTIONS)
                ),
            }
        )

    def _entry_defaults(self) -> tuple[str, str]:
        """Return (region, email) defaults for re-auth scenarios."""
        entry = getattr(self, "config_entry", None)
        region = str(entry.data.get(CONF_REGION) or "eu") if entry is not None else "eu"
        email = str(entry.data.get(CONF_EMAIL) or "") if entry is not None else ""
        if region not in REGIONS:
            region = "eu"
        return region, email

    @staticmethod
    def _stored_credentials(entry: ConfigEntry | None) -> dict[str, str] | None:
        """Email+password stored on an entry (for silent re-login), or None."""
        if entry is None:
            return None
        email = str(entry.data.get(CONF_EMAIL) or "")
        password = str(entry.data.get(CONF_PASSWORD) or "")
        return {"email": email, "password": password} if email and password else None

    # ------------------------------------------------------------- entry steps

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        """Config flow entry step."""
        return await self._async_step_form(user_input, "user")

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        """Options flow entry step."""
        return await self._async_step_form(user_input, "init")

    async def _async_step_form(
        self, user_input: dict[str, Any] | None, step_id: str
    ):
        """Validate credentials, then create/update or ask which printer."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors, resolved = _parse_credential_form(user_input)

            # Options flow submitted without new credentials: silently re-login
            # with the email+password stored on the entry (token refresh).
            # The email field is prefilled with the stored email, so "empty"
            # means: no token/login.json, no password, email blank or unchanged.
            if step_id == "init" and errors.get("base") == "no_credentials":
                stored = self._stored_credentials(getattr(self, "config_entry", None))
                if stored and resolved["email"] in ("", stored["email"]):
                    resolved.update(stored)
                    errors.pop("base", None)

            if not errors and not resolved["auth_token"]:
                # Direct email+password login (v2/passport, ECDH password).
                try:
                    token, region = await self._async_login(
                        resolved["email"], resolved["password"], resolved["region"]
                    )
                except _CaptchaNeeded as captcha:
                    self._captcha = captcha
                    self._pending = resolved
                    return await self.async_step_captcha()
                except (APIError, OSError, ValueError) as err:
                    _LOGGER.warning("AnkerMake login failed: %s", err)
                    errors["base"] = "invalid_auth"
                    token = ""
                else:
                    resolved["auth_token"] = token
                    resolved["region"] = region

            if not errors and resolved["auth_token"]:
                result = await self._async_continue(resolved, errors)
                if result is not None:
                    return result

        return self._show_credential_form(errors, step_id)

    def _show_credential_form(
        self, errors: dict[str, str], step_id: str | None = None
    ) -> ConfigFlowResult:
        """Show the credential form (entry step of this flow)."""
        default_region, default_email = self._entry_defaults()
        return self.async_show_form(
            step_id=step_id or self._entry_step,
            data_schema=self._form_schema(default_region, default_email),
            errors=errors,
        )

    async def async_step_captcha(self, user_input: dict[str, Any] | None = None):
        """Solve the captcha the login API demanded."""
        errors: dict[str, str] = {}
        captcha = self._captcha
        resolved = self._pending
        if user_input is not None and captcha is not None:
            answer = (user_input.get("captcha_answer") or "").strip()
            try:
                token, region = await self._async_login(
                    resolved["email"],
                    resolved["password"],
                    resolved["region"],
                    captcha_id=captcha.captcha_id,
                    captcha_answer=answer,
                )
            except _CaptchaNeeded as retry:
                self._captcha = retry
                captcha = retry
                errors["captcha_answer"] = "invalid_captcha"
            except (APIError, OSError, ValueError) as err:
                # Wrong password etc.: the captcha form cannot fix that, and
                # the captcha is consumed — back to the credential form.
                _LOGGER.warning("AnkerMake login failed: %s", err)
                errors["base"] = "invalid_auth"
                return self._show_credential_form(errors)
            else:
                resolved["auth_token"] = token
                resolved["region"] = region
                result = await self._async_continue(resolved, errors)
                if result is not None:
                    return result
                # Login worked but the account/printer lookup failed; the
                # captcha is spent, so show the error on the credential form.
                return self._show_credential_form(errors)

        img = _captcha_image_url(
            captcha.img if captcha is not None else "",
            str(resolved.get("region") or "eu"),
        )
        return self.async_show_form(
            step_id="captcha",
            description_placeholders={"captcha_url": img},
            data_schema=vol.Schema(
                {
                    vol.Required("captcha_answer"): selector.TextSelector()
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------ API helpers

    async def _async_login(
        self,
        email: str,
        password: str,
        region: str,
        captcha_id: str | None = None,
        captcha_answer: str | None = None,
    ) -> tuple[str, str]:
        """Direct login; returns (auth_token, region). Raises _CaptchaNeeded."""

        def _do() -> tuple[str, str]:
            api = AnkerHTTPPassportApiV2(region=region)
            try:
                data = api.login(
                    email, password, captcha_id=captcha_id, captcha_answer=captcha_answer
                )
            except APIError as err:
                captcha = _captcha_from_api_error(err)
                if captcha is not None:
                    raise _CaptchaNeeded(captcha["id"], captcha["img"]) from err
                raise
            data = data if isinstance(data, dict) else {}
            return (
                str(data.get("auth_token") or ""),
                _region_from_ab_code(data.get("ab_code"), region),
            )

        return await self.hass.async_add_executor_job(_do)

    async def _async_fetch_printers(
        self, auth_token: str, region: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Fetch profile + printer list (blocking requests calls, in executor).

        Mirrors ``cli/config.py:load_config_from_api``: ``query_fdm_list``
        carries each printer's ``secret_key`` (the MQTT key); the PPPP device
        keys from ``equipment_get_dsk_keys`` (the camera's live-view key) are
        merged into each printer dict as ``DSK_KEY_FIELD``. A failing dsk-key
        request does not fail the flow: the camera fetches the key later.
        """

        def _fetch() -> tuple[dict[str, Any], list[dict[str, Any]]]:
            appapi = AnkerHTTPAppApiV1(auth_token=auth_token, region=region)
            passport = AnkerHTTPPassportApiV1(auth_token=auth_token, region=region)
            profile = passport.profile()
            if not isinstance(profile, dict):
                raise APIError("API returned no profile data")
            printers = appapi.query_fdm_list() or []
            printers = sorted(printers, key=lambda p: p.get("station_id") or 0)
            sns = [p.get("station_sn") for p in printers if p.get("station_sn")]
            if sns:
                try:
                    dsk = appapi.equipment_get_dsk_keys(station_sns=sns)
                except (APIError, OSError, ValueError) as err:
                    _LOGGER.warning("AnkerMake camera key request failed: %s", err)
                    dsk = None
                printers = [
                    {**p, DSK_KEY_FIELD: extract_dsk_key(dsk, str(p.get("station_sn") or ""))}
                    for p in printers
                ]
            return profile, printers

        return await self.hass.async_add_executor_job(_fetch)

    async def _async_continue(
        self, resolved: dict[str, Any], errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Fetch printers and finish; returns a form result on error paths."""
        try:
            profile, printers = await self._async_fetch_printers(
                resolved["auth_token"], resolved["region"]
            )
        except (APIError, OSError, ValueError) as err:
            _LOGGER.warning("AnkerMake API error: %s", err)
            errors["base"] = "invalid_auth"
        else:
            printers = self._filter_printers(printers)
            if not printers:
                errors["base"] = self._no_printer_error
            else:
                self._resolved = {**resolved, "profile": profile}
                if len(printers) == 1:
                    return await self._async_create_for_printer(printers[0])
                self._printers = printers
                return await self.async_step_select_printer()
        return None

    # ------------------------------------------------------------ printer pick

    async def async_step_select_printer(
        self, user_input: dict[str, Any] | None = None
    ):
        """Pick one of several printers found on the account."""
        if user_input is not None:
            sn = user_input.get("printer_sn")
            printer = next(
                (p for p in self._printers if str(p.get("station_sn")) == sn),
                None,
            )
            if printer is not None:
                return await self._async_create_for_printer(printer)

        options = [
            selector.SelectOptionDict(
                value=str(p.get("station_sn") or ""),
                label=str(p.get("station_name") or p.get("station_sn") or "Printer"),
            )
            for p in self._printers
        ]
        return self.async_show_form(
            step_id="select_printer",
            data_schema=vol.Schema(
                {
                    vol.Required("printer_sn"): selector.SelectSelector(
                        selector.SelectSelectorConfig(options=options)
                    )
                }
            ),
        )

    # Error shown when ``_filter_printers`` leaves nothing to pick.
    _no_printer_error = "no_printers"

    def _filter_printers(
        self, printers: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Restrict the selectable printers (subclass hook)."""
        return printers

    async def _async_create_for_printer(self, printer: dict[str, Any]):
        """Finish the flow for the chosen printer (subclass hook)."""
        raise NotImplementedError


class AnkerMakeConfigFlow(_AnkerMakeFlowBase, ConfigFlow, domain=DOMAIN):
    """Handle the config flow for an AnkerMake M5 printer.

    NOTE: the mixin must come FIRST — ``ConfigFlow`` defines a base
    ``async_step_user`` that aborts with ``not_implemented``, and would
    otherwise shadow the mixin's entry step (MRO order matters).
    """

    VERSION = ENTRY_VERSION

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return AnkerMakeOptionsFlow()

    async def _async_create_for_printer(
        self, printer: dict[str, Any]
    ) -> ConfigFlowResult:
        """Create the config entry for the chosen printer."""
        data = _build_entry_data(self._resolved, printer)
        await self.async_set_unique_id(data[CONF_PRINTER_SN])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=data[CONF_PRINTER_NAME], data=data)


class AnkerMakeOptionsFlow(_AnkerMakeFlowBase, OptionsFlow):
    """Re-run credentials/printer selection for an existing entry.

    (Mixin first, same MRO reason as ``AnkerMakeConfigFlow``.)

    Used e.g. when the auth token expired: submit the form empty to silently
    re-login with the stored email+password, or paste fresh credentials. The
    flow re-fetches the profile and printer list, writes the fresh data onto
    the entry and reloads it so the coordinator reconnects.
    """

    _entry_step = "init"
    _no_printer_error = "printer_not_found"

    def _filter_printers(
        self, printers: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Only the entry's own printer: the serial is the entry unique id.

        Switching printers here would silently re-key every entity and the
        device while the entry's unique_id still names the old serial.
        """
        sn = str(self.config_entry.data.get(CONF_PRINTER_SN) or "")
        return [p for p in printers if str(p.get("station_sn") or "") == sn]

    async def _async_create_for_printer(
        self, printer: dict[str, Any]
    ) -> ConfigFlowResult:
        """Update the entry data and reload the entry when it changed."""
        entry = self.config_entry
        data = _build_entry_data(self._resolved, printer)
        # Keep a previously stored password when the form did not provide one.
        if not data[CONF_PASSWORD]:
            data[CONF_PASSWORD] = str(entry.data.get(CONF_PASSWORD) or "")
        # Same for the camera key (and a LAN-discovered printer IP is kept
        # when the cloud no longer reports one).
        for key in (CONF_P2P_KEY, CONF_PRINTER_IP):
            if not data.get(key) and entry.data.get(key):
                data[key] = entry.data[key]
        title = data[CONF_PRINTER_NAME]
        if data != dict(entry.data) or title != entry.title:
            self.hass.config_entries.async_update_entry(
                entry, data=data, title=title
            )
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(title="", data={})