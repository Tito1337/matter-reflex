"""Management-request budgets with real status/activity loops and a virtual clock."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant
from matter_server.common.models import EventType

from custom_components.matter_reflex import activity as activity_module
from custom_components.matter_reflex import native
from custom_components.matter_reflex import status as status_module
from custom_components.matter_reflex.compiler import ActivityRule
from custom_components.matter_reflex.runtime import Runtime
from custom_components.matter_reflex.transport import ReflexError
from custom_components.matter_reflex.wire import Rule


class Clock:
    """Expire real asyncio timeout contexts without waiting for wall-clock minutes."""

    def __init__(self):
        self.now = 0
        self.pending = []

    @asynccontextmanager
    async def timeout(self, delay):
        async with asyncio.timeout(None) as timer:
            entry = (self.now + delay, timer) if delay is not None else None
            if entry is not None:
                self.pending.append(entry)
            try:
                yield
            finally:
                if entry is not None:
                    self.pending.remove(entry)

    async def settle(self):
        # Let expired timeouts, their cancellations, and the next loop iteration run.
        for _ in range(8):
            await asyncio.sleep(0)

    async def advance(self, seconds):
        target = self.now + seconds
        while deadlines := [when for when, _ in self.pending if when <= target]:
            self.now = min(deadlines)
            for when, timer in tuple(self.pending):
                if when <= self.now:
                    timer.reschedule(asyncio.get_running_loop().time() - 1)
            await self.settle()
        self.now = target
        await self.settle()


@pytest_asyncio.fixture
async def traffic(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    entry = SimpleNamespace(
        entry_id="quiet",
        data={"node_id": 31, "fabric": 1, "mode": "matter"},
    )
    rt = Runtime(hass, entry)
    state = {
        "node_id": "000000000000001f",
        "hash": "a" * 64,
        "active": False,
        "executions": 0,
        "ready": 1,
        "peers": 0x0202,
        "journal": "",
    }
    node = SimpleNamespace(
        node_data=SimpleNamespace(attributes={native.PREFIX + "65531": [2, 3, 4, 9]})
    )

    async def read_attributes(_node, paths):
        values = {path: state[key] for path, key in native.STATUS_PATHS.items()}
        values[native.READY_PATH] = state["ready"]
        values[native.PEERS_PATH] = state["peers"]
        return {path: values[path] for path in paths}

    wire = SimpleNamespace(
        get_node=Mock(return_value=node),
        read_attribute=AsyncMock(side_effect=read_attributes),
    )
    rt.client = Mock(return_value=wire)
    rt.channel = SimpleNamespace(
        status=AsyncMock(side_effect=lambda _: dict(state)),
        activity=AsyncMock(side_effect=lambda _: dict(state)),
    )
    rt.status = dict(state)
    rt.native_status_readable = True
    rt.target_hash = state["hash"]
    rt.direct_mask = 1
    rt.acl_synced = True
    # Persistence and HA UI dispatch do not send management requests.
    rt.notify = Mock()
    rt.images.remember_ready = Mock()
    row = ActivityRule(
        "automation.lamp",
        Rule(1, 5, 2, 6, 1, 7, 1, 0, direct=True),
        "light.lamp",
        "event.button",
    )
    rt.images.maps[state["hash"]] = {1: row}
    rt.activity.configure(state["hash"], {1: row})
    rt.activity.seen.append("loaded")
    monitor = rt.monitor
    monitor.client = wire
    monitor.online = True
    monitor.software_version = 7
    monitor.peers_supported = True
    monitor.reported_fields.update(native.STATUS_PATHS.values())
    monitor.ready_hash = state["hash"]
    monitor.ready_mask = 1
    monitor.mask_known = True
    monitor.ready_reported = True
    clock = Clock()
    monkeypatch.setattr(
        status_module, "asyncio", SimpleNamespace(timeout=clock.timeout)
    )
    monkeypatch.setattr(
        activity_module, "asyncio", SimpleNamespace(timeout=clock.timeout)
    )
    tasks = []

    async def start():
        tasks.extend(
            [
                asyncio.create_task(monitor.run()),
                asyncio.create_task(rt.activity.run()),
            ]
        )
        await clock.settle()

    yield SimpleNamespace(
        rt=rt, state=state, wire=wire, node=node, clock=clock, start=start
    )
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_reports", [False, True])
@pytest.mark.parametrize("direct", [False, True])
async def test_idle_hour_has_no_periodic_journal_reads_but_execution_report_reads_activity(
    traffic,
    peer_reports,
    direct,
):
    rt, clock = traffic.rt, traffic.clock
    if not direct:
        row = rt.activity.rules[1]
        rt.activity.rules[1] = replace(row, row=replace(row.row, direct=False))
        rt.images.maps[rt.target_hash] = rt.activity.rules
        rt.direct_mask = 0
    if peer_reports:
        rt.monitor.reported_fields.add("peers")
        traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    await traffic.start()
    await clock.advance(3600)
    assert rt.channel.activity.await_count == int(direct)
    # The optional diagnostic fallback remains bounded to one status read per 5m.
    assert traffic.wire.read_attribute.await_count == (1 if peer_reports else 13)
    assert rt.channel.status.await_count == (0 if peer_reports else 13)
    traffic.state["executions"] = 1
    rt.monitor.attribute(native.PREFIX + "4", EventType.ATTRIBUTE_UPDATED, 1)
    await clock.settle()
    assert rt.channel.activity.await_count == int(direct) + 1
    await clock.advance(60)
    assert rt.channel.activity.await_count == int(direct) + 1


@pytest.mark.asyncio
async def test_unreliable_base_reports_keep_the_existing_journal_fallback(traffic):
    traffic.rt.monitor.reported_fields.discard("executions")
    await traffic.start()
    await traffic.clock.advance(90)
    assert traffic.rt.channel.activity.await_count == 4


@pytest.mark.asyncio
async def test_supplemental_failure_retries_without_activating_journal_polling(traffic):
    rt = traffic.rt
    rt.channel.status.side_effect = [
        dict(traffic.state),
        ReflexError("temporary failure"),
        dict(traffic.state),
    ]
    await traffic.start()
    await traffic.clock.advance(300)
    assert "peers" not in rt.status
    await traffic.clock.advance(300)
    assert rt.status["peers"] == 0x0202
    assert rt.channel.status.await_count == 3
    rt.channel.activity.assert_awaited_once()


@pytest.mark.asyncio
async def test_healthy_attribute_changes_do_not_wake_optional_status_polling(traffic):
    await traffic.start()
    traffic.state["active"] = True
    traffic.rt.monitor.attribute(native.PREFIX + "3", EventType.ATTRIBUTE_UPDATED, True)
    await traffic.clock.advance(299)
    traffic.wire.read_attribute.assert_awaited_once()
    traffic.rt.channel.status.assert_awaited_once()
    traffic.rt.channel.activity.assert_awaited_once()
    await traffic.clock.advance(1)
    assert traffic.rt.channel.status.await_count == 2


@pytest.mark.asyncio
async def test_missing_peer_starts_fast_polls_and_lost_recovery_report_is_observed(
    traffic,
):
    rt = traffic.rt
    rt.monitor.reported_fields.add("peers")
    traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    await traffic.start()
    traffic.state["peers"] = 0x0201
    rt.monitor.attribute(native.PEERS_PATH, EventType.ATTRIBUTE_UPDATED, 0x0201)
    await traffic.clock.settle()
    assert traffic.wire.read_attribute.await_count == 2
    traffic.state["peers"] = 0x0202  # Recovery report is lost.
    await traffic.clock.advance(30)
    assert rt.status["peers"] == 0x0202
    assert traffic.wire.read_attribute.await_count == 3
    await traffic.clock.advance(600)
    assert traffic.wire.read_attribute.await_count == 3
    rt.channel.activity.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_activity_read_retries_then_returns_to_event_driven_reads(traffic):
    rt = traffic.rt
    rt.channel.activity.side_effect = [
        ReflexError("temporary activity failure"),
        dict(traffic.state),
    ]
    await traffic.start()
    rt.channel.activity.assert_awaited_once()
    await traffic.clock.advance(30)
    assert rt.channel.activity.await_count == 2
    await traffic.clock.advance(600)
    assert rt.channel.activity.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_reports", [False, True])
async def test_native_read_loss_preserves_journal_burst_and_recovery_stops_polling(
    traffic,
    monkeypatch,
    peer_reports,
):
    rt, clock = traffic.rt, traffic.clock
    records = Mock()
    monkeypatch.setattr(activity_module, "async_log_entry", records)
    rt.activity.store = Mock()
    if peer_reports:
        rt.monitor.reported_fields.add("peers")
        traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    await traffic.start()
    await clock.advance(3600)
    rt.channel.activity.assert_awaited_once()
    native_read = traffic.wire.read_attribute.side_effect
    traffic.wire.read_attribute.side_effect = ReflexError("native reads lost")
    if peer_reports:
        # A verification outside the monitor loop can discover the same failure.
        await rt.monitor.refresh(traffic.wire)
        await clock.settle()
    else:
        await clock.advance(300)
    assert not rt.monitor.reports_confirmed
    # No execution report arrives. Forty outcomes overflow the 32-entry board
    # journal before a five-minute status refresh, but fit the 30s fallback.
    for run in range(1, 41):
        traffic.state["executions"] = run
        traffic.state["journal"] = (
            traffic.state["journal"] + f"{run:016x}{1:08x}{0:04x}"
        )[-32 * 28 :]
        await clock.advance(5)
    await clock.advance(100)
    assert records.call_count == 40
    assert set(rt.activity.seen) - {"loaded"} == {
        f"{run:016x}/1" for run in range(1, 41)
    }
    traffic.wire.read_attribute.side_effect = native_read
    await rt.monitor.refresh(traffic.wire)
    assert rt.monitor.reports_confirmed
    # Let the final already-scheduled fallback expire, then verify quiescence.
    await clock.advance(30)
    reads = rt.channel.activity.await_count
    await clock.advance(3600)
    assert rt.channel.activity.await_count == reads
    assert records.call_count == 40


@pytest.mark.asyncio
async def test_failed_external_status_confirmation_restarts_fallback_and_status_retry(
    traffic,
):
    rt, clock = traffic.rt, traffic.clock
    rt.monitor.reported_fields.add("peers")
    traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    await traffic.start()
    native_read = traffic.wire.read_attribute.side_effect
    traffic.wire.read_attribute.side_effect = ReflexError("native reads lost")
    rt.channel.status.side_effect = [
        ReflexError("confirmation failed"),
        dict(traffic.state),
    ]
    with pytest.raises(ReflexError, match="confirmation failed"):
        await rt.monitor.refresh(traffic.wire)
    await clock.settle()
    assert rt.channel.status.await_count == 2
    assert rt.channel.activity.await_count >= 2
    await clock.advance(30)
    assert rt.channel.activity.await_count >= 3
    rt.channel.status.side_effect = lambda _: dict(traffic.state)
    traffic.wire.read_attribute.side_effect = native_read
    await clock.advance(300)
    assert rt.monitor.reports_confirmed
    await clock.advance(30)
    reads = rt.channel.activity.await_count
    await clock.advance(600)
    assert rt.channel.activity.await_count == reads


@pytest.mark.asyncio
@pytest.mark.parametrize("ready,interval", [(0, 4), (1, 30)])
async def test_readiness_checks_can_run_before_the_peer_diagnostic_interval(
    traffic,
    ready,
    interval,
):
    traffic.rt.monitor.ready_reported = False
    traffic.state["ready"] = ready
    await traffic.start()
    await traffic.clock.advance(3600)
    expected = 1 + 3600 // interval
    assert traffic.wire.read_attribute.await_count == expected
    assert traffic.rt.channel.status.await_count == expected
    traffic.rt.channel.activity.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback_fails,retry", [(False, 300), (True, 60)])
async def test_status_worker_native_loss_preserves_cadence_and_failure_availability(
    traffic,
    fallback_fails,
    retry,
):
    rt, clock = traffic.rt, traffic.clock
    calls = []

    async def supplemental(_):
        calls.append(clock.now)
        if len(calls) == 2 and fallback_fails:
            raise ReflexError("both status transports failed")
        if len(calls) >= 3:
            await asyncio.Future()  # A duplicate request must not mask unavailability.
        return dict(traffic.state)

    rt.channel.status.side_effect = supplemental
    await traffic.start()
    traffic.wire.read_attribute.side_effect = ReflexError("native reads lost")
    await clock.advance(300)
    assert calls == [0, 300]
    assert (rt.status is None) is fallback_fails
    await clock.advance(retry - 1)
    assert calls == [0, 300]
    await clock.advance(1)
    assert calls == [0, 300, 300 + retry]


@pytest.mark.asyncio
async def test_native_loss_during_readiness_poll_does_not_repeat_status_immediately(
    traffic,
):
    rt, clock = traffic.rt, traffic.clock
    rt.monitor.reported_fields.add("peers")
    traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    rt.monitor.ready_reported = False
    await traffic.start()
    traffic.wire.read_attribute.side_effect = ReflexError("native reads lost")
    await clock.advance(30)
    # One initial read plus one failed read through the optional-field retries.
    assert traffic.wire.read_attribute.await_count == 4
    rt.channel.status.assert_awaited_once()
    await clock.advance(29)
    rt.channel.status.assert_awaited_once()
    await clock.advance(1)
    assert rt.channel.status.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("external_fails", [False, True])
async def test_external_confirmation_does_not_wake_a_status_refresh_already_queued(
    traffic,
    external_fails,
):
    rt, clock = traffic.rt, traffic.clock
    release = asyncio.Event()
    calls = []

    async def supplemental(_):
        calls.append(clock.now)
        if len(calls) == 2:
            await release.wait()
            if external_fails:
                raise ReflexError("external confirmation failed")
        elif len(calls) == 3:
            raise ReflexError("scheduled refresh failed")
        elif len(calls) >= 4:
            await asyncio.Future()  # A redundant read would mask stale availability.
        return dict(traffic.state)

    rt.channel.status.side_effect = supplemental
    await traffic.start()
    traffic.wire.read_attribute.side_effect = ReflexError("native reads lost")
    await clock.advance(295)
    external = asyncio.create_task(rt.monitor.refresh(traffic.wire))
    try:
        await clock.settle()
        assert calls == [0, 295]
        # The scheduled poll becomes due while the external read holds the lock.
        await clock.advance(5)
        release.set()
        if external_fails:
            with pytest.raises(ReflexError, match="external confirmation failed"):
                await external
        else:
            await external
        await clock.settle()
        assert calls == [0, 295, 300]
        assert rt.status is None
        await clock.advance(59)
        assert calls == [0, 295, 300]
        await clock.advance(1)
        assert calls == [0, 295, 300, 360]
    finally:
        external.cancel()
        await asyncio.gather(external, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["lifecycle", "readiness"])
async def test_wake_during_pending_refresh_still_retries_immediately(traffic, transition):
    rt, clock = traffic.rt, traffic.clock
    release = asyncio.Event()
    calls = []

    async def supplemental(_):
        calls.append(clock.now)
        if len(calls) == 2:
            await release.wait()
        return dict(traffic.state)

    rt.channel.status.side_effect = supplemental
    await traffic.start()
    await clock.advance(300)
    if transition == "lifecycle":
        rt.monitor.reset(True)
    else:
        traffic.state["ready"] = 0
        rt.monitor.readiness(EventType.ATTRIBUTE_UPDATED, 0)
    release.set()
    await clock.settle()
    assert calls == [0, 300, 300]
    assert rt.status is not None


@pytest.mark.asyncio
async def test_external_optional_confidence_loss_wakes_status_without_journal_polling(
    traffic,
):
    rt, clock = traffic.rt, traffic.clock
    rt.monitor.reported_fields.add("peers")
    traffic.node.node_data.attributes[native.PREFIX + "65531"].append(10)
    await traffic.start()
    assert rt.monitor.confirmed
    # The required reports remain reliable, but neither status transport returns
    # optional peer diagnostics. The sleeping worker must arm the 5-minute poll.
    traffic.node.node_data.attributes[native.PREFIX + "65531"].remove(10)
    rt.channel.status.side_effect = lambda _: {
        key: value for key, value in traffic.state.items() if key != "peers"
    }
    await rt.monitor.refresh(traffic.wire)
    await clock.settle()
    assert not rt.monitor.confirmed and rt.monitor.reports_confirmed
    assert traffic.wire.read_attribute.await_count == 3
    rt.channel.activity.assert_awaited_once()
    await clock.advance(299)
    assert traffic.wire.read_attribute.await_count == 3
    await clock.advance(1)
    assert traffic.wire.read_attribute.await_count == 4
    rt.channel.activity.assert_awaited_once()


@pytest.mark.asyncio
async def test_reports_received_during_status_timer_cancel_periodic_reads(traffic):
    rt, clock = traffic.rt, traffic.clock
    await traffic.start()
    assert traffic.wire.read_attribute.await_count == 1
    await clock.advance(299)
    # The optional report completes confidence while the fallback timer runs.
    rt.monitor.attribute(native.PEERS_PATH, EventType.ATTRIBUTE_UPDATED, 0x0202)
    assert rt.monitor.confirmed
    await clock.advance(3601)
    traffic.wire.read_attribute.assert_awaited_once()
    rt.channel.activity.assert_awaited_once()
    # A later readiness loss still wakes the worker out of its indefinite wait.
    traffic.state["ready"] = 0
    rt.monitor.readiness(EventType.ATTRIBUTE_UPDATED, 0)
    await clock.settle()
    assert traffic.wire.read_attribute.await_count == 2
    assert rt.monitor.ready_mask == 0
    await clock.advance(3600)
    assert traffic.wire.read_attribute.await_count == 2
    rt.channel.activity.assert_awaited_once()
