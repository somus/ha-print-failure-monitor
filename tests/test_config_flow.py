"""UI setup and options."""

from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.print_failure_monitor.api import AuthError
from custom_components.print_failure_monitor.config_flow import suggest_printer
from custom_components.print_failure_monitor.const import (
    CONF_AUTO_PAUSE,
    CONF_MODEL,
    CONF_QUESTIONS,
    CONF_REQUIRED,
    CONF_WINDOW,
    DEFAULT_OPTIONS,
    DOMAIN,
)

SETUP = "custom_components.print_failure_monitor.async_setup_entry"
STATUS = "sensor.p1s_print_status"


@pytest.fixture(autouse=True)
def ask():
    """The one question setup asks the provider to try the key and model."""
    with patch("custom_components.print_failure_monitor.config_flow.ask", new_callable=AsyncMock) as mock:
        mock.return_value = ({"plate_visible": 0.5}, {})
        yield mock


async def _to_printer_step(hass, **user):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "P1S", "provider": "openrouter", "api_key": "k", **user}
    )
    assert result["step_id"] == "status"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"print_status": STATUS})
    assert result["step_id"] == "printer"
    return result


async def test_setup_flow(hass: HomeAssistant):
    result = await _to_printer_step(hass, provider="google", model=" ")
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {"camera": "camera.p1s_camera", "active_states": ["running"], "pause_button": "button.p1s_pause"},
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "P1S"
    assert result["data"]["provider"] == "google" and result["data"]["print_status"] == STATUS
    assert result["data"]["pause_button"] == "button.p1s_pause"
    assert result["options"] == {**DEFAULT_OPTIONS, CONF_MODEL: ""}


async def test_same_camera_twice_aborts(hass: HomeAssistant, make_entry):
    make_entry().add_to_hass(hass)
    result = await _to_printer_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"camera": "camera.p1s_camera", "active_states": ["running"]}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("raised", "errors"),
    [
        (AuthError("HTTP 401: no"), {"api_key": "invalid_auth"}),
        (aiohttp.ClientConnectionError(), {"base": "cannot_connect"}),
        (RuntimeError("HTTP 404: no such model"), {"base": "provider_error"}),
    ],
)
async def test_setup_tries_the_key_and_model(hass: HomeAssistant, ask, raised, errors):
    """A key or model the provider rejects is caught on the form it was entered on, not during a print."""
    ask.side_effect = raised
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    user = {"name": "P1S", "provider": "openrouter", "api_key": "k", "model": "some/model"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user)
    assert result["step_id"] == "user" and result["errors"] == errors
    assert ask.call_args.kwargs["model"] == "some/model" and list(ask.call_args.kwargs["questions"]) == [
        "plate_visible"
    ]

    ask.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user)
    assert result["step_id"] == "status"


def _printer_device(hass, platform, entities):
    source = MockConfigEntry(domain=platform)
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=source.entry_id, identifiers={(platform, "x")})
    registry = er.async_get(hass)
    for entity_id in entities:
        domain, object_id = entity_id.split(".")
        registry.async_get_or_create(
            domain, platform, object_id, suggested_object_id=object_id, device_id=device.id, config_entry=source
        )


async def test_printer_step_is_filled_in_from_the_status_entitys_device(hass: HomeAssistant):
    _printer_device(
        hass,
        "bambu_lab",
        [
            STATUS,
            "camera.p1s_camera",
            "button.p1s_pause",
            "button.p1s_resume",
            "button.p1s_stop",
            "button.p1s_refresh",
            "sensor.p1s_current_stage",
            "sensor.p1s_current_layer",
            "sensor.p1s_nozzle_temperature",
        ],
    )
    hass.states.async_set(STATUS, "idle", {"options": ["idle", "running", "pause", "finish", "failed"]})
    assert suggest_printer(hass, STATUS) == {
        "active_states": ["running"],
        "paused_states": ["pause"],  # of the defaults, the only one this sensor reports
        "camera": "camera.p1s_camera",
        "pause_button": "button.p1s_pause",
        "resume_button": "button.p1s_resume",
        "stop_button": "button.p1s_stop",
        "stage": "sensor.p1s_current_stage",
        "layer": "sensor.p1s_current_layer",
    }
    result = await _to_printer_step(hass)
    states = result["data_schema"].schema["active_states"]
    assert states.config["options"] == ["idle", "running", "pause", "finish", "failed"]  # picked, not typed


