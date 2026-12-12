"""Tests for reading the heating-controller policy.

The policy drives ``hvac_mode``; ``policies/current`` can carry a full week of
schedule, so the client caches it and keeps the last known value on failure.
"""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from aioresponses import aioresponses
from enki.api.client import EnkiAPI
from enki.api.gateway_registry import WIRED_PATH_PREFIXES
from enki.exceptions import EnkiConnectionError

ENKI_BASE = "https://enki.api.devportal.adeo.cloud"


def _api(
    policy: dict | None = None, *, error: Exception | None = None
) -> tuple[EnkiAPI, MagicMock]:
    api = EnkiAPI("user@example.com", "secret")
    http = MagicMock()
    http.get_current_policy = (
        AsyncMock(side_effect=error) if error is not None else AsyncMock(return_value=policy)
    )
    api._get_http = AsyncMock(return_value=http)  # type: ignore[method-assign]
    return api, http


@pytest.mark.asyncio
async def test_policy_is_read_once_then_cached() -> None:
    api, http = _api({"type": "MANUAL", "state": {"value": 19.5}})

    first = await api.async_get_heating_policy("home-1", "node-1")
    second = await api.async_get_heating_policy("home-1", "node-1")

    assert first == second == {"type": "MANUAL", "state": {"value": 19.5}}
    http.get_current_policy.assert_awaited_once_with("home-1", "node-1")


@pytest.mark.asyncio
async def test_force_refreshes_the_cached_policy() -> None:
    api, http = _api({"type": "FROST_PROTECTION"})

    await api.async_get_heating_policy("home-1", "node-1")
    await api.async_get_heating_policy("home-1", "node-1", force=True)

    assert http.get_current_policy.await_count == 2


@pytest.mark.asyncio
async def test_last_known_policy_survives_a_read_failure() -> None:
    api, _ = _api(error=EnkiConnectionError("down"))
    api._heating_policy_cache["node-1"] = (-1e9, {"type": "MANUAL"})

    policy = await api.async_get_heating_policy("home-1", "node-1", force=True)

    assert policy == {"type": "MANUAL"}


@pytest.mark.asyncio
async def test_last_known_policy_survives_an_empty_read() -> None:
    api, _ = _api({})
    api._heating_policy_cache["node-1"] = (-1e9, {"type": "MANUAL"})

    policy = await api.async_get_heating_policy("home-1", "node-1", force=True)

    assert policy == {"type": "MANUAL"}


@pytest.mark.asyncio
async def test_empty_read_without_cache_stays_empty() -> None:
    api, _ = _api({})

    assert await api.async_get_heating_policy("home-1", "node-1", force=True) == {}


@pytest.mark.asyncio
async def test_transport_reads_policies_current() -> None:
    api = EnkiAPI("user@example.com", "secret")
    api._auth.connect = AsyncMock()
    api._auth.ensure_valid = AsyncMock()
    api._auth.auth_headers = MagicMock(side_effect=lambda extra: extra)

    prefix = WIRED_PATH_PREFIXES["heating_controller"]
    url = f"{ENKI_BASE}{prefix}/nodes/node-1/policies/current"

    with aioresponses() as mocked:
        mocked.get(
            re.compile(re.escape(url) + r"(\?.*)?$"),
            status=200,
            payload={"type": "MANUAL", "state": {"value": 19.5}},
        )
        http = await api._get_http()
        policy = await http.get_current_policy("home-1", "node-1")

    assert policy["type"] == "MANUAL"
    assert any(str(req[1]).startswith(url) for req in mocked.requests)
    await api.async_close()
