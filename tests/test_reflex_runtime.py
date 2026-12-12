"""Contract and safety checks for the HA half of Matter Reflex."""

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import CoreState

from custom_components.matter_reflex.acl import ACL, AclManager, plan
from custom_components.matter_reflex.runtime import Runtime
from custom_components.matter_reflex.transport import ReflexError

ADMIN = {"1": 5, "2": 2, "3": [112233], "4": None, "254": 2}
SUBJECT = 0x100000000000011


class MemoryStore:
    def __init__(self):
        self.value = None

    async def async_load(self):
        return copy.deepcopy(self.value)

    async def async_save(self, value):
        self.value = copy.deepcopy(value)


class Device:
    def __init__(self):
        self.rows = [copy.deepcopy(ADMIN)]
        self.server_info = SimpleNamespace(schema_version=14)
        self.writes = 0

    def get_nodes(self):
        return [SimpleNamespace(node_id=15)]

    async def read(self, node, attribute_paths, fabric_filtered):
        assert fabric_filtered
        return SimpleNamespace(
            attributes={
                ACL: copy.deepcopy(self.rows),
                "0/62/5": 2,
                "0/31/3": 3,
                "0/31/4": 3,
            }
        )

    async def write_attribute(self, node, path, value):
        assert node == 15 and path == ACL
        self.writes += 1
        self.rows = copy.deepcopy(value)
        return [{"Status": 0}]


@pytest.mark.asyncio
async def test_acl_idempotent_then_pruned_after_restart():
    client, store = Device(), MemoryStore()
    acl = AclManager(store, SUBJECT)
    wanted = {15: {(1, 6, 3), (1, 8, 3)}}
    await acl.load()
    await acl.reconcile(client, wanted, False)
    assert client.rows[0] == ADMIN
    assert client.rows[1]["3"] == [SUBJECT]
    assert client.rows[1]["4"] == [
        {"0": 6, "1": 1, "2": None},
        {"0": 8, "1": 1, "2": None},
    ]
    await acl.reconcile(client, wanted, True)
    assert client.writes == 1
    restarted = AclManager(store, SUBJECT)
    await restarted.load()
    await restarted.reconcile(client, {}, True)
    assert client.rows == [ADMIN] and client.writes == 2 and store.value == {}


@pytest.mark.asyncio
async def test_user_owned_equivalent_acl_never_adopted():
    client, store = Device(), MemoryStore()
    client.rows += [{"1": 3, "2": 2, "3": [SUBJECT], "4": None, "254": 2}]
    acl = AclManager(store, SUBJECT)
    await acl.reconcile(client, {15: {(1, 6, 3)}}, True)
    await acl.reconcile(client, {}, True)
    assert client.writes == 0 and store.value is None


@pytest.mark.asyncio
async def test_pending_write_resumed_without_duplicate():
    client, store = Device(), MemoryStore()
    acl = AclManager(store, SUBJECT)
    write = client.write_attribute

    async def committed_then_disconnected(*args):
        await write(*args)
        raise TimeoutError

    client.write_attribute = committed_then_disconnected
    with pytest.raises(TimeoutError):
        await acl.reconcile(client, {15: {(1, 59, 1)}}, False)
    assert store.value["15"]["pending"]
    restarted = AclManager(store, SUBJECT)
    await restarted.load()
    await restarted.reconcile(client, {15: {(1, 59, 1)}}, False)
    assert client.writes == 1 and "pending" not in store.value["15"]


@pytest.mark.asyncio
async def test_concurrent_change_aborts_before_write():
    client, acl = Device(), AclManager(MemoryStore(), SUBJECT)
    initial = await acl.snapshot(client, 15)
    changed = ([dict(ADMIN, **{"3": [123]})], *initial[1:])
    acl.snapshot = AsyncMock(side_effect=[initial, changed])
    with pytest.raises(ReflexError, match="Concurrent"):
        await acl.reconcile(client, {15: {(1, 6, 3)}}, True)
    assert client.writes == 0
    assert acl.store.value == {}


