"""Unload during a rule transfer and reopen the same persisted HA entry."""

import asyncio
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from homeassistant import loader
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import frame

from custom_components import matter_reflex
from custom_components.matter_reflex import runtime
from custom_components.matter_reflex.compiler import ActivityRule, Compilation
from custom_components.matter_reflex.const import CLUSTER, DOMAIN, VENDOR
from custom_components.matter_reflex.runtime import Runtime
from custom_components.matter_reflex.transport import JournalUnsupported
from custom_components.matter_reflex.wire import Rule, digest, encode


@pytest_asyncio.fixture
async def hass(tmp_path):
    (tmp_path / "custom_components").symlink_to(Path("custom_components").resolve())
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    frame.async_setup(hass)
    hass.state = CoreState.running
    try:
        yield hass
    finally:
        await hass.async_stop(force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "committed", [False, True], ids=["before-commit", "lost-reply"]
)
async def test_unload_during_transfer_and_reload(hass, monkeypatch, committed):
    integration = await loader.async_get_integration(hass, DOMAIN)
    subscriptions = set()

    def subscribe(listener, *args):
        key = (listener, *args)
        assert key not in subscriptions
        subscriptions.add(key)
        return lambda: subscriptions.remove(key)

    node = SimpleNamespace(
        node_id=31,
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
    client = SimpleNamespace(
        connection=SimpleNamespace(connected=True),
        server_info=Mock(),
        get_node=lambda _: node,
        get_nodes=lambda: [node],
        subscribe_events=subscribe,
    )
    matter = SimpleNamespace(async_on_state_change=subscribe)
    hass.config_entries = SimpleNamespace(
        async_get_entry=lambda _: matter,
        async_forward_entry_setups=AsyncMock(),
        async_unload_platforms=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(matter_reflex, "async_setup_entity_cleanup", Mock())
    monkeypatch.setattr(Runtime, "client", lambda self: client)
    monkeypatch.setattr(Runtime, "clear_issue", Mock())
    monkeypatch.setattr(runtime.ir, "async_get", lambda _: SimpleNamespace(issues={}))
    monkeypatch.setattr(
        runtime.native, "supports_lease_action", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(runtime.native, "renew", AsyncMock())
    monkeypatch.setattr(
        runtime.native, "read_activity", AsyncMock(side_effect=JournalUnsupported)
    )
    row = Rule(1, 21, 1, 1, 0, 15, 1, 1, direct=True)
    rules = {1: ActivityRule("automation.test", row, "light.test", "event.test")}
    image = encode([row])
    compilation = Compilation(image, {}, {}, rules)
    monkeypatch.setattr(runtime, "async_compile", AsyncMock(return_value=compilation))
    # Record ownership on the first live read, before sync can install a map.
    observe_image = Runtime.observe_image
    observed = {}

    def observe_first(self, installed_hash):
        observe_image(self, installed_hash)
        observed.setdefault(self, (self.activity.image_hash, self.activity.rules))

    monkeypatch.setattr(Runtime, "observe_image", observe_first)
    installed = encode([])
    transfers = []
    waiting = asyncio.Event()
    verified = asyncio.Event()

    async def write_frame(client, node_id, frame):
        nonlocal installed
        transfers.append(frame)
        if frame.startswith("C"):
            installed = image
        if not waiting.is_set() and frame.startswith("C" if committed else "D"):
            waiting.set()
            await asyncio.Future()  # Config-entry unload must cancel the write.

    async def status(self, client):
        return {
            "hash": digest(installed),
            "executions": 0,
            "active": False,
            "ready": int(installed == image),
        }

    notify = Runtime.notify

    def observe(self):
        notify(self)
        if self.rules_synchronized:
            verified.set()

    monkeypatch.setattr(runtime.native, "write_frame", write_frame)
    monkeypatch.setattr(Runtime, "read_status", status)
    monkeypatch.setattr(Runtime, "notify", observe)

    # Reopen twice so the final load also exercises an unchanged image.
    for attempt in range(3):
        entry = ConfigEntry(
            domain=DOMAIN,
            entry_id="test",
            title="Test",
            version=1,
            minor_version=1,
            subentries_data=[],
            source="user",
            unique_id="test",
            options={},
            discovery_keys=MappingProxyType({}),
            data={"matter_entry_id": "matter", "node_id": 31, "fabric": 2},
            state=ConfigEntryState.LOADED,
        )
        verified.clear()
        async with entry.setup_lock:
            assert await matter_reflex.async_setup_entry(hass, entry)
            rt = entry.runtime_data
            workers = set(entry._background_tasks)
            try:
                async with asyncio.timeout(5):
                    await (waiting if attempt == 0 else verified).wait()
                assert len(workers) == 4 and subscriptions
                if attempt == 0:
                    assert rt.sync_lock.locked() and not verified.is_set()
                else:
                    assert rt.rules_synchronized and rt.activity.rules == rules
                    assert rt.esp_handles(
                        "automation.test", {"entity_id": "event.test"}
                    )
                    if committed or attempt == 2:
                        assert observed[rt] == (digest(image), rules)
                    else:
                        assert observed[rt] == (None, {})
            finally:
                assert await entry.async_unload(hass, integration=integration)
        assert all(task.cancelled() for task in workers)
        assert not subscriptions and not rt.sync_lock.locked()
        rt.dirty.clear()
        hass.bus.async_fire(runtime.EVENT_AUTOMATION_RELOADED)
        hass.bus.async_fire(
            runtime.EVENT_STATE_CHANGED, {"entity_id": "automation.test"}
        )
        await hass.async_block_till_done()
        assert not rt.dirty.is_set()
    frames = list(runtime.native.frames(image))
    assert transfers == (frames if committed else frames[:2] + frames)
