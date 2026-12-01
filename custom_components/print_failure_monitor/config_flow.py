"""UI setup: provider and key, then the printer's entities. Everything else lives in the options."""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from typing import Any

import aiohttp
import probatio as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlowWithReload
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from PIL import Image

from .api import MIN_SHORT_SIDE, PROVIDERS, AuthError, ask
from .const import (
    CONF_ACTIVE_STATES,
    CONF_API_KEY,
    CONF_AUTO_PAUSE,
    CONF_BASE_URL,
    CONF_CAMERA,
    CONF_CAMERA_DESCRIPTION,
    CONF_COMPARE_LAYERS,
    CONF_CONFIRM_INTERVAL,
    CONF_DAILY_LIMIT,
    CONF_EARLY_MINUTES,
    CONF_INTERVAL,
    CONF_LATER_INTERVAL,
    CONF_LAYER,
    CONF_LOCAL_TRIGGER,
    CONF_MAX_IMAGE_SIZE,
    CONF_MAX_STORAGE_MB,
    CONF_MODEL,
    CONF_NO,
    CONF_NOTIFY,
    CONF_PAUSE_BUTTON,
    CONF_PAUSED_STATES,
    CONF_PRINT_REPORT,
    CONF_PRINT_STATUS,
    CONF_PROVIDER,
    CONF_QUESTIONS,
    CONF_REQUIRED,
    CONF_RESUME_BUTTON,
    CONF_RETENTION_DAYS,
    CONF_SAVE_FRAMES,
    CONF_SNOOZE,
    CONF_STAGE,
    CONF_STAGE_STATES,
    CONF_STOP_BUTTON,
    CONF_TIMEOUT,
    CONF_WINDOW,
    CONF_YES,
    DEFAULT_OPTIONS,
    DEFAULT_PAUSED_STATES,
    DEFAULT_STAGE_STATES,
    DOMAIN,
)
from .history import SAVE_MODES
from .questions import BUILTIN, COMPARE, DEFAULT_CAMERA_DESCRIPTION, VISIBLE, build_questions

CONF_NAME = "name"
QUESTION_FIELDS = {"instructions", "yes_means", "no_means"}
QUESTION_ID = re.compile(r"^[a-z0-9_]{1,64}$")


def _number(minimum: float, maximum: float, step: float = 1, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _entity(domain: str | list[str]) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain))


def _suggested(values: dict, key: str, fallback: Any = None) -> dict:
    """Prefill without a default, so clearing an optional field really clears it."""
    value = values.get(key, fallback)
    return {"description": {"suggested_value": value}} if value is not None else {}


def _provider_fields(values: dict, key_required: bool) -> dict:
    key = vol.Required(CONF_API_KEY) if key_required else vol.Optional(CONF_API_KEY)
    return {
        vol.Required(CONF_PROVIDER, default=values.get(CONF_PROVIDER, "openrouter")): selector.SelectSelector(
            selector.SelectSelectorConfig(options=list(PROVIDERS), translation_key=CONF_PROVIDER)
        ),
        key: selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
    }


def _printer_fields(values: dict, status_options: list[str], with_status: bool = True) -> dict:
    """The printer's entities. status_options are the states the status sensor says it can have, offered as
    choices; a sensor that doesn't list them gets free text.
    """
    text = selector.TextSelector(selector.TextSelectorConfig(multiple=True))
    states = (
        selector.SelectSelector(selector.SelectSelectorConfig(options=status_options, multiple=True, custom_value=True))
        if status_options
        else text
    )
    status = {
        vol.Required(CONF_PRINT_STATUS, **_suggested(values, CONF_PRINT_STATUS)): _entity(["sensor", "binary_sensor"])
    }
    return {
        vol.Required(CONF_CAMERA, **_suggested(values, CONF_CAMERA)): _entity("camera"),
        **(status if with_status else {}),
        vol.Required(CONF_ACTIVE_STATES, default=values.get(CONF_ACTIVE_STATES, ["printing"])): states,
        vol.Optional(CONF_PAUSED_STATES, default=values.get(CONF_PAUSED_STATES, DEFAULT_PAUSED_STATES)): states,
        vol.Optional(CONF_STAGE, **_suggested(values, CONF_STAGE)): _entity("sensor"),
        vol.Optional(CONF_STAGE_STATES, default=values.get(CONF_STAGE_STATES, DEFAULT_STAGE_STATES)): text,
        vol.Optional(CONF_LAYER, **_suggested(values, CONF_LAYER)): _entity("sensor"),
        vol.Optional(CONF_PAUSE_BUTTON, **_suggested(values, CONF_PAUSE_BUTTON)): _entity("button"),
        vol.Optional(CONF_RESUME_BUTTON, **_suggested(values, CONF_RESUME_BUTTON)): _entity("button"),
        vol.Optional(CONF_STOP_BUTTON, **_suggested(values, CONF_STOP_BUTTON)): _entity("button"),
    }