@pytest.mark.parametrize(
    "rows,limit",
    [
        ([], 3),
        ([dict(ADMIN, **{"3": [SUBJECT]})], 3),
        ([dict(ADMIN, **{"254": 3})], 3),
        ([dict(ADMIN, **{"4": []})], 3),
        ([ADMIN], 1),
        ([ADMIN, dict(ADMIN, **{"3": [456]})], 3),
    ],
)
def test_acl_refuses_ambiguous_admin_or_exhaustion(rows, limit):
    with pytest.raises(ReflexError):
        plan(rows, [], SUBJECT, {(1, 6, 3)}, 2, 3, limit, True)


@pytest.mark.asyncio
async def test_absent_old_node_does_not_block_remaining_cleanup():
    client, store = Device(), MemoryStore()
    acl = AclManager(store, SUBJECT)
    await acl.reconcile(client, {15: {(1, 6, 3)}}, False)
    await acl.record(3, {"owned": [copy.deepcopy(client.rows[1])]})
    previous = copy.deepcopy(store.value["3"])
    await acl.reconcile(client, {}, True)
    assert client.rows == [ADMIN]
    assert store.value == {"3": previous}


@pytest.mark.asyncio
async def test_final_snapshot_after_persisting_intent():
    client, store = Device(), MemoryStore()
    acl = AclManager(store, SUBJECT)
    persist = store.async_save

    async def simulate_external_edit_at_save(value):
        if value.get("15", {}).get("pending"):
            client.rows.append({"1": 1, "2": 2, "3": [200], "4": None, "254": 2})
        await persist(value)

    store.async_save = simulate_external_edit_at_save
    with pytest.raises(ReflexError, match="Concurrent ACL"):
        await acl.reconcile(client, {15: {(1, 6, 3)}}, False)
    assert client.writes == 0
    assert store.value == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [CoreState.starting, CoreState.stopping])
async def test_no_lease_or_sync_outside_running(state, monkeypatch):
    runtime = Runtime.__new__(Runtime)
    runtime.sync_lock = asyncio.Lock()
    runtime.hass = SimpleNamespace(state=state, is_running=True)
    runtime.client = Mock(
        side_effect=AssertionError("Contacted Matter during startup/shutdown")
    )
    await runtime.sync()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await runtime._lease_loop()
    runtime.client.assert_not_called()


@pytest.mark.asyncio
async def test_matter_disconnect_cancellation_retries_but_unload_stops(monkeypatch):
    import asyncio

    from custom_components.matter_reflex.runtime import Runtime

    runtime = Runtime.__new__(Runtime)
    runtime.sync_lock = asyncio.Lock()
    tries = 0

    async def worker():
        nonlocal tries
        tries += 1
        if tries == 1:
            pending = asyncio.get_running_loop().create_future()
            pending.cancel()
            await pending

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    await runtime._maintain_task(worker)
    assert tries == 2

    started = asyncio.Event()

    async def pending_read():
        started.set()
        await asyncio.Future()

    task = asyncio.create_task(runtime._maintain_task(pending_read))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cover_acl_exact_target_and_cleanup():
    client, store = Device(), MemoryStore()
    acl = AclManager(store, SUBJECT)
    await acl.reconcile(client, {15: {(7, 0x0102, 3)}}, True)
    assert client.rows == [
        ADMIN,
        {
            "1": 3,
            "2": 2,
            "3": [SUBJECT],
            "4": [{"0": 0x0102, "1": 7, "2": None}],
            "254": 2,
        },
    ]
    await acl.reconcile(client, {}, True)
    assert client.rows == [ADMIN] and store.value == {}


@pytest.mark.parametrize("grant", [(7, 0x0102, 1), (7, 0x0102, 4), (7, 0x0103, 3)])
def test_cover_acl_rejects_other_clusters_or_privileges(grant):
    with pytest.raises(ReflexError, match="Unsupported ACL"):
        plan([ADMIN], [], SUBJECT, {grant}, 2, 3, 3, True)