async def test_suggestions_for_other_printers(hass: HomeAssistant):
    _printer_device(
        hass,
        "moonraker",
        [
            "sensor.voron_current_print_state",
            "camera.voron_thumbnail",
            "camera.voron_webcam",
            "button.voron_pause_print",
            "button.voron_cancel_print",
        ],
    )
    suggested = suggest_printer(hass, "sensor.voron_current_print_state")
    assert suggested["active_states"] == ["printing"]
    assert suggested["camera"] == "camera.voron_webcam"  # not the sliced model's thumbnail
    assert suggested["pause_button"] == "button.voron_pause_print"
    assert suggested["stop_button"] == "button.voron_cancel_print"
    assert "resume_button" not in suggested and "stage" not in suggested

    # An entity with no device still gets states, and a binary sensor is on while printing.
    assert suggest_printer(hass, "binary_sensor.printing")["active_states"] == ["on"]
    assert "camera" not in suggest_printer(hass, "sensor.unknown_status")


def _options(**changes):
    o = {**DEFAULT_OPTIONS, **changes}
    return {
        "alerts": {k: o[k] for k in ("auto_pause", "notify_services", "snooze_minutes", "print_report")},
        "detection": {
            k: o[k]
            for k in (
                "interval",
                "early_minutes",
                "later_interval",
                "confirm_interval",
                "window",
                "required",
                "yes_threshold",
                "no_threshold",
                "compare_layers",
                "daily_limit",
            )
        },
        "history": {k: o[k] for k in ("save_frames", "retention_days", "max_storage_mb")},
        "advanced": {
            k: o[k] for k in ("model", "base_url", "camera_description", "max_image_size", "timeout", "questions")
        },
    }


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({CONF_REQUIRED: 5, CONF_WINDOW: 4}, "required_gt_window"),
        ({"no_threshold": 0.8, "yes_threshold": 0.7}, "thresholds"),
        ({CONF_QUESTIONS: {"plate_visible": False}}, "questions"),
        ({CONF_QUESTIONS: {"Layer Shift": {"instructions": "x", "yes_means": "y", "no_means": "z"}}}, "questions"),
        ({CONF_QUESTIONS: {"layer_shift": {"instructions": "x", True: "y", False: "z"}}}, "questions"),
        ({CONF_QUESTIONS: {"not_growing": {"instructions": "x", "yes_means": "y", "no_means": "z"}}}, "questions"),
    ],
)
async def test_options_rejected(hass: HomeAssistant, make_entry, changes, error):
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _options(**changes))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_options_saved(hass: HomeAssistant, make_entry):
    entry = make_entry({"crop": [0.1, 0.3, 0.9, 1.0]})
    entry.add_to_hass(hass)
    questions = {"nozzle_blob": False, "layer_shift": {"instructions": "x?", "yes_means": "y", "no_means": "z"}}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            _options(
                auto_pause=True,
                window=5.0,
                questions=questions,
                save_frames="not_clean",
                retention_days=30.0,
                later_interval=90.0,
                daily_limit=500.0,
                confirm_interval=10.0,
                print_report=False,
            ),
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_AUTO_PAUSE] is True
    assert entry.options[CONF_WINDOW] == 5 and isinstance(entry.options[CONF_WINDOW], int)
    assert entry.options[CONF_QUESTIONS] == questions
    assert entry.options["save_frames"] == "not_clean"
    assert entry.options["retention_days"] == 30 and isinstance(entry.options["retention_days"], int)
    assert entry.options["later_interval"] == 90 and isinstance(entry.options["later_interval"], int)
    assert entry.options["daily_limit"] == 500 and entry.options["print_report"] is False
    assert entry.options["confirm_interval"] == 10 and isinstance(entry.options["confirm_interval"], int)
    assert entry.options["enabled"] is True  # untouched options survive
    assert entry.options["crop"] == [0.1, 0.3, 0.9, 1.0]  # set in the panel, not on this form


