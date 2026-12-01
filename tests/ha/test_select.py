"""Tests for the per-device Custom design SelectEntity."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hello_fairy_ble import RuntimeData
from custom_components.hello_fairy_ble.const import DOMAIN
from custom_components.hello_fairy_ble.coordinator import HelloFairyApiData
from custom_components.hello_fairy_ble.select import (
    LIBRARY_SIGNAL,
    HelloFairyDesignSelect,
    async_setup_entry,
    build_device_design_map,
)

from .conftest import ADDRESS

SECOND = "AA:BB:CC:DD:EE:02"


def _fake_coordinator(address: str = ADDRESS, discovered: bool = True, data=None):
    return SimpleNamespace(
        device_address=address,
        device_name="Test curtain",
        device_discovered=discovered,
        last_update_success=True,
        data=data or HelloFairyApiData(),
        async_add_listener=Mock(return_value=Mock()),
    )


def test_build_device_design_map_filters_and_deduplicates():
    library_data = {
        "designs": [
            {"id": "d1", "name": "KEKW", "design": {"width": 20}},
            {"id": "d2", "name": "KEKW", "design": {"width": 20}},
            {"id": "d3", "name": "Wide Banner", "design": {"width": 40}},
            {"id": "d4", "name": "Owned Wide", "design": {"width": 40}},
            {"id": "d5", "name": "Other Wide", "design": {"width": 40}},
        ],
        "favorites": [
            {"design_id": "d4", "addresses": [ADDRESS, SECOND]},
            {"design_id": "d5", "addresses": [SECOND, ADDRESS]},
        ],
    }
    mapping = build_device_design_map(library_data, ADDRESS)
    assert mapping == {
        "KEKW": ("d1", [ADDRESS]),
        "KEKW (2)": ("d2", [ADDRESS]),
        "Owned Wide": ("d4", [ADDRESS, SECOND]),
    }


async def test_select_entity_recalls_design_and_tracks_state(hass):
    calls = []

    async def show_design(call):
        calls.append(dict(call.data))

    hass.services.async_register(DOMAIN, "show_design", show_design)
    coordinator = _fake_coordinator()
    entity = HelloFairyDesignSelect(coordinator)
    entity.hass = hass
    entity.async_write_ha_state = Mock()

    entity.apply_library_data(
        {
            "designs": [
                {"id": "kekw-id", "name": "KEKW", "design": {"width": 20}},
                {"id": "wide-id", "name": "Wide", "design": {"width": 40}},
            ],
            "favorites": [{"design_id": "wide-id", "addresses": [ADDRESS, SECOND]}],
        }
    )
    assert entity.options == ["KEKW", "Wide"]
    assert entity.current_option is None

    await entity.async_select_option("KEKW")
    assert calls[-1] == {"design_id": "kekw-id", "addresses": [ADDRESS]}
    assert entity.current_option == "KEKW"

    # DIY mode notification (mode=2, scene=201) keeps selected custom design
    coordinator.data = HelloFairyApiData(state=True, mode=2, current_preset=201)
    entity._handle_coordinator_update()
    assert entity.current_option == "KEKW"

    # Built-in preset (1..58) clears selected custom design
    coordinator.data = HelloFairyApiData(state=True, mode=2, current_preset=17)
    entity._handle_coordinator_update()
    assert entity.current_option is None

    # Multi-curtain favorite recalls on saved ordered targets
    await entity.async_select_option("Wide")
    assert calls[-1] == {"design_id": "wide-id", "addresses": [ADDRESS, SECOND]}
    assert entity.current_option == "Wide"

    # Turning off clears selected custom design
    coordinator.data = HelloFairyApiData(state=False)
    entity._handle_coordinator_update()
    assert entity.current_option is None

    with pytest.raises(ServiceValidationError, match="not available"):
        await entity.async_select_option("Missing")


async def test_select_setup_live_updates_from_library_signal(hass, hass_storage):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": ADDRESS, "name": "Test curtain"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    coordinator = _fake_coordinator()
    entry.runtime_data = RuntimeData(coordinator, Mock())
    added = []
    with patch(
        "custom_components.hello_fairy_ble.select.Store.async_load",
        AsyncMock(return_value=None),
    ):
        await async_setup_entry(hass, entry, added.extend)

    assert len(added) == 1
    entity = added[0]
    entity.hass = hass
    entity.async_write_ha_state = Mock()
    assert entity.options == []

    async_dispatcher_send(
        hass,
        LIBRARY_SIGNAL,
        {"designs": [{"id": "k1", "name": "KEKW", "design": {"width": 20}}], "favorites": []},
    )
    assert entity.options == ["KEKW"]