@pytest.mark.asyncio
async def test_permission_change_reconciles_with_same_rule_image(monkeypatch):
    from custom_components.matter_reflex import runtime as integration
    from custom_components.matter_reflex.compiler import Compilation
    from custom_components.matter_reflex.wire import digest

    runtime = Runtime.__new__(Runtime)
    runtime.sync_lock = asyncio.Lock()
    runtime.hass = SimpleNamespace(state=CoreState.running)
    runtime.entry = SimpleNamespace(
        entry_id="reflex", data={"matter_entry_id": "matter"}
    )
    runtime.node = SUBJECT
    client = Mock()
    runtime.client = Mock(return_value=client)
    runtime.acls = SimpleNamespace(reconcile=AsyncMock())
    runtime.transfer = AsyncMock()
    runtime.activity = Mock(rules={})
    runtime.images = SimpleNamespace(prepare=AsyncMock(), maps={})
    runtime.direct_mask = 0
    runtime.clear_issue = Mock()
    runtime.notify = Mock()
    runtime.acl_synced = False
    runtime.synced_permissions = None

    image = b"unchanged rule image"
    runtime.status = None

    async def observed(_):
        runtime.status = {"hash": digest(image)}
        return runtime.status

    runtime.monitor = SimpleNamespace(
        refresh=AsyncMock(side_effect=observed), ready_hash=None
    )
    before = {15: {(1, 6, 3)}}
    after = {15: {(1, 6, 3), (1, 8, 3)}}
    monkeypatch.setattr(integration, "is_reflex", lambda _: True)
    monkeypatch.setattr(
        integration.ir, "async_get", lambda _: SimpleNamespace(issues={})
    )
    monkeypatch.setattr(
        integration,
        "async_compile",
        AsyncMock(
            side_effect=[Compilation(image, {}, p) for p in (before, before, after, after)]
        ),
    )

    await runtime.sync()
    runtime.acls.reconcile.reset_mock()
    runtime.monitor.refresh.reset_mock()
    await runtime.sync()
    runtime.acls.reconcile.assert_not_awaited()
    runtime.monitor.refresh.assert_not_awaited()
    await runtime.sync()
    assert runtime.acls.reconcile.await_count == 2
    assert runtime.acls.reconcile.await_args_list[0].args == (client, after)
    assert runtime.acls.reconcile.await_args_list[0].kwargs == {"prune": False}
    assert runtime.acls.reconcile.await_args_list[1].args == (client, after)
    assert runtime.acls.reconcile.await_args_list[1].kwargs == {"prune": True}
    runtime.transfer.assert_not_awaited()
    # A stale snapshot followed by a matching refresh needs a fresh proof.
    runtime.status = None
    runtime.acls.reconcile.reset_mock()
    await runtime.sync()
    assert runtime.acls.reconcile.await_count == 2
    assert runtime.rules_synchronized


@pytest.mark.asyncio
async def test_failed_prune_never_publishes_success_before_backoff(monkeypatch):
    from custom_components.matter_reflex import runtime as integration
    from custom_components.matter_reflex.compiler import Compilation
    from custom_components.matter_reflex.wire import digest, encode

    rt = Runtime.__new__(Runtime)
    rt.sync_lock = asyncio.Lock()
    rt.hass = SimpleNamespace(state=CoreState.running)
    rt.entry = SimpleNamespace(entry_id="board", data={"matter_entry_id": "matter"})
    rt.node = SUBJECT
    rt.client = Mock()
    rt.activity = Mock(rules={})
    rt.images = SimpleNamespace(prepare=AsyncMock(), maps={})
    rt.direct_mask = 0
    rt.target_hash = "a" * 64
    rt.status = {"hash": rt.target_hash}
    rt.acl_synced = True
    rt.synced_permissions = {15: {(1, 6, 3)}}
    rt.dirty = asyncio.Event()
    rt.dirty.set()
    rt.issue = Mock()
    events = []
    rt.notify = lambda: events.append(rt.rules_synchronized)
    image = encode([])

    async def transfer(client, payload):
        assert payload == image
        rt.status = {"hash": digest(payload)}
        rt.notify()

    async def reconcile(client, permissions, prune):
        if prune:
            assert rt.rules_synchronized is False
            raise ReflexError("peer offline")

    async def backoff(delay):
        assert delay == integration.RETRY_INTERVAL
        events.append("sleep")
        raise asyncio.CancelledError

    rt.monitor = SimpleNamespace(
        online=True, ready_hash=None, refresh=AsyncMock(side_effect=lambda _: rt.status)
    )
    rt.acls = SimpleNamespace(reconcile=reconcile)
    rt.transfer = transfer
    monkeypatch.setattr(integration, "is_reflex", lambda _: True)
    monkeypatch.setattr(integration.ir, "async_get", lambda _: SimpleNamespace(issues={}))
    monkeypatch.setattr(integration, "async_compile", AsyncMock(return_value=Compilation(image, {}, {})))
    monkeypatch.setattr(asyncio, "sleep", backoff)
    with pytest.raises(asyncio.CancelledError):
        await rt._sync_loop()
    rt.issue.assert_called_once_with("sync", "peer offline")
    assert events == [False, False, False, "sleep"]