# What the printer step is prefilled with, worked out from the status entity. docs/printers.md lists the same
# entities and states per integration for anyone filling them in by hand.
RUNNING_STATES = ("running", "printing", "printing_sd", "printing_streaming")
RUNNING_BY_PLATFORM = {"bambu_lab": ["running"], "octoprint": ["printing", "printing_sd", "printing_streaming"]}
# Elegoo reports its start routine and filament loads as these; as paused states they don't end the print.
PAUSED_BY_PLATFORM = {"elegoo_printer": ["preheating", "leveling", "homing", "auto_feeding"]}
# field -> (entity domain, what its object ID ends in), matched among the entities of the status entity's device
SIBLINGS = {
    CONF_PAUSE_BUTTON: ("button", re.compile(r"(^|_)pause(_print|_printing|_job)?$")),
    CONF_RESUME_BUTTON: ("button", re.compile(r"(^|_)resume(_print|_printing|_job)?$")),
    CONF_STOP_BUTTON: ("button", re.compile(r"(^|_)(stop|cancel)(_print|_printing|_job)?$")),
    CONF_STAGE: ("sensor", re.compile(r"_current_stage$")),
    CONF_LAYER: ("sensor", re.compile(r"_(current|working)_layer$")),
}
# Camera entities that show the sliced model's picture, not the printer.
NOT_LIVE = re.compile(r"thumbnail|preview")


def status_options(hass: HomeAssistant, status_entity: str) -> list[str]:
    """The states the status sensor lists for itself, if it does."""
    state = hass.states.get(status_entity)
    return list((state.attributes.get("options") if state else None) or [])


@callback
def suggest_printer(hass: HomeAssistant, status_entity: str) -> dict:
    """Running and paused states for the status entity, and the camera, buttons and sensors on its device."""
    registry = er.async_get(hass)
    entry = registry.async_get(status_entity)
    platform = entry.platform if entry else None
    options = status_options(hass, status_entity)

    if status_entity.startswith("binary_sensor."):
        active = ["on"]
    else:
        active = [s for s in RUNNING_STATES if s in options] or RUNNING_BY_PLATFORM.get(platform, ["printing"])
    paused = [*DEFAULT_PAUSED_STATES, *PAUSED_BY_PLATFORM.get(platform, [])]
    if options:  # leave out states this sensor never reports
        paused = [s for s in paused if s in options] or paused
    suggested: dict[str, Any] = {CONF_ACTIVE_STATES: active, CONF_PAUSED_STATES: paused}

    if entry is None or entry.device_id is None:
        return suggested
    siblings = sorted(e.entity_id for e in er.async_entries_for_device(registry, entry.device_id))
    cameras = [e for e in siblings if e.startswith("camera.") and not NOT_LIVE.search(e)]
    if cameras:
        suggested[CONF_CAMERA] = cameras[0]
    for field, (domain, ending) in SIBLINGS.items():
        matches = [e for e in siblings if e.startswith(f"{domain}.") and ending.search(e)]
        if matches:
            suggested[field] = matches[0]
    return suggested


def _test_image() -> bytes:
    """A blank frame of the smallest size providers accept, for trying the key. Blocking; run in an executor."""
    out = io.BytesIO()
    Image.new("RGB", (MIN_SHORT_SIDE, MIN_SHORT_SIDE), (128, 128, 128)).save(out, "JPEG")
    return out.getvalue()


