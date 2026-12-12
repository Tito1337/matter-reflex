"""Retirement is durable and only succeeds with device and permission proof."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.matter_reflex import removal
from custom_components.matter_reflex.const import DOMAIN
from custom_components.matter_reflex.runtime import EMPTY_IMAGE_HASH


class RemovalRuntime:
    def __init__(self):
        self.dirty = asyncio.Event()
        self.acl_synced = False
        self.target_hash = None
        self.status = None
        self.acls = SimpleNamespace(records={})
        self.node = 31
        self.client = Mock(
            return_value=SimpleNamespace(
                get_nodes=lambda: [SimpleNamespace(node_id=31)]
            )
        )
        self.sync = AsyncMock()
        self.notify = Mock()

    @property
    def rules_synchronized(self):
        return (
            self.acl_synced
            and self.status is not None
            and self.status["hash"] == self.target_hash
        )

    def confirm_empty(self, *, force=False):
        self.acl_synced = True
        self.target_hash = EMPTY_IMAGE_HASH
        self.status = {"hash": EMPTY_IMAGE_HASH}


@pytest.fixture
def services(monkeypatch):
    handlers = {}
    rt = RemovalRuntime()
    entry = SimpleNamespace(
        entry_id="reflex",
        setup_lock=asyncio.Lock(),
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        runtime_data=rt,
        data={"node_id": 31, "matter_entry_id": "matter"},
    )

    def update(selected, *, data):
        selected.data = data

    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry=Mock(return_value=entry),
            async_update_entry=Mock(side_effect=update),
        ),
        services=SimpleNamespace(
            has_service=lambda domain, service: service in handlers
        ),
    )

    def register(_hass, domain, name, handler, *, schema):
        assert _hass is hass and domain == DOMAIN
        assert schema({"config_entry_id": "reflex"}) == {"config_entry_id": "reflex"}
        handlers[name] = handler

    admin_register = Mock(side_effect=register)
    monkeypatch.setattr(removal, "async_register_admin_service", admin_register)
    removal.async_setup_removal_services(hass)
    return SimpleNamespace(
        hass=hass,
        entry=entry,
        rt=rt,
        handlers=handlers,
        admin_register=admin_register,
        call=SimpleNamespace(data={"config_entry_id": "reflex"}),
    )


def test_admin_actions_are_registered_once(services):
    ctx = services
    removal.async_setup_removal_services(ctx.hass)
    assert set(ctx.handlers) == {"prepare_removal", "resume"}
    assert ctx.admin_register.call_count == 2


@pytest.mark.asyncio
async def test_retirement_is_persisted_before_cleanup_and_repeated_safely(services):
    ctx = services

    async def sync(*, force):
        assert force
        assert ctx.entry.data == {
            "node_id": 31,
            "matter_entry_id": "matter",
            "retiring": True,
        }
        ctx.rt.confirm_empty()

    ctx.rt.sync.side_effect = sync
    await ctx.handlers["prepare_removal"](ctx.call)
    await ctx.handlers["prepare_removal"](ctx.call)
    assert ctx.rt.sync.await_count == 2
    assert ctx.rt.rules_synchronized
    assert ctx.rt.notify.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["offline", "timeout", "unconfirmed", "hash", "acl"]
)
async def test_failure_retains_retirement_and_wakes_retry(
    services, monkeypatch, failure
):
    ctx = services

    async def sync(*, force):
        assert force
        if failure == "offline":
            raise HomeAssistantError("offline peer")
        if failure == "timeout":
            await asyncio.Future()
        if failure != "unconfirmed":
            ctx.rt.confirm_empty()
        if failure == "hash":
            ctx.rt.target_hash = ctx.rt.status["hash"] = "a" * 64
        if failure == "acl":
            ctx.rt.acls.records = {"99": {"owned": [{}]}}

    monkeypatch.setattr(removal, "PREPARE_REMOVAL_TIMEOUT", 0.01)
    ctx.rt.sync.side_effect = sync
    with pytest.raises(HomeAssistantError) as error:
        await ctx.handlers["prepare_removal"](ctx.call)
    expected = {"acl": "removed_peers", "timeout": "removal_timeout"}
    assert error.value.translation_key == expected.get(failure, "removal_failed")
    assert ctx.entry.data["retiring"] is True
    assert not ctx.rt.acl_synced and ctx.rt.dirty.is_set()
    ctx.rt.notify.assert_called_once()


@pytest.mark.asyncio
async def test_cancellation_keeps_retirement_durable(services):
    ctx = services
    entered = asyncio.Event()

    async def sync(*, force):
        assert force
        entered.set()
        await asyncio.Future()

    ctx.rt.sync.side_effect = sync
    task = asyncio.create_task(ctx.handlers["prepare_removal"](ctx.call))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.entry.data["retiring"] is True and ctx.rt.dirty.is_set()
    ctx.rt.notify.assert_called_once()
    assert not ctx.entry.setup_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing", "domain", "unloaded", "runtime"])
async def test_actions_reject_entries_without_a_loaded_reflex_runtime(
    services, invalid
):
    ctx = services
    if invalid == "missing":
        ctx.hass.config_entries.async_get_entry.return_value = None
    elif invalid == "domain":
        ctx.entry.domain = "matter"
    elif invalid == "unloaded":
        ctx.entry.state = ConfigEntryState.NOT_LOADED
    else:
        ctx.entry.runtime_data = None
    for action in ctx.handlers.values():
        with pytest.raises(ServiceValidationError):
            await action(ctx.call)
    ctx.rt.sync.assert_not_awaited()
    ctx.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.asyncio
async def test_resume_waits_for_cleanup_then_reenables_compilation(services):
    ctx = services
    entered, finish = asyncio.Event(), asyncio.Event()

    async def sync(*, force):
        assert force
        entered.set()
        await finish.wait()
        ctx.rt.confirm_empty()

    ctx.rt.sync.side_effect = sync
    retiring = asyncio.create_task(ctx.handlers["prepare_removal"](ctx.call))
    await entered.wait()
    resuming = asyncio.create_task(ctx.handlers["resume"](ctx.call))
    await asyncio.sleep(0)
    assert ctx.entry.data["retiring"] is True
    assert not resuming.done()
    finish.set()
    await retiring
    await resuming
    assert ctx.entry.data == {
        "node_id": 31,
        "matter_entry_id": "matter",
        "retiring": False,
    }
    assert not ctx.rt.acl_synced and ctx.rt.dirty.is_set()
    assert ctx.rt.notify.call_count == 2


@pytest.mark.asyncio
async def test_real_ha_service_registry_requires_admin(tmp_path, services, monkeypatch):
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.exceptions import Unauthorized

    from custom_components.matter_reflex import async_setup

    monkeypatch.undo()
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = services.hass.config_entries
    hass.auth = SimpleNamespace(
        async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=False))
    )
    services.rt.sync.side_effect = services.rt.confirm_empty
    assert await async_setup(hass, {})
    for name in ("prepare_removal", "resume"):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                name,
                services.call.data,
                blocking=True,
                context=Context(user_id="guest"),
            )
    hass.config_entries.async_update_entry.assert_not_called()
    hass.auth.async_get_user.return_value.is_admin = True
    for name in ("prepare_removal", "resume"):
        await hass.services.async_call(
            DOMAIN,
            name,
            services.call.data,
            blocking=True,
            context=Context(user_id="admin"),
        )
        assert services.entry.data["retiring"] == (name == "prepare_removal")


@pytest.mark.asyncio
async def test_removed_peers_require_exact_acknowledgement(services, caplog):
    ctx = services
    ctx.rt.sync.side_effect = ctx.rt.confirm_empty
    records = {"99": {"owned": [{}]}, "9007199254740993": {"pending": {}}}
    ctx.rt.acls.records = records.copy()
    prepare = ctx.handlers["prepare_removal"]
    ctx.call.data[removal.ACK] = "99,9007199254740993"
    with pytest.raises(ServiceValidationError):
        await prepare(ctx.call)
    ctx.rt.sync.assert_not_awaited()

    del ctx.call.data[removal.ACK]
    with pytest.raises(ServiceValidationError) as err:
        await prepare(ctx.call)
    assert err.value.translation_placeholders["nodes"] == "99, 9007199254740993"
    for ids in ("99", "99,100", "99,99", "99,9007199254740992", "*", "invalid"):
        ctx.call.data[removal.ACK] = ids
        with pytest.raises(ServiceValidationError):
            await prepare(ctx.call)
    ctx.call.data[removal.ACK] = "9007199254740993, 99"
    ctx.rt.client.return_value.get_nodes = lambda: [
        SimpleNamespace(node_id=31),
        SimpleNamespace(node_id=99),
    ]
    with pytest.raises(ServiceValidationError) as err:
        await prepare(ctx.call)
    assert err.value.translation_key == "commissioned_peer"
    ctx.rt.client.return_value.get_nodes = list
    with pytest.raises(HomeAssistantError):
        await prepare(ctx.call)
    ctx.rt.client.return_value.get_nodes = lambda: [SimpleNamespace(node_id=31)]
    await prepare(ctx.call)
    assert "unverified permission cleanup" in caplog.text
    assert ctx.rt.acls.records == records
    assert ctx.entry.data["retiring"] and removal.ACK not in ctx.entry.data
    del ctx.call.data[removal.ACK]
    with pytest.raises(ServiceValidationError):
        await prepare(ctx.call)
