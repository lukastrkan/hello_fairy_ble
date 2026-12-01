"""Select entity for recalling saved 20x20 custom designs directly from a device page."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import HelloFairyCoordinator
from .library import get_studio_library
from .pixel_protocol import MATRIX_WIDTH

LIBRARY_SIGNAL = f"{DOMAIN}_library_changed"
_LOGGER = logging.getLogger(__name__)


def build_device_design_map(data: Any, address: str) -> dict[str, tuple[str, list[str]]]:
    """Build ordered option_label -> (design_id, target_addresses) for one curtain."""
    if not isinstance(data, dict) or not isinstance(data.get("designs"), list):
        return {}
    normalized = address.strip().upper()
    favorites_by_id: dict[str, list[str]] = {}
    favorites = data.get("favorites", [])
    if isinstance(favorites, list):
        for fav in favorites:
            if (
                isinstance(fav, dict)
                and isinstance(fav.get("design_id"), str)
                and isinstance(fav.get("addresses"), list)
                and fav["addresses"]
                and all(isinstance(a, str) for a in fav["addresses"])
            ):
                favorites_by_id[fav["design_id"]] = [a.strip().upper() for a in fav["addresses"]]

    entries: list[tuple[str, str, list[str]]] = []
    for record in data["designs"]:
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("id"), str)
            or not isinstance(record.get("name"), str)
            or not isinstance(record.get("design"), dict)
        ):
            continue
        design_id = record["id"]
        name = record["name"].strip()
        if not name:
            continue
        width = record["design"].get("width")
        fav_addresses = favorites_by_id.get(design_id)
        if fav_addresses and fav_addresses[0] == normalized:
            entries.append((name, design_id, fav_addresses))
        elif width == MATRIX_WIDTH:
            entries.append((name, design_id, [normalized]))

    result: dict[str, tuple[str, list[str]]] = {}
    counts: dict[str, int] = {}
    for name, design_id, targets in entries:
        counts[name] = counts.get(name, 0) + 1
        label = name if counts[name] == 1 else f"{name} ({counts[name]})"
        while label in result:
            counts[name] += 1
            label = f"{name} ({counts[name]})"
        result[label] = (design_id, targets)
    return result


class HelloFairyDesignSelect(CoordinatorEntity[HelloFairyCoordinator], SelectEntity):
    """Select entity listing saved 20x20 custom image/GIF designs on the device page."""

    _attr_has_entity_name = True
    _attr_translation_key = "custom_design"
    _attr_icon = "mdi:image-multiple"

    def __init__(self, coordinator: HelloFairyCoordinator) -> None:
        super().__init__(coordinator)
        self._address = coordinator.device_address.strip().upper()
        self._attr_unique_id = f"{coordinator.device_address}_custom_design"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.device_address)})
        self._design_map: dict[str, tuple[str, list[str]]] = {}
        self._attr_options: list[str] = []
        self._attr_current_option: str | None = None

    @property
    def available(self) -> bool:
        """Return True when the BLE device has been discovered."""
        return super().available and self.coordinator.device_discovered

    @callback
    def apply_library_data(self, data: Any) -> None:
        """Synchronize selectable custom designs from Studio library state."""
        mapping = build_device_design_map(data, self._address)
        self._design_map = mapping
        self._attr_options = list(mapping.keys())
        if self._attr_current_option not in mapping:
            self._attr_current_option = None
        if self.hass is not None:
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Clear selected custom design when device turns off or leaves DIY mode."""
        data = self.coordinator.data
        if data is not None:
            is_builtin_preset = (
                data.mode == 2
                and data.current_preset is not None
                and 1 <= data.current_preset <= 58
            )
            if data.state is False or data.mode in (1, 3) or is_builtin_preset:
                self._attr_current_option = None
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        """Recall the selected saved image/GIF design on this curtain."""
        target = self._design_map.get(option)
        if target is None:
            raise ServiceValidationError(f"Custom design {option!r} is not available")
        design_id, addresses = target
        await self.hass.services.async_call(
            DOMAIN,
            "show_design",
            {"design_id": design_id, "addresses": addresses},
            blocking=True,
        )
        self._attr_current_option = option
        self.async_write_ha_state()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Custom design select entity synced with Curtain Studio's library."""
    runtime = getattr(entry, "runtime_data", None)
    coordinator = getattr(runtime, "coordinator", None)
    if coordinator is None:
        return

    entity = HelloFairyDesignSelect(coordinator)
    updated_from_signal = False

    @callback
    def on_library_changed(data: dict) -> None:
        nonlocal updated_from_signal
        updated_from_signal = True
        entity.apply_library_data(data)

    entry.async_on_unload(async_dispatcher_connect(hass, LIBRARY_SIGNAL, on_library_changed))

    library = get_studio_library(hass)
    if library is not None:
        entity.apply_library_data(library.data)
    else:
        try:
            stored = await Store(hass, 1, f"{DOMAIN}.studio_library").async_load()
        except (OSError, HomeAssistantError) as err:
            _LOGGER.warning("Custom design select could not load saved designs: %s", err)
        else:
            if not updated_from_signal and isinstance(stored, dict):
                entity.apply_library_data(stored)

    async_add_entities([entity])
