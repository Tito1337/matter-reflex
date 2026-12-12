"""Explicit, persistent retirement before removing a Reflex config entry."""

import asyncio
import logging
import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .runtime import EMPTY_IMAGE_HASH

PREPARE_REMOVAL_TIMEOUT = 120
_LOGGER = logging.getLogger(__name__)
ACK = "acknowledge_removed_peers"
SERVICE_SCHEMA = vol.Schema({vol.Required("config_entry_id"): cv.string})
PREPARE_SCHEMA = SERVICE_SCHEMA.extend({vol.Optional(ACK): str})


def _acknowledged(data):
    """Keep 64-bit node IDs as decimal text throughout the UI round trip."""
    if ACK not in data:
        return set()
    ids = [part.strip() for part in data[ACK].split(",")]
    if len(set(ids)) != len(ids) or any(
        not re.fullmatch(r"[1-9][0-9]{0,19}", node) for node in ids
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="invalid_acknowledgement"
        )
    return set(ids)


def _check_residuals(rt, acknowledged):
    # Never erase the journal. If the device returns before deletion, normal
    # reconciliation can still verify and revoke the original managed grant.
    remaining = set(rt.acls.records)
    if remaining:
        commissioned = {str(node.node_id) for node in rt.client().get_nodes()}
        if str(rt.node) not in commissioned:
            raise HomeAssistantError("Cannot verify the Matter fabric inventory")
        if remaining & commissioned:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="commissioned_peer"
            )
        if acknowledged != remaining:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="removed_peers",
                translation_placeholders={
                    "nodes": ", ".join(sorted(remaining, key=int))
                },
            )
        _LOGGER.warning(
            "Administrator accepted unverified permission cleanup for %d removed "
            "Matter peers. Their grants may still exist",
            len(remaining),
        )


def _loaded_entry(hass, entry_id):
    entry = hass.config_entries.async_get_entry(entry_id)
    if (
        entry is None
        or entry.domain != DOMAIN
        or entry.state is not ConfigEntryState.LOADED
        or getattr(entry, "runtime_data", None) is None
    ):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="entry_not_loaded",
        )
    return entry


def async_setup_removal_services(hass):
    """Register administrator actions once for all Reflex config entries."""

    async def prepare_removal(call):
        acknowledged = _acknowledged(call.data)
        entry = _loaded_entry(hass, call.data["config_entry_id"])
        rt = entry.runtime_data
        async with entry.setup_lock:
            # The entry may have unloaded while another action held the lock.
            if _loaded_entry(hass, entry.entry_id).runtime_data is not rt:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="entry_not_loaded",
                )
            if acknowledged and not entry.data.get("retiring"):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_acknowledgement"
                )
            try:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "retiring": True}
                )
                # Require this attempt to establish a fresh permissions proof.
                async with asyncio.timeout(PREPARE_REMOVAL_TIMEOUT):
                    await rt.sync(force=True)
                if (
                    not rt.rules_synchronized
                    or rt.target_hash != EMPTY_IMAGE_HASH
                    or rt.status is None
                    or rt.status.get("hash") != EMPTY_IMAGE_HASH
                ):
                    raise HomeAssistantError(
                        "The empty rules image and removal of all managed "
                        "permissions have not been confirmed"
                    )
                _check_residuals(rt, acknowledged)
            except ServiceValidationError:
                rt.acl_synced = False
                raise
            except TimeoutError as err:
                rt.acl_synced = False
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="removal_timeout"
                ) from err
            except Exception as err:
                rt.acl_synced = False
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="removal_failed",
                    translation_placeholders={"error": str(err) or type(err).__name__},
                ) from err
            finally:
                # Retry failed retirement in the background without reinstalling
                # automations. Cancellation must retain the durable flag too.
                rt.dirty.set()
                rt.notify()

    async def resume(call):
        entry = _loaded_entry(hass, call.data["config_entry_id"])
        rt = entry.runtime_data
        async with entry.setup_lock:
            if _loaded_entry(hass, entry.entry_id).runtime_data is not rt:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="entry_not_loaded",
                )
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "retiring": False}
            )
            rt.acl_synced = False
            rt.dirty.set()
            rt.notify()

    for service, handler in (("prepare_removal", prepare_removal), ("resume", resume)):
        if not hass.services.has_service(DOMAIN, service):
            async_register_admin_service(
                hass,
                DOMAIN,
                service,
                handler,
                schema=PREPARE_SCHEMA
                if service == "prepare_removal"
                else SERVICE_SCHEMA,
            )
