"""The heating overview replaces the per-capability reads (APK 2.29.2).

`GET heating/homes/{homeId}/overview` answers every radiator's policy and four
capability values in one call. Measured on a BE_ELHE_1 installation: 6 nodes,
3 KB, with `check_thermostat_target_temperature`, `check_current_temperature`,
`check_window_open_detection` and `check_window_open_detection_mode`, plus
`policy`. Running state, offset and child lock stay on the thermostat service.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from enki.api.client import EnkiAPI
from enki.domain.models import EnkiDevice
from enki.exceptions import EnkiConnectionError

NODE = "node-1"
HOME = "home-1"

ITEM = {
    "metadata": {"nodeId": NODE, "deviceId": "dev-1", "deviceType": "heaters_and_pilot_wires"},
    "title": {"label": "Radiateur chambre"},
    "isEnabled": True,
}

NODE_INFO = {"manufacturerId": "Bestherm", "modelNumber": "BE_ELHE_1", "version": "1.0.0"}

REFERENTIEL = {"type": "heaters_and_pilot_wires", "capabilities": [], "possibleValues": {}}

OVERVIEW = {
    "state": "INDIVIDUAL",
    "nodes": [
        {
            "id": NODE,
            "label": "Radiateur chambre",
            "deviceId": "dev-1",
            "policy": "FROST_PROTECTION",
            "states": [
                {"capabilityId": "check_thermostat_target_temperature", "value": 16.5},
                {"capabilityId": "check_current_temperature", "value": 19.0},
                {"capabilityId": "check_window_open_detection", "value": "NO_WINDOW_OPEN"},
                {"capabilityId": "check_window_open_detection_mode", "value": "ENABLED"},
            ],
        }
    ],
}

COVERED = {
    "check_thermostat_target_temperature",
    "check_current_temperature",
    "check_window_open_detection",
    "check_window_open_detection_mode",
}


def _http(*, overview: Any = OVERVIEW) -> AsyncMock:
    # AsyncMock so any transport method the discovery path reaches is awaitable.
    http = AsyncMock()
    http.get_dashboard.return_value = {"sections": [{"items": [ITEM]}]}
    http.get_node.return_value = NODE_INFO
    http.get_referentiel_device.return_value = REFERENTIEL
    http.get_ota_version.return_value = {"version": "1.0.0"}
    http.get_energy_history.return_value = {}
    http.get_instant_consumption.return_value = {}
    http.get_current_policy.return_value = {"type": "MANUAL"}
    http.capability_get.side_effect = (
        lambda service, home, node, capability: {"lastReportedValue": 21.0}
    )

    async def get_json(service: str, path: str, **kwargs: Any) -> Any:
        if "overview" in path:
            if isinstance(overview, Exception):
                raise overview
            return overview
        if "override-commands" in path:
            return {}
        if "policies/current" in path:
            return {"type": "MANUAL"}
        return {}

    http.get_json.side_effect = get_json
    return http


def _api(http: MagicMock) -> EnkiAPI:
    api = EnkiAPI("user@example.com", "secret")
    api._get_http = AsyncMock(return_value=http)  # type: ignore[method-assign]
    return api


async def _discover(api: EnkiAPI, http: MagicMock) -> EnkiDevice:
    devices, _ = await api._discover_home(http, HOME)
    assert len(devices) == 1
    return devices[0]


def _capabilities_read(http: MagicMock) -> set[str]:
    return {call.args[3] for call in http.capability_get.call_args_list}


@pytest.mark.asyncio
async def test_overview_covers_the_four_capabilities_and_the_policy() -> None:
    http = _http()
    api = _api(http)

    device = await _discover(api, http)

    assert _capabilities_read(http).isdisjoint(COVERED)
    assert device.last_reported_value["thermostat_target_temperature"] == 16.5
    assert device.last_reported_value["current_temperature"] == 19.0
    assert device.last_reported_value["window_open_detection"] == "NO_WINDOW_OPEN"
    assert device.last_reported_value["window_open_detection_mode"] == "ENABLED"
    # The policy comes from the same payload: no policies/current read.
    assert device.last_reported_value["heating_policy"] == "FROST_PROTECTION"
    http.get_current_policy.assert_not_awaited()


@pytest.mark.asyncio
async def test_overview_failure_falls_back_to_the_per_capability_reads() -> None:
    http = _http(overview=EnkiConnectionError("boom"))
    api = _api(http)

    device = await _discover(api, http)

    assert _capabilities_read(http) >= COVERED
    assert device.last_reported_value["heating_policy"] == "MANUAL"
    http.get_current_policy.assert_awaited_once()


@pytest.mark.asyncio
async def test_offset_and_child_lock_are_cached_between_polls() -> None:
    http = _http()
    api = _api(http)
    device = await _discover(api, http)
    first = _capabilities_read(http)

    await api._refresh_device_state(http, device, NODE_INFO)

    second = _capabilities_read(http) - first
    assert "check_offset_temperature" not in second
    assert "check_child_lock" not in second


@pytest.mark.asyncio
async def test_node_info_is_read_once_per_hour() -> None:
    http = _http()
    api = _api(http)

    await _discover(api, http)
    await _discover(api, http)

    assert http.get_node.await_count == 1
