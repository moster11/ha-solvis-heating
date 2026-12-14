"""Touch emulation of the SolvisRemote display."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import time
from typing import Any, Final

from homeassistant.core import HomeAssistant
from PIL.Image import Image

from . import display
from .api import DEFAULT_HOLD, Button, SolvisRemoteClient
from .const import DOMAIN
from .exceptions import SolvisError, SolvisImageError

_LOGGER = logging.getLogger(__name__)

# Folder below /config that holds the reference images.
REFERENCE_FOLDER: Final = "solvis_heating"
LAST_ERROR_FILE: Final = "last_error.png"
_REFERENCE_NAME = re.compile(r"^[A-Za-z0-9_-]+(\.png)?$")

# SolvisSmartHomeServer waits 3.5 s after a window change; 2 s suffice for most screens.
DEFAULT_DELAY: Final = 2.0
# Rendered images younger than this are reused (dashboard and service calls).
CACHE_SECONDS: Final = 2.0
# Way back to the start screen after an aborted sequence.
HOME_PRESSES: Final = 5
HOME_PRESSES_WITH_REFERENCE: Final = 8

EVENT_LOGBOOK_ENTRY: Final = "logbook_entry"


def reference_name(value: str) -> str:
    """Return the file name of a reference image; only plain names are allowed."""
    if not _REFERENCE_NAME.match(value):
        raise ValueError("use letters, digits, '-' and '_' only, optionally ending in .png")
    return value if value.endswith(".png") else f"{value}.png"


@dataclass(frozen=True, kw_only=True)
class Reference:
    """A reference image expected at a position of the display."""

    name: str
    x: int
    y: int
    tolerance: float = display.DEFAULT_TOLERANCE


@dataclass(frozen=True, kw_only=True)
class Step:
    """One step of a sequence: optionally check the display, then act.

    ``reference`` must match or the sequence aborts; ``only_if`` decides
    whether the action runs (e.g. switch off only what is on).
    """

    reference: Reference | None = None
    only_if: Reference | None = None
    touch: tuple[int, int] | None = None
    button: Button | None = None
    hold: float = DEFAULT_HOLD
    delay: float = DEFAULT_DELAY


class SolvisDisplayController:
    """Read the display and emulate touches, serialized with the polling."""

    def __init__(self, hass: HomeAssistant, client: SolvisRemoteClient, name: str) -> None:
        """Initialize the controller."""
        self._hass = hass
        self._client = client
        self._name = name
        self.reference_dir = Path(hass.config.path(REFERENCE_FOLDER))
        # Set by the camera, so logbook entries belong to it.
        self.entity_id: str | None = None
        self._last_image: Image | None = None
        # PNG cache; touches bump the generation so a stale render is not stored.
        self._png: bytes | None = None
        self._png_time = 0.0
        self._generation = 0

    # Display

    async def async_get_png(self) -> bytes:
        """Return the current display as PNG; reuses a very recent image."""
        if self._png is not None and time.monotonic() - self._png_time < CACHE_SECONDS:
            return self._png
        async with self._client.lock:
            generation = self._generation
            image = await self._async_read_display()
        png = await self._hass.async_add_executor_job(display.to_png, image)
        if generation == self._generation:
            self._png, self._png_time = png, time.monotonic()
        return png

    async def _async_read_display(self) -> Image:
        """Read and decode the display; the caller holds the lock."""
        bmp = await self._client.async_get_display_unlocked()
        self._last_image = await self._hass.async_add_executor_job(display.decode, bmp)
        return self._last_image

    def _invalidate(self) -> None:
        self._generation += 1
        self._png = None

    # Single actions

    async def async_touch(
        self, x: int, y: int, delay: float = DEFAULT_DELAY, hold: float = DEFAULT_HOLD
    ) -> None:
        """Tap the display and wait for it to redraw."""
        async with self._client.lock:
            await self._async_touch(x, y, delay, hold)

    async def async_button(self, button: Button, delay: float = DEFAULT_DELAY) -> None:
        """Press a hardware key and wait for the display to redraw."""
        async with self._client.lock:
            await self._async_button(button, delay)

    async def _async_touch(self, x: int, y: int, delay: float, hold: float = DEFAULT_HOLD) -> None:
        self._invalidate()
        await self._client.async_touch_unlocked(x, y, hold)
        self._log(f"tapped at ({x}, {y})")
        await asyncio.sleep(delay)

    async def _async_button(self, button: Button, delay: float) -> None:
        self._invalidate()
        await self._client.async_button_unlocked(button)
        self._log(f"pressed {button}")
        await asyncio.sleep(delay)

    # References

    def reference_path(self, name: str) -> Path:
        """Return the path of a reference image."""
        return self.reference_dir / reference_name(name)

    async def async_capture_reference(
        self, x: int, y: int, width: int, height: int, name: str
    ) -> Path:
        """Save a region of the current display as reference image."""
        path = self.reference_path(name)
        async with self._client.lock:
            image = await self._async_read_display()
        region = await self._hass.async_add_executor_job(display.crop, image, x, y, width, height)
        await self._hass.async_add_executor_job(display.save_png, region, path)
        _LOGGER.info("Saved reference %s (%sx%s at %s, %s)", path.name, width, height, x, y)
        return path

    async def _async_load_references(self, references: Sequence[Reference]) -> dict[str, Image]:
        """Load all reference images up front, so a missing file aborts before any touch."""
        images: dict[str, Image] = {}
        for reference in references:
            if reference.name not in images:
                images[reference.name] = await self._hass.async_add_executor_job(
                    display.load, self.reference_path(reference.name)
                )
        return images

    async def _async_compare(self, reference: Reference, images: dict[str, Image]) -> float:
        """Return how far the display deviates from a reference; the caller holds the lock."""
        image = await self._async_read_display()
        return await self._hass.async_add_executor_job(
            display.difference, image, images[reference.name], reference.x, reference.y
        )

    # Sequences

    async def async_run_sequence(
        self, steps: Sequence[Step], home: Reference | None = None
    ) -> dict[str, Any]:
        """Run a sequence of steps; abort on the first unexpected display.

        After an abort the controller presses back until the start screen is
        shown (``home`` matches) or a fixed number of times without ``home``.
        """
        references = [ref for step in steps for ref in (step.reference, step.only_if) if ref]
        if home:
            references.append(home)
        images = await self._async_load_references(references)

        result: dict[str, Any] = {"success": True, "steps": len(steps)}
        number = 0
        async with self._client.lock:
            self._log(f"sequence started ({len(steps)} steps)")
            try:
                for number, step in enumerate(steps, start=1):
                    if step.reference:
                        deviation = await self._async_compare(step.reference, images)
                        if deviation > step.reference.tolerance:
                            await self._async_save_last_error()
                            result = {
                                "success": False,
                                "failed_step": number,
                                "reason": "display_mismatch",
                                "reference": step.reference.name,
                                "difference": round(deviation, 4),
                            }
                            break
                    if step.only_if:
                        deviation = await self._async_compare(step.only_if, images)
                        if deviation > step.only_if.tolerance:
                            self._log(f"step {number} skipped ({step.only_if.name} not shown)")
                            continue
                    if step.touch:
                        await self._async_touch(*step.touch, step.delay, step.hold)
                    elif step.button:
                        await self._async_button(step.button, step.delay)
            except SolvisImageError as err:
                result = {
                    "success": False,
                    "failed_step": number,
                    "reason": "image_error",
                    "error": str(err),
                }
            except SolvisError as err:
                result = {
                    "success": False,
                    "failed_step": number,
                    "reason": "connection_error",
                    "error": str(err),
                }

            if result["success"]:
                self._log("sequence finished")
            else:
                self._log(f"sequence aborted at step {result['failed_step']}: {result['reason']}")
                result["returned_home"] = await self._async_return_home(home, images)
        return result

    async def _async_save_last_error(self) -> None:
        """Keep the unexpected display for later inspection."""
        if self._last_image is None:
            return
        try:
            await self._hass.async_add_executor_job(
                display.save_png, self._last_image, self.reference_dir / LAST_ERROR_FILE
            )
        except OSError as err:
            _LOGGER.warning("Could not save %s: %s", LAST_ERROR_FILE, err)

    async def _async_return_home(self, home: Reference | None, images: dict[str, Image]) -> bool:
        """Press back until the start screen is shown; the caller holds the lock.

        Returns whether the start screen was confirmed (always False without
        a home reference, since it cannot be checked).
        """
        try:
            if home is None:
                for _ in range(HOME_PRESSES):
                    await self._async_button("back", DEFAULT_DELAY)
                return False
            for _ in range(HOME_PRESSES_WITH_REFERENCE):
                if await self._async_compare(home, images) <= home.tolerance:
                    return True
                await self._async_button("back", DEFAULT_DELAY)
            return await self._async_compare(home, images) <= home.tolerance
        except SolvisError as err:
            _LOGGER.warning("Returning to the start screen failed: %s", err)
            return False

    # Logbook

    def _log(self, message: str) -> None:
        _LOGGER.debug("%s: %s", self._name, message)
        data = {"name": self._name, "message": message, "domain": DOMAIN}
        if self.entity_id:
            data["entity_id"] = self.entity_id
        self._hass.bus.async_fire(EVENT_LOGBOOK_ENTRY, data)