async def test_optional_options_can_be_cleared(hass: HomeAssistant, make_entry):
    """The frontend leaves emptied optional fields out; that has to clear them, not keep the old value."""
    entry = make_entry(
        {
            "model": "custom/model",
            "base_url": "https://gateway.example/v1",
            "questions": {"nozzle_blob": False},
            "notify_services": ["notify.mobile_app_phone"],
        }
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    payload = _options()
    for key in ("model", "base_url", "questions"):
        del payload["advanced"][key]
    del payload["alerts"]["notify_services"]
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], payload)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {k: entry.options[k] for k in ("model", "base_url", "questions", "notify_services")} == {
        "model": "",
        "base_url": "",
        "questions": {},
        "notify_services": [],
    }


async def test_reconfigure_keeps_history_and_key(hass: HomeAssistant, make_entry):
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "provider": "google",
                "camera": "camera.p1s_chamber",
                "print_status": "sensor.p1s_print_status",
                "active_states": ["running"],
                "paused_states": ["pause"],
                "stage": "sensor.p1s_current_stage",
                "stage_states": ["printing"],
                "pause_button": "button.p1s_pause",
            },
        )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.unique_id == "camera.p1s_chamber"
    assert entry.data["api_key"] == "test-key"  # left empty: kept
    assert entry.data["provider"] == "google" and entry.data["stage"] == "sensor.p1s_current_stage"
    assert "stop_button" not in entry.data and "resume_button" not in entry.data  # cleared


async def test_reconfigure_rejects_another_printers_camera(hass: HomeAssistant, make_entry):
    entry = make_entry()
    entry.add_to_hass(hass)
    other = make_entry(data={"camera": "camera.voron"})
    other.add_to_hass(hass)
    hass.config_entries.async_update_entry(other, unique_id="camera.voron")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "provider": "openrouter",
            "camera": "camera.voron",
            "print_status": "sensor.p1s_print_status",
            "active_states": ["running"],
        },
    )
    assert result["errors"] == {"camera": "camera_taken"}


async def test_reconfigure_tries_a_changed_key(hass: HomeAssistant, make_entry, ask):
    entry = make_entry({"model": "custom/model"})
    entry.add_to_hass(hass)
    form = {"provider": "openrouter", "camera": "camera.p1s_camera", "print_status": STATUS, "active_states": ["on"]}
    ask.side_effect = AuthError("HTTP 401: no")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {**form, "api_key": "wrong"})
    assert result["errors"] == {"api_key": "invalid_auth"}
    assert ask.call_args.kwargs["model"] == "custom/model"  # the model this printer actually uses
    assert entry.data["api_key"] == "test-key"

    ask.reset_mock()  # an unchanged key isn't tried again, so the entities can change while offline
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["reason"] == "reconfigure_successful"
    ask.assert_not_called()


async def test_notify_choices_leave_out_services_that_cant_alert(hass: HomeAssistant, make_entry):
    for name in ("mobile_app_phone", "send_message", "persistent_notification"):
        async_mock_service(hass, "notify", name)
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    notify = result["data_schema"].schema["alerts"].schema.schema["notify_services"]
    assert notify.config["options"] == ["notify.mobile_app_phone"]


async def test_reauth_rejects_a_bad_key(hass: HomeAssistant, make_entry, ask):
    entry = make_entry()
    entry.add_to_hass(hass)
    ask.side_effect = AuthError("HTTP 401: no")
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "still-wrong"})
    assert result["step_id"] == "reauth_confirm" and result["errors"] == {"api_key": "invalid_auth"}
    assert entry.data["api_key"] == "test-key"


async def test_reauth_sets_new_key(hass: HomeAssistant, make_entry):
    entry = make_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    with patch(SETUP, return_value=True):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "new-key"})
    assert result["reason"] == "reauth_successful"
    assert entry.data["api_key"] == "new-key"
