"""Maintain the HA lease independently of slow subscriptions and ACL operations."""

import asyncio
import logging
from datetime import UTC, datetime
from time import monotonic

from homeassistant.components.automation.const import EVENT_AUTOMATION_RELOADED
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import EVENT_DEVICE_REGISTRY_UPDATED
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers.label_registry import EVENT_LABEL_REGISTRY_UPDATED
from homeassistant.helpers.storage import Store

from . import native
from .acl import AclManager
from .activity import Activity
from .compiler import Compilation, async_compile, direct_mask
from .connectivity import PeerConnectivity
from .const import DOMAIN, HEARTBEAT_SECONDS
from .ownership import OwnershipImages, lease_for
from .status import RETRY_INTERVAL, StatusMonitor
from .transport import (
    CHANNEL_ERRORS,
    ESPHomeChannel,
    ReflexError,
    client_for,
    is_reflex,
    peer_counts,
)
from .wire import digest, encode

_LOGGER = logging.getLogger(__name__)
EMPTY_IMAGE_HASH = digest(encode([]))
# Native status uses at most three seconds; optional enrichment must leave room
# inside the monitor’s ten-second overall refresh deadline.
SUPPLEMENTAL_STATUS_TIMEOUT = 3


class Runtime:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.node = entry.data["node_id"]
        mode = entry.data.get("mode", "legacy" if "key" in entry.data else "matter")
        if mode == "matter":
            self.channel = None
        elif mode == "esphome":
            self.channel = ESPHomeChannel(
                hass, self.node, entry.data["fabric"], entry.data["esphome_entry_id"]
            )
        else:
            raise ConfigEntryError(
                "This rules transport is no longer supported. Add the encrypted "
                "ESPHome board, then reconfigure Matter Reflex to select it."
            )
        self.acls = AclManager(
            Store(
                hass,
                1,
                f"{DOMAIN}.{entry.entry_id}.acl",
                private=True,
                atomic_writes=True,
            ),
            self.node,
        )
        self.signal = f"{DOMAIN}_{entry.entry_id}"
        self.dirty = asyncio.Event()
        self.sync_lock = asyncio.Lock()

        self.dirty.set()
        self.status = None
        self.native_status_readable = False
        self.monitor = StatusMonitor(self)
        self.activity = Activity(self)
        self.lease = lease_for(hass, entry.entry_id)
        self.images = OwnershipImages(hass, entry)
        self.direct_mask = 0
        self.target_hash = None
        self.last_sync = None
        self.acl_synced = False
        self.synced_permissions = None
        self.connectivity = PeerConnectivity(self)

    @property
    def rules_synchronized(self) -> bool | None:
        """Return whether the device and ACLs match the compiled rules."""
        if self.status is None:
            return None
        return self.acl_synced and self.status["hash"] == self.target_hash

    @property
    def peers_connected(self) -> bool | None:
        counts = peer_counts(self.status)
        if counts is None or not self.rules_synchronized:
            return None
        return counts[0] == counts[1]

    def esp_handles(self, entity_id, trigger):
        installed = self.monitor.ready_hash
        if installed in ("", EMPTY_IMAGE_HASH):
            return False
        if (
            installed is not None
            and self.monitor.mask_known
            and self.monitor.ready_mask == 0
        ):
            return False
        if installed is None or self.activity.image_hash != installed:
            return None
        for bit, key in enumerate(sorted(self.activity.rules)):
            rule = self.activity.rules[key]
            if (
                rule.direct
                and rule.entity_id == entity_id
                and rule.matches_trigger(trigger)
            ):
                if self.monitor.ready_mask & (1 << bit):
                    return True
                if not self.monitor.mask_known:
                    return None
        return False

    def observe_image(self, installed):
        rules = self.images.maps.get(installed)
        if rules is not None:
            self.activity.configure(installed, rules)
        elif self.activity.image_hash != installed:
            self.activity.configure(None, {})

    def client(self):
        return client_for(
            self.hass, self.entry.data["matter_entry_id"], self.entry.data["fabric"]
        )

    def notify(self):
        self.connectivity.update()
        async_dispatcher_send(self.hass, self.signal)

    async def start(self):
        self.connectivity.stop()
        self.entry.async_on_unload(self.connectivity.stop)
        if self.hass.state is CoreState.running:
            self.lease.start()
        await self.images.load()
        for rules in self.images.maps.values():
            self.direct_mask |= direct_mask(rules)
        proof = self.images.last_ready
        if proof and proof["hash"] in self.images.maps:
            self.monitor.restored_ready = (proof["hash"], proof["ready"])
        await self.acls.load()
        for event in (
            EVENT_AUTOMATION_RELOADED,
            EVENT_ENTITY_REGISTRY_UPDATED,
            EVENT_DEVICE_REGISTRY_UPDATED,
            EVENT_LABEL_REGISTRY_UPDATED,
        ):
            self.entry.async_on_unload(self.hass.bus.async_listen(event, self._dirty))
        self.entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state)
        )
        self.monitor.start()
        for target in (
            self._lease_loop,
            self._status_loop,
            self._sync_loop,
            self.activity.run,
        ):
            self.entry.async_create_background_task(
                self.hass, self._maintain_task(target), target.__name__
            )

    async def _maintain_task(self, worker):
        """Reconnect after Matter cancels an in-flight command on disconnect."""
        while True:
            try:
                await worker()
                return
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # Config entry unloaded or HA is shutting down.
                _LOGGER.debug(
                    "Matter cancelled a pending request in %s", worker.__name__
                )
                if worker == self._status_loop:
                    self.status = None
                    self.notify()
                elif worker == self._sync_loop:
                    self.dirty.set()
                await asyncio.sleep(1)

    @callback
    def _dirty(self, event):
        self.dirty.set()

    @callback
    def _state(self, event):
        if event.data["entity_id"].startswith("automation."):
            before, after = event.data.get("old_state"), event.data.get("new_state")
            if before is None or after is None or before.state != after.state:
                self.dirty.set()

    def issue(self, key, detail, rule=False):
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.entry.entry_id + "." + key,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="rule" if rule else key,
            translation_placeholders={"detail": detail},
        )

    def clear_issue(self, key):
        ir.async_delete_issue(self.hass, DOMAIN, self.entry.entry_id + "." + key)

    async def _lease_loop(self):
        clear_repair = True
        verified = None
        use_action = False
        next_tick = None
        while True:
            started = monotonic()
            try:
                if self.hass.state is CoreState.running:
                    async with asyncio.timeout(4):
                        client = self.client()
                        node = client.get_node(self.node)
                        if not is_reflex(node):
                            raise ReflexError("Selected node has no Reflex endpoint")
                        # On an upgrade/reconnect, rediscover the transport. Old boards
                        # reject InstantAction, so a stale choice also fails visibly.
                        current = (
                            client,
                            node.node_data.attributes.get(native.SOFTWARE_VERSION_PATH),
                        )
                        if current != verified:
                            use_action = await native.supports_lease_action(
                                client, self.node
                            )
                            verified = current
                        started = monotonic()  # Discovery can delay dispatch.
                        await native.renew(client, self.node, use_action)
                        self.lease.renew()
                        if clear_repair:
                            self.clear_issue("lease")
                            clear_repair = False
            except native.LeaseUnsupported as err:
                self.issue("lease", str(err))
                clear_repair = True
                verified = None
                await asyncio.sleep(60)
                next_tick = None
                continue
            except (*CHANNEL_ERRORS, asyncio.CancelledError) as err:
                if (
                    isinstance(err, asyncio.CancelledError)
                    and asyncio.current_task().cancelling()
                ):
                    raise
                verified = None
                _LOGGER.debug("Lease unavailable: %s", type(err).__name__)
            # A suspended event loop can miss several slots. Resume once,
            # without replaying a backlog of renewals.
            if next_tick is None or started >= next_tick + HEARTBEAT_SECONDS:
                next_tick = started
            next_tick += HEARTBEAT_SECONDS
            await asyncio.sleep(max(0.0, next_tick - monotonic()))

    async def read_status(self, client):
        if client is not None:
            try:
                async with asyncio.timeout(3):
                    latest = await native.read_status(
                        client, self.node, include_ready=bool(self.direct_mask)
                    )
            except CHANNEL_ERRORS:
                self.native_status_readable = False
                if self.channel is None:
                    raise
            else:
                self.native_status_readable = True
                if self.channel is None or (
                    "peers" in latest and (not self.direct_mask or "ready" in latest)
                ):
                    return latest
                # Only optional enrichment gets the shorter deadline. If ESPHome
                # must supply direct readiness, retain the overall refresh budget.
                timeout = (
                    SUPPLEMENTAL_STATUS_TIMEOUT
                    if not self.direct_mask or "ready" in latest
                    else None
                )
                try:
                    async with asyncio.timeout(timeout):
                        return await self.channel.status(client)
                except CHANNEL_ERRORS:
                    return latest
        if self.channel is None:
            raise ReflexError("Matter Server is unavailable")
        return await self.channel.status(client)

    async def transfer(self, client, image):
        if self.channel is not None:
            await self.channel.send_rules(client, image)
            return
        for frame in native.frames(image):
            await native.write_frame(client, self.node, frame)

    async def _status_loop(self):
        await self.monitor.run()

    async def _sync_loop(self):
        while True:
            # Registry events give prompt updates. Periodic recompilation also
            # catches replaced nodes and recovers from a disconnected server.
            try:
                async with asyncio.timeout(60):
                    await self.dirty.wait()
            except TimeoutError:
                pass
            self.dirty.clear()
            if self.hass.state is not CoreState.running:
                self.dirty.set()
                await asyncio.sleep(2)
                continue
            if not self.monitor.online:
                # The monitor wakes synchronization when the board reconnects.
                continue
            try:
                # Leave room for ICD check-in, but recover from a stalled request.
                async with asyncio.timeout(120):
                    await self.sync()
            except Exception as err:
                self.acl_synced = False
                self.issue(
                    "sync",
                    str(err)
                    if isinstance(err, ReflexError)
                    else f"Synchronization failed ({type(err).__name__})",
                )
                _LOGGER.debug("Synchronization failed", exc_info=True)
                self.dirty.set()
                self.notify()
                # Retry after sleeping even when many registry changes arrive.
                await asyncio.sleep(RETRY_INTERVAL)
            else:
                self.notify()

    async def sync(self, *, force=False):
        # A removal request must wait for any in-flight image transfer.
        async with self.sync_lock:
            if force and self.acl_synced:
                self.acl_synced = False
                self.notify()
            await self._synchronize()

    async def _synchronize(self):
        if self.hass.state is not CoreState.running:
            return
        client = self.client()
        node = client.get_node(self.node)
        if not node.available:
            raise ReflexError("The Reflex node is offline")
        if not is_reflex(node):
            raise ReflexError("The selected Matter node has no Reflex endpoint")
        if self.entry.data.get("retiring"):
            compiled = Compilation(encode([]), {}, {})
        else:
            compiled = await async_compile(
                self.hass,
                self.entry.data["matter_entry_id"],
                self.node,
                self.entry.entry_id,
            )
        desired_mask = direct_mask(compiled.activity)
        watched_mask = desired_mask | direct_mask(self.activity.rules)
        if self.direct_mask != watched_mask:
            self.direct_mask = watched_mask
            self.monitor.wake.set()
        current = set()
        for rule, reason in compiled.issues.items():
            key = f"rule.{rule}"
            current.add(self.entry.entry_id + "." + key)
            self.issue(key, f"{rule}: {reason}", rule=True)
        registry = ir.async_get(self.hass)
        prefix = self.entry.entry_id + ".rule."
        for domain, key in list(registry.issues):
            if domain == DOMAIN and key.startswith(prefix) and key not in current:
                ir.async_delete_issue(self.hass, DOMAIN, key)
        expected = digest(compiled.image)
        previously_verified = (
            self.acl_synced
            and self.target_hash == expected
            and self.synced_permissions == compiled.permissions
            and self.rules_synchronized
        )
        self.target_hash = expected
        # A hash report can arrive before obsolete permissions are pruned.
        # The previous permission proof belongs only to its original image.
        if self.acl_synced and not previously_verified:
            self.acl_synced = False
            self.notify()
        # A periodic recompile only compares local state. Read back from the
        # peer when bootstrapping, changing rules/permissions or confirming a transfer.
        observed = self.status
        if not previously_verified or observed is None or observed["hash"] != expected:
            observed = await self.monitor.refresh(client)
        await self.images.prepare(expected, compiled.activity, observed["hash"])
        self.observe_image(self.monitor.ready_hash)
        if (
            desired_mask
            and "ready" not in observed
            and (observed["hash"] != expected or not self.monitor.mask_known)
        ):
            raise ReflexError(
                "Direct reflexes require a readable ESP source readiness mask. Check the ESP firmware and rules transport."
            )
        if (
            previously_verified
            and observed["hash"] == expected
            # Recheck the local inventory for returning peers during retirement.
            and not (self.entry.data.get("retiring") and self.acls.records)
            and self.last_sync
            and (datetime.now(UTC) - self.last_sync).total_seconds() < 3600
        ):
            return
        await self.acls.reconcile(client, compiled.permissions, prune=False)
        if observed["hash"] != self.target_hash:
            await self.transfer(client, compiled.image)
            observed = await self.monitor.refresh(client)
        if observed["hash"] != self.target_hash:
            raise ReflexError("Device did not commit the expected rule hash")
        self.activity.configure(expected, compiled.activity)
        self.direct_mask = desired_mask
        # Only remove obsolete permissions once the device confirms the rules.
        await self.acls.reconcile(client, compiled.permissions, prune=True)
        self.last_sync = datetime.now(UTC)
        self.synced_permissions = compiled.permissions
        self.acl_synced = True
        self.clear_issue("sync")