@pytest.mark.asyncio
async def test_retirement_waits_for_previous_transfer_and_survives_restart(monkeypatch, tmp_path):
    from homeassistant.core import HomeAssistant

    from custom_components.matter_reflex import runtime as integration
    from custom_components.matter_reflex.compiler import Compilation
    from custom_components.matter_reflex.wire import Rule, digest, encode

    hass = HomeAssistant(str(tmp_path))
    hass.state = CoreState.running
    entry = SimpleNamespace(
        entry_id="test", data={"matter_entry_id": "matter", "node_id": SUBJECT, "fabric": 2}
    )
    client, store = Device(), MemoryStore()
    client.get_node = lambda _: SimpleNamespace(available=True)
    monkeypatch.setattr(integration, "is_reflex", lambda _: True)
    monkeypatch.setattr(integration.ir, "async_get", lambda _: SimpleNamespace(issues={}))
    image = encode([Rule(1, 21, 1, 1, 0, 15, 1, 1)])
    compile_rules = AsyncMock(return_value=Compilation(image, {}, {15: {(1, 6, 3)}}))
    monkeypatch.setattr(integration, "async_compile", compile_rules)
    installed = [encode([])]
    started = asyncio.Event()
    release = asyncio.Event()

    async def transfer(_, payload):
        if payload == image:
            started.set()
            await release.wait()
        installed.append(payload)

    async def make_runtime():
        rt = Runtime(hass, entry)
        rt.notify = rt.clear_issue = Mock()
        rt.client = lambda: client
        rt.acls = AclManager(store, SUBJECT)
        await rt.acls.load()
        rt.monitor.client = client
        rt.transfer = transfer
        rt.images.prepare = AsyncMock()
        rt.read_status = AsyncMock(
            side_effect=lambda _: {"hash": digest(installed[-1]), "executions": 0}
        )
        return rt

    rt = await make_runtime()
    initial = asyncio.create_task(rt.sync())
    async with asyncio.timeout(3):
        await started.wait()
        entry.data["retiring"] = True
        removal = asyncio.create_task(rt.sync())
        await asyncio.sleep(0)
        assert not removal.done()
        release.set()
        await asyncio.gather(initial, removal)
    assert installed == [encode([]), image, encode([])]
    assert rt.rules_synchronized and client.rows == [ADMIN] and not store.value
    restarted = await make_runtime()
    await restarted.sync()
    assert restarted.rules_synchronized and installed[-1] == encode([])
    compile_rules.assert_awaited_once()

    # Exercise the actual service and permission ledger across resume,
    # permanent peer removal, acknowledgement and a returning device.
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.matter_reflex import async_setup

    entry.domain = "matter_reflex"
    entry.state = ConfigEntryState.LOADED
    entry.runtime_data = restarted
    entry.setup_lock = asyncio.Lock()
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda _: entry,
        async_update_entry=lambda selected, data: setattr(selected, "data", data),
    )
    assert await async_setup(hass, {})

    async def call(name, **fields):
        await hass.services.async_call(
            entry.domain, name, {"config_entry_id": entry.entry_id, **fields}, blocking=True
        )

    await call("resume")
    assert restarted.dirty.is_set()
    await restarted.sync()
    assert installed[-1] == image and store.value["15"]["owned"]
    client.get_nodes = lambda: [SimpleNamespace(node_id=SUBJECT)]
    with pytest.raises(ServiceValidationError) as missing:
        await call("prepare_removal")
    assert missing.value.translation_placeholders["nodes"] == "15"
    assert installed[-1] == encode([]) and store.value["15"]["owned"]
    await call("prepare_removal", acknowledge_removed_peers="15")
    assert store.value["15"]["owned"] and client.rows != [ADMIN]
    client.get_nodes = lambda: [SimpleNamespace(node_id=15)]
    await restarted.sync()
    assert not store.value and client.rows == [ADMIN]
