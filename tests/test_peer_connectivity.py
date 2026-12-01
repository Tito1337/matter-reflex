"""Subscription diagnostics warn only after a fresh, sustained failure."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import CoreState

from custom_components.matter_reflex import connectivity, native
from custom_components.matter_reflex.binary_sensor import ReflexBinarySensor
from custom_components.matter_reflex.connectivity import PeerConnectivity
from custom_components.matter_reflex.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.matter_reflex.runtime import Runtime
from custom_components.matter_reflex.transport import (
    ReflexError,
    checked_status,
    peer_counts,
)


def snapshot(subscribed=1, required=2):
    return {
        "node_id": "000000000000001f",
        "hash": "a" * 64,
        "active": False,
        "executions": 0,
        "peers": required << 8 | subscribed,
    }


@pytest.fixture
def setup(monkeypatch):
    timer = Mock(return_value=Mock())
    monkeypatch.setattr(connectivity, "async_call_later", timer)
    rt = Runtime.__new__(Runtime)
    rt.hass = SimpleNamespace(state=CoreState.running)
    rt.entry = SimpleNamespace(async_create_background_task=Mock())
    rt.monitor = SimpleNamespace(online=True, client=object(), refresh=AsyncMock())
    rt.status = snapshot()
    rt.target_hash = rt.status["hash"]
    rt.acl_synced = True
    rt.issue, rt.clear_issue = Mock(), Mock()
    conn = rt.connectivity = PeerConnectivity(rt)
    return rt, conn, timer


@pytest.mark.asyncio
async def test_sustained_failure_requires_fresh_read_and_keeps_rules_synchronized(
    setup,
):
    rt, conn, timer = setup
    conn.update()
    assert rt.rules_synchronized and rt.peers_connected is False
    timer.assert_called_once_with(rt.hass, 120, conn.elapsed)
    rt.issue.assert_not_called()
    conn.update()  # A repeated observation must not restart the grace period.
    assert timer.call_count == 1
    await conn.check()
    rt.monitor.refresh.assert_awaited_once_with(rt.monitor.client)
    rt.issue.assert_called_once_with(
        "peers", "1 of 2 required Matter peers are subscribed."
    )
    assert conn.warned
    rt.status = snapshot(2)
    conn.update()
    assert rt.peers_connected and not conn.warned
    assert conn.pending is None
    rt.clear_issue.assert_called_with("peers")


@pytest.mark.asyncio
async def test_recovered_during_confirmation_never_warns(setup):
    rt, conn, _ = setup
    conn.update()

    async def recovered(_):
        rt.status = snapshot(2)
        conn.update()

    rt.monitor.refresh.side_effect = recovered
    await conn.check()
    rt.issue.assert_not_called()
    assert rt.peers_connected and conn.pending is None


@pytest.mark.asyncio
async def test_failed_confirmation_does_not_warn_from_stale_status(setup):
    rt, conn, _ = setup
    conn.update()
    rt.monitor.refresh.side_effect = ReflexError("offline")
    await conn.check()
    rt.issue.assert_not_called()
    assert conn.pending is None


@pytest.mark.asyncio
async def test_reconnect_during_confirmation_gets_a_new_grace_period(setup):
    rt, conn, timer = setup
    conn.update()

    async def reconnect(_):
        conn.stop()
        conn.update()

    rt.monitor.refresh.side_effect = reconnect
    await conn.check()
    assert timer.call_count == 2
    rt.issue.assert_not_called()


@pytest.mark.parametrize(
    "reason", ["old_firmware", "offline", "unsynced", "starting", "no_rules"]
)
def test_unknown_or_ineligible_status_cancels_pending_warning(setup, reason):
    rt, conn, timer = setup
    conn.update()
    cancel = timer.return_value
    if reason == "old_firmware":
        del rt.status["peers"]
    elif reason == "offline":
        rt.monitor.online = False
        rt.status = None
    elif reason == "unsynced":
        rt.acl_synced = False
    elif reason == "starting":
        rt.hass.state = CoreState.starting
    else:
        rt.status = snapshot(0, 0)
    conn.update()
    assert conn.pending is None
    cancel.assert_called_once()
    rt.issue.assert_not_called()


def test_changed_rule_image_restarts_grace_and_clears_previous_warning(setup):
    rt, conn, timer = setup
    conn.update()
    conn.warned = True
    rt.target_hash = rt.status["hash"] = "b" * 64
    conn.update()
    assert timer.call_count == 2 and not conn.warned
    assert conn.pending == ("b" * 64, 2)
    rt.clear_issue.assert_called_with("peers")


@pytest.mark.parametrize("packed", [True, -1, 0x10000, 0x0203, 0x4100, "513"])
def test_invalid_counts_rejected_by_both_management_channels(packed):
    status = {**snapshot(), "peers": packed}
    with pytest.raises(ReflexError):
        checked_status(status, 31)
    with pytest.raises(ReflexError):
        native.validate_status_value("peers", packed)


@pytest.mark.parametrize(
    "packed,counts", [(0, (0, 0)), (0x0201, (1, 2)), (0x4040, (64, 64))]
)
def test_peer_count_boundary_values(packed, counts):
    assert peer_counts({"peers": packed}) == counts


@pytest.mark.asyncio
async def test_native_reads_only_advertised_optional_attribute():
    values = {
        native.PREFIX + "2": "a" * 64,
        native.PREFIX + "3": False,
        native.PREFIX + "4": 0,
    }
    node = SimpleNamespace(
        node_data=SimpleNamespace(attributes={native.PREFIX + "65531": [2, 3, 4]})
    )
    client = SimpleNamespace(
        get_node=Mock(return_value=node), read_attribute=AsyncMock(return_value=values)
    )
    assert "peers" not in await native.read_status(client, 31)
    assert native.PEERS_PATH not in client.read_attribute.await_args.args[1]
    node.node_data.attributes[native.PREFIX + "65531"].append(10)
    values[native.PEERS_PATH] = 0x0201
    assert (await native.read_status(client, 31))["peers"] == 0x0201
    assert native.PEERS_PATH in client.read_attribute.await_args.args[1]


@pytest.mark.asyncio
async def test_diagnostics_publish_only_aggregate_counts(setup):
    from homeassistant.config_entries import ConfigEntryState

    rt, _, _ = setup
    rt.channel = None
    rt.status["private_peer_address"] = "do not export"
    entry = SimpleNamespace(state=ConfigEntryState.LOADED, runtime_data=rt)
    data = await async_get_config_entry_diagnostics(None, entry)
    assert data["subscribed_peers"] == 1 and data["required_peers"] == 2
    assert "private_peer_address" not in data


def test_connectivity_entity_is_unavailable_for_old_firmware(setup):
    rt, _, _ = setup
    entity = ReflexBinarySensor.__new__(ReflexBinarySensor)
    entity.runtime, entity.key = rt, "peers_connected"
    assert entity.available and entity.is_on is False
    del rt.status["peers"]
    assert not entity.available and entity.is_on is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [0x86, 0xC3])
async def test_controller_rejecting_only_peer_attribute_keeps_base_status(status):
    values = {
        native.PREFIX + "2": "a" * 64,
        native.PREFIX + "3": False,
        native.PREFIX + "4": 0,
        native.PEERS_PATH: {"Status": status},
    }
    node = SimpleNamespace(
        node_data=SimpleNamespace(attributes={native.PREFIX + "65531": [2, 3, 4, 10]})
    )
    client = SimpleNamespace(
        get_node=Mock(return_value=node), read_attribute=AsyncMock(return_value=values)
    )
    observed = await native.read_status(client, 31)
    assert observed["hash"] == "a" * 64 and observed["executions"] == 0
    assert "peers" not in observed


@pytest.mark.asyncio
async def test_batch_rejection_of_peers_preserves_direct_readiness():
    node = SimpleNamespace(
        node_data=SimpleNamespace(
            attributes={native.PREFIX + "65531": [2, 3, 4, 9, 10]}
        )
    )
    base = {path: snapshot()[key] for path, key in native.STATUS_PATHS.items()}

    async def read(_node, paths):
        if native.PEERS_PATH in paths:
            raise ReflexError("controller cannot read optional peers")
        assert native.READY_PATH in paths
        return {**base, native.READY_PATH: 1}

    client = SimpleNamespace(
        get_node=Mock(return_value=node), read_attribute=AsyncMock(side_effect=read)
    )
    status = await native.read_status(client, 31, include_ready=True)
    assert status["ready"] == 1 and "peers" not in status
    assert client.read_attribute.await_args.args[1] == [
        *native.STATUS_PATHS,
        native.READY_PATH,
    ]


@pytest.mark.asyncio
async def test_batch_rejections_can_fall_back_through_both_optional_fields():
    node = SimpleNamespace(
        node_data=SimpleNamespace(
            attributes={native.PREFIX + "65531": [2, 3, 4, 9, 10]}
        )
    )
    base = {path: snapshot()[key] for path, key in native.STATUS_PATHS.items()}

    async def read(_node, paths):
        if native.PEERS_PATH in paths or native.READY_PATH in paths:
            raise ReflexError("optional attribute unsupported")
        return base

    client = SimpleNamespace(
        get_node=Mock(return_value=node), read_attribute=AsyncMock(side_effect=read)
    )
    status = await native.read_status(client, 31, include_ready=True)
    assert status["hash"] == snapshot()["hash"]
    assert "ready" not in status and "peers" not in status
    assert len(client.read_attribute.await_args_list) == 3