async def provider_problem(
    hass: HomeAssistant, provider: str, api_key: str, model: str = "", base_url: str = ""
) -> tuple[dict[str, str], dict[str, str]]:
    """Ask the model one question about a blank frame. Returns (errors, placeholders), empty when it answered.

    A wrong key or model ID would otherwise only show up during the first print.
    """
    image = await hass.async_add_executor_job(_test_image)
    try:
        await ask(
            async_get_clientsession(hass),
            provider=provider,
            base_url=base_url or PROVIDERS[provider][0],
            api_key=api_key,
            model=model or PROVIDERS[provider][1],
            questions={VISIBLE: BUILTIN[VISIBLE]},
            camera_description=DEFAULT_CAMERA_DESCRIPTION,
            image=image,
            content_type="image/jpeg",
            timeout=DEFAULT_OPTIONS[CONF_TIMEOUT],
        )
    except AuthError:
        return {CONF_API_KEY: "invalid_auth"}, {}
    except aiohttp.ClientError, TimeoutError:
        return {"base": "cannot_connect"}, {}
    except Exception as err:  # noqa: BLE001  shown on the form: a rejected model ID, an unexpected answer
        return {"base": "provider_error"}, {"error": str(err)[:300]}
    return {}, {}


def validate_questions(value: Any) -> dict:
    """Check the shape of the questions option; build_questions checks the combinations."""
    if not value:
        return {}
    if not isinstance(value, dict):
        raise ValueError("questions must be a mapping of question IDs")
    for qid, override in value.items():
        if not isinstance(qid, str) or not QUESTION_ID.match(qid):
            raise ValueError(f"question ID {qid!r} must use lowercase letters, numbers and underscores")
        if qid in COMPARE:
            raise ValueError(f"{qid} is used by the frame comparison; choose another ID")
        if isinstance(override, bool):
            continue
        if not isinstance(override, dict) or not set(override) <= QUESTION_FIELDS:
            raise ValueError(f"{qid} must be true, false or a mapping of instructions, yes_means and no_means")
        if not all(isinstance(v, str) and v.strip() for v in override.values()):
            raise ValueError(f"{qid}: every field must be non-empty text")
    build_questions(value)
    return value


