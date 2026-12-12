"""Camera showing the display of the SolvisControl SC-2."""

from __future__ import annotations

import logging

from homeassistant.components.camera import Camera
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SolvisConfigEntry, SolvisCoordinator
from .entity import SolvisEntity
from .exceptions import SolvisError

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

DISPLAY = EntityDescription(key="display", translation_key="display")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SolvisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the display camera."""
    async_add_entities([SolvisDisplayCamera(entry.runtime_data)])


class SolvisDisplayCamera(SolvisEntity, Camera):
    """The display of the SolvisRemote, read only when Home Assistant asks for it."""

    def __init__(self, coordinator: SolvisCoordinator) -> None:
        """Initialize the camera."""
        SolvisEntity.__init__(self, coordinator, DISPLAY)
        Camera.__init__(self)
        self.content_type = "image/png"

    async def async_added_to_hass(self) -> None:
        """Let logbook entries of touch actions point to this camera."""
        await super().async_added_to_hass()
        self.coordinator.display.entity_id = self.entity_id

    async def async_will_remove_from_hass(self) -> None:
        """Forget the entity ID."""
        self.coordinator.display.entity_id = None
        await super().async_will_remove_from_hass()

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return the current display as PNG."""
        try:
            return await self.coordinator.display.async_get_png()
        except SolvisError as err:
            _LOGGER.debug("Reading the display failed: %s", err)
            return None
