"""Event-driven status using the actual MatterClient event dispatch contract."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from matter_server.client import MatterClient
from matter_server.common.models import EventType

from custom_components.matter_reflex import native
from custom_components.matter_reflex import status as status_module
from custom_components.matter_reflex.const import CLUSTER, VENDOR
from custom_components.matter_reflex.status import StatusMonitor
from custom_components.matter_reflex.transport import ReflexError


def snapshot(count=1, active=False, digest="a" * 64):
    return {
        "node_id": "000000000000001f",
        "executions": count,
        "hash": digest,
        "active": active,
    }


@pytest.fixture(autouse=True)
def local_timer(monkeypatch):
    monkeypatch.setattr(
        status_module, "async_track_time_interval", Mock(return_value=lambda: None)
    )


def make_client():
    node = SimpleNamespace(
        available=True,
        node_data=SimpleNamespace(
            attributes={
                "0/40/2": VENDOR,
                "0/40/3": "Matter Reflex",
                "1/29/1": [CLUSTER],
                "2/29/1": [6],
            }
        ),
    )
    client = MatterClient("ws://unused.invalid/ws", Mock())
    client.connection._ws_client = SimpleNamespace(closed=False)
    client._nodes[31] = node
    return client


def setup(channel=None):
    client = make_client()
    entry = SimpleNamespace(async_on_state_change=Mock(return_value=Mock()))
    rt = SimpleNamespace(
        node=31,
        entry=SimpleNamespace(
            data={"matter_entry_id": "matter"}, async_on_unload=Mock()
        ),
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(async_get_entry=lambda _: entry)
        ),
        target_hash="a" * 64,
        direct_mask=0,
        observe_image=Mock(),
        images=Mock(),
        status=None,
        acl_synced=True,
        client=Mock(return_value=client),
        channel=channel,
        native_status_readable=True,
        activity=SimpleNamespace(wake=asyncio.Event()),
        notify=Mock(),
        dirty=asyncio.Event(),
        read_status=AsyncMock(return_value=snapshot()),
    )
    monitor = StatusMonitor(rt)
    monitor.start()
    return monitor, rt, client, entry.async_on_state_change.call_args.args[0]


def report(client, index, value, node=31):
    client._signal_event(
        EventType.ATTRIBUTE_UPDATED, value, node, native.PREFIX + str(index)
    )


@pytest.mark.asyncio
async def test_pushed_values_and_lifecycle_never_replay_a_cached_snapshot():
    monitor, rt, client, entry_changed = setup()
    await monitor.refresh(client)
    rt.dirty.clear()
    report(client, 3, True)
    assert rt.status == snapshot(active=True) and not monitor.confirmed
    report(client, 4, 37)
    report(client, 2, "f" * 64)
    assert rt.status == snapshot(37, True, "f" * 64) and rt.dirty.is_set()
    assert monitor.confirmed
    report(client, 2, "", node=99)
    assert rt.status["hash"] == "f" * 64
    # NODE_UPDATED is a full cached interview, not a fresh diagnostic read.
    node = client.get_node(31)
    node.node_data.attributes[native.PREFIX + "4"] = 0
    client._signal_event(EventType.NODE_UPDATED, node, 31)
    assert rt.status["executions"] == 37 and rt.read_status.await_count == 1
    node.available = False
    client._signal_event(EventType.NODE_UPDATED, node, 31)
    assert rt.status is None and not monitor.online
    report(client, 4, 100)
    assert rt.status is None
    replacement = make_client()
    rt.client.return_value = replacement
    entry_changed()
    assert rt.status is None and monitor.client is replacement
    await monitor.refresh(replacement)
    report(client, 4, 800)
    assert rt.status == snapshot()  # old client callbacks were detached
    report(replacement, 3, True)
    assert rt.status == snapshot(active=True)
    replacement._signal_event(EventType.NODE_REMOVED, 31, 31)
    assert monitor.removed and rt.status is None


@pytest.mark.asyncio
async def test_change_during_delayed_api_read_is_preserved_and_disconnect_invalidates_result():
    monitor, rt, client, _ = setup(channel=object())
    await monitor.refresh(client)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(_):
        entered.set()
        await release.wait()
        return snapshot(2)

    rt.read_status.side_effect = slow
    pending = asyncio.create_task(monitor.refresh(client))
    await entered.wait()
    report(client, 4, 3)
    release.set()
    assert (await pending)["executions"] == 3
    entered.clear()
    release.clear()
    pending = asyncio.create_task(monitor.refresh(client))
    await entered.wait()
    client._signal_event(EventType.SERVER_SHUTDOWN)
    release.set()
    with pytest.raises(ReflexError, match="connection changed"):
        await pending
    assert rt.status is None


@pytest.mark.asyncio
async def test_confirmed_stream_has_no_steady_reads(monkeypatch):
    monitor, rt, client, _ = setup()
    monkeypatch.setattr(status_module, "UNCONFIRMED_INTERVAL", 0.01)
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while rt.status is None:
                await asyncio.sleep(0)
        report(client, 3, True)
        report(client, 2, "f" * 64)
        report(client, 4, 1)
        await asyncio.sleep(0.04)
        rt.read_status.assert_awaited_once()
        assert rt.status["active"] is True
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_unobservable_board_is_refreshed_slowly_and_failed_status_is_unknown(
    monkeypatch,
):
    monitor, rt, client, _ = setup(channel=object())
    rt.native_status_readable = False
    rt.read_status.side_effect = [snapshot(), snapshot(2), TimeoutError()]
    monkeypatch.setattr(status_module, "UNCONFIRMED_INTERVAL", 0.01)
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while rt.status is None:
                await asyncio.sleep(0)
            report(client, 4, 1)  # even a partial report cannot prove native reads work
            while rt.read_status.await_count < 3 or rt.status is not None:
                await asyncio.sleep(0.001)
        assert not monitor.confirmed
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_unsupported_or_removed_node_not_resurrected_by_cached_api(monkeypatch):
    monitor, rt, client, _ = setup(channel=object())
    client._signal_event(EventType.NODE_REMOVED, 31, 31)
    task = asyncio.create_task(monitor.run())
    try:
        await asyncio.sleep(0)
        rt.read_status.assert_not_awaited()
        assert rt.status is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_silent_socket_loss_and_same_client_snapshot_replacement():
    monitor, rt, client, _ = setup()
    await monitor.refresh(client)
    report(client, 3, True)
    client.connection._ws_client.closed = True
    monitor.bind()
    assert rt.status is None and not monitor.online
    client.connection._ws_client.closed = False
    monitor.bind()
    assert monitor.online and not monitor.confirmed
    await monitor.refresh(client)
    report(client, 4, 5)
    client._nodes[31] = make_client().get_node(31)
    monitor.bind()
    assert rt.status is None and monitor.online and not monitor.reported_fields
    rt.read_status.assert_awaited()
    assert rt.read_status.await_count == 2  # Local lifecycle checks cause no I/O.


@pytest.mark.asyncio
async def test_partial_native_reporting_refreshes_silent_fields(monkeypatch):
    monitor, rt, client, _ = setup()
    rt.read_status.side_effect = [snapshot(), snapshot(76, True)]
    monkeypatch.setattr(status_module, "UNCONFIRMED_INTERVAL", 0.01)
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while rt.status is None:
                await asyncio.sleep(0)
            report(client, 3, True)
            while rt.status["executions"] != 76:
                await asyncio.sleep(0.001)
        assert monitor.reported_fields == {"active"} and not monitor.confirmed
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_invalid_snapshot_uses_normal_transport_error_handling():
    client = SimpleNamespace(read_attribute=AsyncMock(return_value=None))
    with pytest.raises(ReflexError, match="invalid status snapshot"):
        await native.read_status(client, 31)


@pytest.mark.asyncio
async def test_source_readiness_is_bound_to_its_verified_image():
    monitor, rt, client, _ = setup()
    rt.direct_mask = 5
    rt.read_status.return_value = {**snapshot(), "ready": 1}
    await monitor.refresh(client)
    assert monitor.ready_mask == 1 and monitor.readiness_poll() == 4
    monitor.wake.clear()
    report(client, 9, 5)
    assert monitor.wake.is_set()
    rt.read_status.return_value = {**snapshot(), "ready": 5}
    await monitor.refresh(client)
    assert monitor.ready_hash == rt.target_hash and monitor.ready_mask == 5
    assert monitor.readiness_poll() is None
    monitor.wake.clear()
    report(client, 9, 5)
    assert not monitor.wake.is_set()
    report(client, 2, "b" * 64)
    assert monitor.ready_hash != rt.target_hash and monitor.ready_mask == 0


@pytest.mark.asyncio
async def test_stale_read_cannot_restore_ready_bits_after_source_disconnect():
    monitor, rt, client, _ = setup()
    rt.direct_mask = 1
    rt.read_status.return_value = {**snapshot(), "ready": 0}
    await monitor.refresh(client)

    async def snapshot_before_disconnect(_):
        report(client, 9, 0)
        return {**snapshot(), "ready": 1}

    rt.read_status.side_effect = snapshot_before_disconnect
    monitor.wake.clear()
    await monitor.refresh(client)
    assert monitor.ready_mask == 0
    assert monitor.wake.is_set()


@pytest.mark.asyncio
async def test_missing_mask_and_failed_read_after_source_loss():
    monitor, rt, client, _ = setup()
    rt.direct_mask = 3
    rt.read_status.return_value = {**snapshot(), "ready": 3}
    await monitor.refresh(client)
    rt.read_status.return_value = snapshot()
    await monitor.refresh(client)
    assert monitor.mask_known and monitor.ready_mask == 3
    report(client, 9, 1)
    assert monitor.ready_mask == 1
    rt.read_status.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await monitor.refresh(client)
    report(client, 4, 2)
    assert monitor.ready_mask == 1
    report(client, 9, 3)
    assert monitor.ready_mask == 1  # A positive report still needs its image hash.


@pytest.mark.asyncio
async def test_legacy_native_server_rejects_optional_field_but_exposes_installed_image():
    baseline = {path: snapshot()[key] for path, key in native.STATUS_PATHS.items()}
    client = SimpleNamespace(
        read_attribute=AsyncMock(side_effect=[ReflexError("unknown path"), baseline])
    )
    status = await native.read_status(client, 31, include_ready=True)
    assert status["hash"] == snapshot()["hash"] and "ready" not in status
    assert client.read_attribute.await_args.args[1] == list(native.STATUS_PATHS)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_image,expected", [(True, 1), (False, 0)])
async def test_restored_mask_requires_matching_live_hash(same_image, expected):
    monitor, rt, client, _ = setup()
    rt.direct_mask = 3
    monitor.restored_ready = (rt.target_hash if same_image else "b" * 64, 3)
    report(client, 9, 1)
    assert monitor.ready_hash is None and monitor.ready_mask == 0
    await monitor.refresh(client)
    assert monitor.ready_mask == expected
    assert monitor.mask_known is same_image


@pytest.mark.asyncio
async def test_reconnect_retries_until_readiness_and_hash_are_verified_together():
    monitor, rt, client, _ = setup()
    rt.direct_mask = 1
    ready = {**snapshot(), "ready": 1}
    rt.read_status.return_value = ready
    await monitor.refresh(client)
    for path, key in native.STATUS_PATHS.items():
        monitor.attribute(path, EventType.ATTRIBUTE_UPDATED, ready[key])
    assert monitor.confirmed

    report(client, 9, 0)
    assert monitor.ready_mask == 0
    report(client, 9, 1)
    rt.read_status.return_value = snapshot()
    await monitor.refresh(client)
    assert monitor.confirmed and monitor.ready_mask == 0
    assert monitor.readiness_poll() == 4

    rt.read_status.return_value = ready
    await monitor.refresh(client)
    assert monitor.ready_hash == ready["hash"] and monitor.ready_mask == 1
    assert monitor.readiness_poll() is None


@pytest.mark.asyncio
async def test_peer_reports_are_atomic_and_bound_to_the_current_image():
    monitor, rt, client, _ = setup()
    rt.read_status.return_value = {**snapshot(), "peers": 0x0201}
    await monitor.refresh(client)
    report(client, 10, 0x0202)
    assert rt.status["peers"] == 0x0202
    report(client, 2, "b" * 64)
    assert "peers" not in rt.status
    # A report received during a slow status read must win over that read.
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(_):
        entered.set()
        await release.wait()
        return {**snapshot(digest="b" * 64), "peers": 0x0202}

    rt.read_status.side_effect = delayed
    pending = asyncio.create_task(monitor.refresh(client))
    await entered.wait()
    report(client, 10, 0x0201)
    release.set()
    assert (await pending)["peers"] == 0x0201


@pytest.mark.asyncio
async def test_optional_esphome_timeout_preserves_valid_native_status(monkeypatch):
    from types import MethodType

    from custom_components.matter_reflex import runtime as runtime_module

    monitor, rt, client, _ = setup()
    rt.direct_mask = 1
    expected = {**snapshot(), "ready": 1}
    monkeypatch.setattr(native, "read_status", AsyncMock(return_value=expected))
    monkeypatch.setattr(
        runtime_module, "SUPPLEMENTAL_STATUS_TIMEOUT", 0.02, raising=False
    )
    monkeypatch.setattr(status_module, "STATUS_REFRESH_TIMEOUT", 0.08, raising=False)

    async def stalled(_):
        await asyncio.Future()

    rt.channel = SimpleNamespace(status=AsyncMock(side_effect=stalled))
    rt.read_status = MethodType(runtime_module.Runtime.read_status, rt)
    # The caller timeout bounds the old implementation too, so this regression
    # fails promptly if the optional call consumes the whole refresh budget.
    async with asyncio.timeout(0.15):
        result = await monitor.refresh(client)
    assert result == expected and monitor.ready_mask == 1
    assert rt.native_status_readable
    rt.channel.status.assert_awaited_once_with(client)


@pytest.mark.asyncio
async def test_peer_failure_report_wakes_idle_monitor_and_polls_unreported_recovery(
    monkeypatch,
):
    monitor, rt, client, _ = setup()
    healthy, missing = {**snapshot(), "peers": 0x0202}, {**snapshot(), "peers": 0x0201}
    rt.read_status.return_value = healthy
    monkeypatch.setattr(status_module, "UNCONFIRMED_INTERVAL", 0.01)
    monkeypatch.setattr(status_module, "PEER_POLL_INTERVAL", 0.02, raising=False)
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while rt.status is None:
                await asyncio.sleep(0)
        for path, key in native.STATUS_PATHS.items():
            monitor.attribute(path, EventType.ATTRIBUTE_UPDATED, healthy[key])
        report(client, 10, 0x0202)
        await asyncio.sleep(0.04)
        assert monitor.confirmed and rt.read_status.await_count == 1
        rt.read_status.return_value = missing
        report(client, 10, 0x0201)
        async with asyncio.timeout(1):
            while rt.read_status.await_count < 2:
                await asyncio.sleep(0.001)
        # The target recovers but its report is lost. The scheduled poll must
        # discover this even while every ordinary vendor report is confirmed.
        rt.read_status.return_value = healthy
        async with asyncio.timeout(1):
            while rt.status["peers"] != 0x0202:
                await asyncio.sleep(0.001)
        assert rt.read_status.await_count >= 3
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_transient_api_failure_does_not_stop_optional_peer_retries(monkeypatch):
    from types import MethodType

    from custom_components.matter_reflex import runtime as runtime_module

    monitor, rt, _client, _ = setup(channel=object())
    healthy = {**snapshot(), "peers": 0x0202}
    monkeypatch.setattr(native, "read_status", AsyncMock(return_value=snapshot()))
    monkeypatch.setattr(status_module, "UNCONFIRMED_INTERVAL", 0.02)
    failed = asyncio.Event()
    attempts = 0

    async def api(_):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            failed.set()
            raise ReflexError("temporary encrypted API failure")
        return healthy

    rt.channel = SimpleNamespace(status=AsyncMock(side_effect=api))
    rt.read_status = MethodType(runtime_module.Runtime.read_status, rt)
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while rt.status is None:
                await asyncio.sleep(0)
            for path, key in native.STATUS_PATHS.items():
                monitor.attribute(path, EventType.ATTRIBUTE_UPDATED, healthy[key])
            await failed.wait()
        await asyncio.sleep(0)
        assert "peers" not in rt.status and not monitor.confirmed
        async with asyncio.timeout(1):
            while attempts < 3 or "peers" not in rt.status:
                await asyncio.sleep(0.001)
        assert rt.status["peers"] == 0x0202
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_firmware_capability_survives_missing_first_peer_snapshot():
    monitor, rt, client, _ = setup()
    node = client.get_node(31)
    node.node_data.attributes[native.SOFTWARE_VERSION_PATH] = 7
    monitor.bind()
    await monitor.refresh(client)
    for path, key in native.STATUS_PATHS.items():
        monitor.attribute(path, EventType.ATTRIBUTE_UPDATED, snapshot()[key])
    assert "peers" not in rt.status and not monitor.confirmed
    # An explicit downgrade removes the expectation of the optional field;
    # merely omitting the field from a failed read did not.
    node.node_data.attributes[native.SOFTWARE_VERSION_PATH] = 6
    monitor.bind()
    await monitor.refresh(client)
    assert monitor.confirmed


@pytest.mark.asyncio
async def test_optional_status_enrichment_does_not_swallow_unload_cancellation(
    monkeypatch,
):
    from types import MethodType

    from custom_components.matter_reflex import runtime as runtime_module

    monitor, rt, client, _ = setup()
    expected = {**snapshot(), "ready": 1}
    rt.direct_mask = 1
    monkeypatch.setattr(native, "read_status", AsyncMock(return_value=expected))
    started = asyncio.Event()

    async def stalled(_):
        started.set()
        await asyncio.Future()

    rt.channel = SimpleNamespace(status=AsyncMock(side_effect=stalled))
    rt.read_status = MethodType(runtime_module.Runtime.read_status, rt)
    pending = asyncio.create_task(monitor.refresh(client))
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


@pytest.mark.asyncio
async def test_required_esphome_readiness_retains_overall_refresh_budget(monkeypatch):
    from types import MethodType

    from custom_components.matter_reflex import runtime as runtime_module

    monitor, rt, client, _ = setup()
    rt.direct_mask = 1
    expected = {**snapshot(), "ready": 1, "peers": 0x0202}
    monkeypatch.setattr(native, "read_status", AsyncMock(return_value=snapshot()))
    monkeypatch.setattr(runtime_module, "SUPPLEMENTAL_STATUS_TIMEOUT", 0.02)
    monkeypatch.setattr(status_module, "STATUS_REFRESH_TIMEOUT", 0.15)

    async def delayed(_):
        await asyncio.sleep(0.04)
        return expected

    rt.channel = SimpleNamespace(status=AsyncMock(side_effect=delayed))
    rt.read_status = MethodType(runtime_module.Runtime.read_status, rt)
    assert await monitor.refresh(client) == expected
    assert monitor.ready_mask == 1


def test_newly_discovered_peer_attribute_wakes_same_node_monitor():
    monitor, _rt, client, _ = setup()
    monitor.wake.clear()
    node = client.get_node(31)
    node.node_data.attributes[native.PREFIX + "65531"] = [2, 3, 4, 10]
    monitor.bind()
    assert monitor.peers_supported and monitor.wake.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [False, True])
async def test_worker_cancellation_clears_pending_state_and_preserves_lock_ownership(
    queued,
):
    monitor, rt, client, _ = setup()
    entered = asyncio.Event()

    async def stalled(_):
        entered.set()
        await asyncio.Future()

    rt.read_status.side_effect = stalled
    if queued:
        await monitor.lock.acquire()  # An external confirmation owns the lock.
    task = asyncio.create_task(monitor.run())
    try:
        async with asyncio.timeout(1):
            while not monitor.worker_refresh_pending:
                await asyncio.sleep(0)
            if not queued:
                await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not monitor.worker_refresh_pending
        assert monitor.lock.locked() is queued
        assert entered.is_set() is not queued
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if queued:
            monitor.lock.release()
    rt.read_status.side_effect = None
    assert await monitor.refresh(client) == snapshot()