def validate_options(options: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Return (errors, description placeholders) for an options dict."""
    if options[CONF_REQUIRED] > options[CONF_WINDOW]:
        return {"base": "required_gt_window"}, {}
    if options[CONF_NO] >= options[CONF_YES]:
        return {"base": "thresholds"}, {}
    try:
        validate_questions(options[CONF_QUESTIONS])
    except ValueError as err:
        return {"base": "questions"}, {"error": str(err)}
    return {}, {}


QUESTIONS_DOCS_URL = "https://github.com/somus/ha-print-failure-monitor/blob/main/docs/tuning.md#customizing-questions"


class PrintFailureConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._title = ""
        self._model = ""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        values = user_input or {}
        if user_input is not None:
            self._title = user_input[CONF_NAME]
            self._model = user_input.get(CONF_MODEL, "").strip()
            self._data = {CONF_PROVIDER: user_input[CONF_PROVIDER], CONF_API_KEY: user_input[CONF_API_KEY]}
            errors, found = await provider_problem(
                self.hass, user_input[CONF_PROVIDER], user_input[CONF_API_KEY], self._model
            )
            placeholders.update(found)
            if not errors:
                return await self.async_step_status()

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=values.get(CONF_NAME, "3D printer")): selector.TextSelector(),
                **_provider_fields(values, key_required=True),
                vol.Optional(CONF_MODEL, **_suggested(values, CONF_MODEL)): selector.TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors, description_placeholders=placeholders
        )

    async def async_step_status(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The print status entity first: the next step is filled in from its device."""
        if user_input is not None:
            self._data[CONF_PRINT_STATUS] = user_input[CONF_PRINT_STATUS]
            return await self.async_step_printer()
        schema = vol.Schema({vol.Required(CONF_PRINT_STATUS): _entity(["sensor", "binary_sensor"])})
        return self.async_show_form(step_id="status", data_schema=schema)

    async def async_step_printer(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        status = self._data[CONF_PRINT_STATUS]
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_CAMERA])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=self._title,
                data={**self._data, **user_input},
                options={**DEFAULT_OPTIONS, CONF_MODEL: self._model},
            )

        fields = _printer_fields(suggest_printer(self.hass, status), status_options(self.hass, status), False)
        return self.async_show_form(step_id="printer", data_schema=vol.Schema(fields))

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the provider, key and printer entities without losing the frame history."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            camera = user_input[CONF_CAMERA]
            # Built from the form alone, so emptied optional fields drop out; a blank key keeps the old one.
            data = {**user_input, CONF_API_KEY: user_input.get(CONF_API_KEY) or entry.data[CONF_API_KEY]}
            if any(e.unique_id == camera and e.entry_id != entry.entry_id for e in self._async_current_entries()):
                errors[CONF_CAMERA] = "camera_taken"
            elif (data[CONF_PROVIDER], data[CONF_API_KEY]) != (entry.data[CONF_PROVIDER], entry.data[CONF_API_KEY]):
                # The model and base URL options belong to the old provider, so they only apply to a new key.
                same = data[CONF_PROVIDER] == entry.data[CONF_PROVIDER]
                errors, found = await provider_problem(
                    self.hass,
                    data[CONF_PROVIDER],
                    data[CONF_API_KEY],
                    entry.options.get(CONF_MODEL, "") if same else "",
                    entry.options.get(CONF_BASE_URL, "") if same else "",
                )
                placeholders.update(found)
            if not errors:
                return self.async_update_reload_and_abort(entry, unique_id=camera, data=data)
        values = {**entry.data, **(user_input or {})}
        options = status_options(self.hass, values[CONF_PRINT_STATUS])
        schema = vol.Schema({**_provider_fields(values, key_required=False), **_printer_fields(values, options)})
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors, description_placeholders=placeholders
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        placeholders = {"name": entry.title, "error": ""}
        if user_input is not None:
            errors, found = await provider_problem(
                self.hass,
                entry.data[CONF_PROVIDER],
                user_input[CONF_API_KEY],
                entry.options.get(CONF_MODEL, ""),
                entry.options.get(CONF_BASE_URL, ""),
            )
            placeholders.update(found)
            if not errors:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_API_KEY: user_input[CONF_API_KEY]})
        schema = vol.Schema(
            {
                vol.Required(CONF_API_KEY): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                )
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors, description_placeholders=placeholders
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> PrintFailureOptionsFlow:
        return PrintFailureOptionsFlow()


class PrintFailureOptionsFlow(OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = {**DEFAULT_OPTIONS, **self.config_entry.options}
        errors: dict[str, str] = {}
        placeholders = {"error": "", "questions_docs": QUESTIONS_DOCS_URL}

        if user_input is not None:
            flat = {k: v for group in user_input.values() for k, v in group.items()}
            candidate = {
                **current,
                **flat,
                # Optional fields are left out when emptied, so a missing key means cleared.
                CONF_NOTIFY: flat.get(CONF_NOTIFY) or [],
                CONF_MODEL: flat.get(CONF_MODEL, "").strip(),
                CONF_BASE_URL: flat.get(CONF_BASE_URL, "").strip(),
                CONF_QUESTIONS: flat.get(CONF_QUESTIONS) or {},
            }
            for key in (
                CONF_SNOOZE,
                CONF_INTERVAL,
                CONF_EARLY_MINUTES,
                CONF_LATER_INTERVAL,
                CONF_CONFIRM_INTERVAL,
                CONF_COMPARE_LAYERS,
                CONF_DAILY_LIMIT,
                CONF_WINDOW,
                CONF_REQUIRED,
                CONF_MAX_IMAGE_SIZE,
                CONF_TIMEOUT,
                CONF_RETENTION_DAYS,
                CONF_MAX_STORAGE_MB,
            ):
                candidate[key] = int(candidate[key])
            errors, found = validate_options(candidate)
            placeholders.update(found)
            if not errors:
                return self.async_create_entry(data=candidate)
            current = candidate

        def suggested(key: str) -> dict:
            # A default would put the old value back when the field is emptied; a suggestion doesn't.
            return {"description": {"suggested_value": current[key]}}

        # Without the ones that can't take an alert: send_message needs an entity to send to, and a persistent
        # notification is created anyway.
        notify_services = sorted(
            f"notify.{name}"
            for name in self.hass.services.async_services_for_domain("notify")
            if name not in ("send_message", "persistent_notification")
        )
        schema = vol.Schema(
            {
                vol.Required("alerts"): section(
                    vol.Schema(
                        {
                            vol.Required(CONF_AUTO_PAUSE, default=current[CONF_AUTO_PAUSE]): selector.BooleanSelector(),
                            vol.Optional(CONF_NOTIFY, **suggested(CONF_NOTIFY)): selector.SelectSelector(
                                selector.SelectSelectorConfig(options=notify_services, multiple=True, custom_value=True)
                            ),
                            vol.Required(CONF_SNOOZE, default=current[CONF_SNOOZE]): _number(1, 240, unit="min"),
                            vol.Required(
                                CONF_PRINT_REPORT, default=current[CONF_PRINT_REPORT]
                            ): selector.BooleanSelector(),
                        }
                    )
                ),
                vol.Required("detection"): section(
                    vol.Schema(
                        {
                            vol.Required(CONF_INTERVAL, default=current[CONF_INTERVAL]): _number(10, 600, unit="s"),
                            vol.Required(CONF_EARLY_MINUTES, default=current[CONF_EARLY_MINUTES]): _number(
                                0, 600, unit="min"
                            ),
                            vol.Required(CONF_LATER_INTERVAL, default=current[CONF_LATER_INTERVAL]): _number(
                                10, 600, unit="s"
                            ),
                            vol.Required(CONF_CONFIRM_INTERVAL, default=current[CONF_CONFIRM_INTERVAL]): _number(
                                0, 600, unit="s"
                            ),
                            vol.Required(CONF_WINDOW, default=current[CONF_WINDOW]): _number(1, 20),
                            vol.Required(CONF_REQUIRED, default=current[CONF_REQUIRED]): _number(1, 20),
                            vol.Required(CONF_YES, default=current[CONF_YES]): _number(0.05, 0.98, 0.01),
                            vol.Required(CONF_NO, default=current[CONF_NO]): _number(0.02, 0.95, 0.01),
                            vol.Required(CONF_COMPARE_LAYERS, default=current[CONF_COMPARE_LAYERS]): _number(0, 500),
                            vol.Required(CONF_DAILY_LIMIT, default=current[CONF_DAILY_LIMIT]): _number(0, 100000),
                            vol.Required(
                                CONF_LOCAL_TRIGGER, default=current[CONF_LOCAL_TRIGGER]
                            ): selector.BooleanSelector(),
                        }
                    )
                ),
                vol.Required("history"): section(
                    vol.Schema(
                        {
                            vol.Required(CONF_SAVE_FRAMES, default=current[CONF_SAVE_FRAMES]): selector.SelectSelector(
                                selector.SelectSelectorConfig(options=SAVE_MODES, translation_key=CONF_SAVE_FRAMES)
                            ),
                            vol.Required(CONF_RETENTION_DAYS, default=current[CONF_RETENTION_DAYS]): _number(
                                1, 365, unit="d"
                            ),
                            vol.Required(CONF_MAX_STORAGE_MB, default=current[CONF_MAX_STORAGE_MB]): _number(
                                50, 100000, unit="MB"
                            ),
                        }
                    )
                ),
                vol.Required("advanced"): section(
                    vol.Schema(
                        {
                            vol.Optional(CONF_MODEL, **suggested(CONF_MODEL)): selector.TextSelector(),
                            vol.Optional(CONF_BASE_URL, **suggested(CONF_BASE_URL)): selector.TextSelector(
                                selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                            ),
                            vol.Required(
                                CONF_CAMERA_DESCRIPTION, default=current[CONF_CAMERA_DESCRIPTION]
                            ): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
                            vol.Required(CONF_MAX_IMAGE_SIZE, default=current[CONF_MAX_IMAGE_SIZE]): _number(
                                280, 1568, unit="px"
                            ),
                            vol.Required(CONF_TIMEOUT, default=current[CONF_TIMEOUT]): _number(5, 120, unit="s"),
                            vol.Optional(CONF_QUESTIONS, **suggested(CONF_QUESTIONS)): selector.ObjectSelector(),
                        }
                    ),
                    {"collapsed": True},
                ),
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors, description_placeholders=placeholders
        )
