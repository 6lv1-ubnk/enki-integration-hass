"""Tests for reading, editing and cancelling the thermostat override."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from aioresponses import aioresponses
from enki.api.client import EnkiAPI
from enki.api.gateway_registry import WIRED_PATH_PREFIXES
from enki.exceptions import EnkiConnectionError

ENKI_BASE = "https://enki.api.devportal.adeo.cloud"


def _override_payload(current: dict) -> dict:
    return {"additionalFeatures": {"commandOverride": {"current": current}}}


def _api(override: dict | None = None) -> tuple[EnkiAPI, MagicMock]:
    api = EnkiAPI("user@example.com", "secret")
    http = MagicMock()
    http.get_override_info = AsyncMock(
        return_value=_override_payload(override) if override is not None else {}
    )
    http.create_thermostat_setpoint_override = AsyncMock()
    http.delete_thermostat_setpoint_override = AsyncMock()
    api._get_http = AsyncMock(return_value=http)  # type: ignore[method-assign]
    return api, http


@pytest.mark.asyncio
async def test_override_is_read_once_then_cached() -> None:
    api, http = _api({"id": "o-1", "value": 16.5, "endTime": "2099-01-01T00:00:00Z"})

    first = await api.async_get_thermostat_override("home-1", "node-1")
    second = await api.async_get_thermostat_override("home-1", "node-1")

    assert (
        first
        == second
        == {
            "id": "o-1",
            "value": 16.5,
            "endTime": "2099-01-01T00:00:00Z",
        }
    )
    http.get_override_info.assert_awaited_once_with("home-1", "node-1")


@pytest.mark.asyncio
async def test_override_force_refreshes() -> None:
    api, http = _api({"id": "o-1", "value": 16.5, "endTime": "2099-01-01T00:00:00Z"})

    await api.async_get_thermostat_override("home-1", "node-1")
    await api.async_get_thermostat_override("home-1", "node-1", force=True)

    assert http.get_override_info.await_count == 2


@pytest.mark.asyncio
async def test_override_keeps_last_known_on_error() -> None:
    api, http = _api()
    http.get_override_info.side_effect = EnkiConnectionError("down")
    api._thermostat_override_cache["node-1"] = (
        -1e9,
        {"id": "o-1", "value": 16.5, "endTime": "2099-01-01T00:00:00Z"},
    )

    assert await api.async_get_thermostat_override("home-1", "node-1", force=True) == {
        "id": "o-1",
        "value": 16.5,
        "endTime": "2099-01-01T00:00:00Z",
    }


@pytest.mark.asyncio
async def test_no_override_is_cached_as_empty() -> None:
    api, http = _api()

    assert await api.async_get_thermostat_override("home-1", "node-1") == {}
    assert await api.async_get_thermostat_override("home-1", "node-1") == {}
    http.get_override_info.assert_awaited_once_with("home-1", "node-1")


@pytest.mark.asyncio
async def test_set_end_time_keeps_the_override_value() -> None:
    api, http = _api({"id": "o-1", "value": 16.5, "endTime": "2099-01-01T00:00:00Z"})

    result = await api.async_set_thermostat_override_end_time(
        "home-1", "node-1", datetime(2099, 2, 1, 12, 0, tzinfo=UTC)
    )

    assert result == "2099-02-01T12:00:00Z"
    http.create_thermostat_setpoint_override.assert_awaited_once_with(
        "home-1", "node-1", 16.5, end_time="2099-02-01T12:00:00Z"
    )
    assert api._thermostat_override_cache["node-1"][1]["endTime"] == result


@pytest.mark.asyncio
async def test_set_end_time_without_override_returns_none() -> None:
    api, http = _api()

    result = await api.async_set_thermostat_override_end_time(
        "home-1", "node-1", datetime(2099, 2, 1, 12, 0, tzinfo=UTC)
    )

    assert result is None
    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_override_deletes_by_id() -> None:
    api, http = _api({"id": "o-1", "value": 16.5, "endTime": "2099-01-01T00:00:00Z"})

    assert await api.async_cancel_thermostat_override("home-1", "node-1") is True
    http.delete_thermostat_setpoint_override.assert_awaited_once_with("home-1", "o-1")
    assert api._thermostat_override_cache["node-1"][1] == {}


@pytest.mark.asyncio
async def test_cancel_without_override_returns_false() -> None:
    api, http = _api()

    assert await api.async_cancel_thermostat_override("home-1", "node-1") is False
    http.delete_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_transport_reads_override_info() -> None:
    api = EnkiAPI("user@example.com", "secret")
    api._auth.connect = AsyncMock()
    api._auth.ensure_valid = AsyncMock()
    api._auth.auth_headers = MagicMock(side_effect=lambda extra: extra)

    prefix = WIRED_PATH_PREFIXES["heating_controller"]
    url = f"{ENKI_BASE}{prefix}/override-commands/infos"

    with aioresponses() as mocked:
        mocked.get(
            re.compile(re.escape(url) + r"(\?.*)?$"),
            status=200,
            payload=_override_payload({"id": "o-1"}),
        )
        http = await api._get_http()
        data = await http.get_override_info("home-1", "node-1")

    assert data["additionalFeatures"]["commandOverride"]["current"]["id"] == "o-1"
    assert any(str(req[1]).startswith(url) for req in mocked.requests)
    await api.async_close()


@pytest.mark.asyncio
async def test_transport_deletes_override_by_id() -> None:
    api = EnkiAPI("user@example.com", "secret")
    api._auth.connect = AsyncMock()
    api._auth.ensure_valid = AsyncMock()
    api._auth.auth_headers = MagicMock(side_effect=lambda extra: extra)

    prefix = WIRED_PATH_PREFIXES["command_override"]
    url = f"{ENKI_BASE}{prefix}/override-commands/o-1"

    with aioresponses() as mocked:
        mocked.delete(re.compile(re.escape(url) + r"(\?.*)?$"), status=204)
        http = await api._get_http()
        await http.delete_thermostat_setpoint_override("home-1", "o-1")

    assert any(str(req[1]).startswith(url) for req in mocked.requests)
    await api.async_close()
