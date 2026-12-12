"""Verify the precise public payload for Matter Reflex diagnostics."""

import json
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.matter_reflex.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.matter_reflex.runtime import Runtime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transport", "matches", "acl_synced", "expected_sync"),
    [
        ("matter", True, True, True),
        ("esphome", False, True, False),
        ("matter", True, False, False),
    ],
)
async def test_diagnostics_allowlist(transport, matches, acl_synced, expected_sync):
    runtime = Runtime.__new__(Runtime)
    runtime.channel = object() if transport == "esphome" else None
    runtime.status = {
        "hash": "unpublished SHA",
        "active": True,
        "executions": 0,
        "node_id": "private ID",
        "address": "http://private-address",
    }
    runtime.target_hash = runtime.status["hash"] if matches else "another SHA"
    runtime.acl_synced = acl_synced
    runtime.acls = object()
    entry = SimpleNamespace(
        state=ConfigEntryState.LOADED,
        runtime_data=runtime,
        title="private name",
        data={"key": "private key", "dataset": "private dataset"},
    )

    payload = await async_get_config_entry_diagnostics(None, entry)

    assert json.loads(json.dumps(payload)) == {
        "rules_transport": transport,
        "status_available": True,
        "subscribed_peers": None,
        "required_peers": None,
        "reflex_active": True,
        "rules_synchronized": expected_sync,
        "reported_rule_results_since_boot": 0,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("loaded", [True, False])
async def test_diagnostics_when_status_is_unavailable(loaded):
    runtime = Runtime.__new__(Runtime)
    runtime.channel = None
    runtime.status = None if loaded else {"private": "stale status"}
    entry = SimpleNamespace(
        state=ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED,
        runtime_data=runtime,
    )

    assert await async_get_config_entry_diagnostics(None, entry) == {
        "rules_transport": "matter" if loaded else None,
        "status_available": False,
        "subscribed_peers": None,
        "required_peers": None,
        "reflex_active": None,
        "rules_synchronized": None,
        "reported_rule_results_since_boot": None,
    }


@pytest.mark.asyncio
async def test_sensor_platform_tracks_outage_and_counter_reset(monkeypatch):
    from datetime import UTC, datetime

    from custom_components.matter_reflex import entity, sensor

    monkeypatch.setattr(entity, "get_node_device_identifier", lambda *_: ("matter", "test"))
    entry = SimpleNamespace(unique_id="fabric-node")
    rt = entry.runtime_data = SimpleNamespace(
        entry=entry,
        client=lambda: SimpleNamespace(server_info=None),
        node=31,
        status=None,
        last_sync=None,
    )
    added = []
    await sensor.async_setup_entry(None, entry, added.extend)
    counter, last = added
    assert not counter.available and counter.native_value is None
    assert last.native_value is None
    rt.status = {"executions": 5}
    rt.last_sync = datetime.now(UTC)
    assert counter.available and counter.native_value == 5
    rt.status = None
    assert not counter.available and last.native_value == rt.last_sync
    rt.status = {"executions": 0}
    assert counter.available and counter.native_value == 0
