"""Actions for the display of the SolvisRemote (touch emulation)."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import homeassistant.helpers.config_validation as cv
import voluptuous as vol

from .api import BUTTON_KEYS, DEFAULT_HOLD
from .const import DOMAIN
from .controller import DEFAULT_DELAY, Reference, SolvisDisplayController, Step, reference_name
from .coordinator import SolvisConfigEntry
from .display import DEFAULT_TOLERANCE
from .exceptions import SolvisError

SERVICE_TOUCH: Final = "touch"
SERVICE_BUTTON: Final = "button"
SERVICE_CAPTURE_REFERENCE: Final = "capture_reference"
SERVICE_RUN_SEQUENCE: Final = "run_sequence"

ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"
ATTR_X: Final = "x"
ATTR_Y: Final = "y"
ATTR_WIDTH: Final = "width"
ATTR_HEIGHT: Final = "height"
ATTR_DELAY: Final = "delay"
ATTR_HOLD: Final = "hold"
ATTR_BUTTON: Final = "button"
ATTR_FILENAME: Final = "filename"
ATTR_STEPS: Final = "steps"
ATTR_TOUCH: Final = "touch"
ATTR_REFERENCE: Final = "reference"
ATTR_AT: Final = "at"
ATTR_ONLY_IF: Final = "only_if"
ATTR_ONLY_IF_AT: Final = "only_if_at"
ATTR_TOLERANCE: Final = "tolerance"
ATTR_HOME_REFERENCE: Final = "home_reference"
ATTR_HOME_AT: Final = "home_at"

# Coordinates are pixels of display.bmp.
_COORDINATE = vol.All(vol.Coerce(int), vol.Range(min=0, max=1000))
_POSITION = vol.All(vol.ExactSequence([_COORDINATE, _COORDINATE]), vol.Coerce(tuple))
_DELAY = vol.All(vol.Coerce(float), vol.Range(min=0, max=10))
_HOLD = vol.All(vol.Coerce(float), vol.Range(min=0.1, max=10))
_TOLERANCE = vol.All(vol.Coerce(float), vol.Range(min=0, max=1))
_BUTTON = vol.In(list(BUTTON_KEYS))


def _reference_name(value: Any) -> str:
    try:
        return reference_name(cv.string(value))
    except ValueError as err:
        raise vol.Invalid(f"invalid reference name: {err}") from err


def _check_step(step: dict[str, Any]) -> dict[str, Any]:
    if ATTR_TOUCH in step and ATTR_BUTTON in step:
        raise vol.Invalid("a step either touches or presses a button, not both")
    if not step.keys() & {ATTR_TOUCH, ATTR_BUTTON, ATTR_REFERENCE}:
        raise vol.Invalid("a step needs touch, button or reference")
    if ATTR_REFERENCE in step and ATTR_AT not in step:
        raise vol.Invalid("a reference needs its position 'at: [x, y]'")
    if ATTR_ONLY_IF in step and ATTR_ONLY_IF_AT not in step:
        raise vol.Invalid("only_if needs its position 'only_if_at: [x, y]'")
    if ATTR_ONLY_IF in step and not step.keys() & {ATTR_TOUCH, ATTR_BUTTON}:
        raise vol.Invalid("only_if needs a touch or button to make conditional")
    return step


_ENTRY = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}

TOUCH_SCHEMA = vol.Schema(
    {
        **_ENTRY,
        vol.Required(ATTR_X): _COORDINATE,
        vol.Required(ATTR_Y): _COORDINATE,
        vol.Optional(ATTR_HOLD, default=DEFAULT_HOLD): _HOLD,
        vol.Optional(ATTR_DELAY, default=DEFAULT_DELAY): _DELAY,
    }
)
BUTTON_SCHEMA = vol.Schema(
    {
        **_ENTRY,
        vol.Required(ATTR_BUTTON): _BUTTON,
        vol.Optional(ATTR_DELAY, default=DEFAULT_DELAY): _DELAY,
    }
)
CAPTURE_REFERENCE_SCHEMA = vol.Schema(
    {
        **_ENTRY,
        vol.Required(ATTR_X): _COORDINATE,
        vol.Required(ATTR_Y): _COORDINATE,
        vol.Required(ATTR_WIDTH): vol.All(vol.Coerce(int), vol.Range(min=1, max=1000)),
        vol.Required(ATTR_HEIGHT): vol.All(vol.Coerce(int), vol.Range(min=1, max=1000)),
        vol.Required(ATTR_FILENAME): _reference_name,
    }
)
STEP_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional(ATTR_REFERENCE): _reference_name,
            vol.Optional(ATTR_AT): _POSITION,
            vol.Optional(ATTR_ONLY_IF): _reference_name,
            vol.Optional(ATTR_ONLY_IF_AT): _POSITION,
            vol.Optional(ATTR_TOLERANCE, default=DEFAULT_TOLERANCE): _TOLERANCE,
            vol.Optional(ATTR_TOUCH): _POSITION,
            vol.Optional(ATTR_BUTTON): _BUTTON,
            vol.Optional(ATTR_HOLD, default=DEFAULT_HOLD): _HOLD,
            vol.Optional(ATTR_DELAY, default=DEFAULT_DELAY): _DELAY,
        }
    ),
    _check_step,
)
RUN_SEQUENCE_SCHEMA = vol.Schema(
    {
        **_ENTRY,
        vol.Required(ATTR_STEPS): vol.All(cv.ensure_list, vol.Length(min=1), [STEP_SCHEMA]),
        vol.Inclusive(ATTR_HOME_REFERENCE, "home"): _reference_name,
        vol.Inclusive(ATTR_HOME_AT, "home"): _POSITION,
        vol.Optional(ATTR_TOLERANCE, default=DEFAULT_TOLERANCE): _TOLERANCE,
    }
)


def _controller(hass: HomeAssistant, call: ServiceCall) -> SolvisDisplayController:
    """Return the display controller of the addressed (or the only) SolvisRemote."""
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    entries: list[SolvisConfigEntry] = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and (entry_id is None or entry.entry_id == entry_id)
    ]
    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="entry_not_loaded")
    if len(entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="entry_ambiguous")
    return entries[0].runtime_data.display


def _action_failed(err: SolvisError) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="action_failed",
        translation_placeholders={"error": str(err)},
    )


def _step(data: dict[str, Any]) -> Step:
    reference = None
    if ATTR_REFERENCE in data:
        x, y = data[ATTR_AT]
        reference = Reference(name=data[ATTR_REFERENCE], x=x, y=y, tolerance=data[ATTR_TOLERANCE])
    only_if = None
    if ATTR_ONLY_IF in data:
        x, y = data[ATTR_ONLY_IF_AT]
        only_if = Reference(name=data[ATTR_ONLY_IF], x=x, y=y, tolerance=data[ATTR_TOLERANCE])
    return Step(
        reference=reference,
        only_if=only_if,
        touch=data.get(ATTR_TOUCH),
        button=data.get(ATTR_BUTTON),
        hold=data[ATTR_HOLD],
        delay=data[ATTR_DELAY],
    )


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the display actions."""

    async def touch(call: ServiceCall) -> None:
        try:
            await _controller(hass, call).async_touch(
                call.data[ATTR_X], call.data[ATTR_Y], call.data[ATTR_DELAY], call.data[ATTR_HOLD]
            )
        except SolvisError as err:
            raise _action_failed(err) from err

    async def button(call: ServiceCall) -> None:
        try:
            await _controller(hass, call).async_button(
                call.data[ATTR_BUTTON], call.data[ATTR_DELAY]
            )
        except SolvisError as err:
            raise _action_failed(err) from err

    async def capture_reference(call: ServiceCall) -> ServiceResponse:
        try:
            path = await _controller(hass, call).async_capture_reference(
                call.data[ATTR_X],
                call.data[ATTR_Y],
                call.data[ATTR_WIDTH],
                call.data[ATTR_HEIGHT],
                call.data[ATTR_FILENAME],
            )
        except (SolvisError, OSError) as err:
            raise _action_failed(err) from err
        if not call.return_response:
            return None
        return {"reference": path.name, "path": str(path)}

    async def run_sequence(call: ServiceCall) -> ServiceResponse:
        home = None
        if ATTR_HOME_REFERENCE in call.data:
            x, y = call.data[ATTR_HOME_AT]
            home = Reference(
                name=call.data[ATTR_HOME_REFERENCE], x=x, y=y, tolerance=call.data[ATTR_TOLERANCE]
            )
        steps = [_step(step) for step in call.data[ATTR_STEPS]]
        controller = _controller(hass, call)
        try:
            result = await controller.async_run_sequence(steps, home)
        except SolvisError as err:
            # A reference could not be loaded; nothing was touched.
            raise _action_failed(err) from err
        if not result["success"] and not call.return_response:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sequence_failed",
                translation_placeholders={
                    "step": str(result["failed_step"]),
                    "reason": result["reason"],
                },
            )
        return result if call.return_response else None

    hass.services.async_register(DOMAIN, SERVICE_TOUCH, touch, schema=TOUCH_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_BUTTON, button, schema=BUTTON_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_CAPTURE_REFERENCE,
        capture_reference,
        schema=CAPTURE_REFERENCE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_RUN_SEQUENCE,
        run_sequence,
        schema=RUN_SEQUENCE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
