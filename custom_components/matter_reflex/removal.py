"""Explicit, persistent retirement before removing a Reflex config entry."""

import asyncio

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .runtime import EMPTY_IMAGE_HASH

PREPARE_REMOVAL_TIMEOUT = 120
SERVICE_SCHEMA = vol.Schema({vol.Required("config_entry_id"): cv.string})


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
        entry = _loaded_entry(hass, call.data["config_entry_id"])
        rt = entry.runtime_data
        async with entry.setup_lock:
            # The entry may have unloaded while another action held the lock.
            if _loaded_entry(hass, entry.entry_id).runtime_data is not rt:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="entry_not_loaded",
                )
            try:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, "retiring": True}
                )
                # Require this attempt to establish a fresh permissions proof.
                rt.acl_synced = False
                rt.dirty.set()
                async with asyncio.timeout(PREPARE_REMOVAL_TIMEOUT):
                    await rt.sync()
                if (
                    not rt.rules_synchronized
                    or rt.target_hash != EMPTY_IMAGE_HASH
                    or rt.status is None
                    or rt.status.get("hash") != EMPTY_IMAGE_HASH
                    or rt.acls.records
                ):
                    raise HomeAssistantError(
                        "The empty rules image and removal of all managed "
                        "permissions have not been confirmed"
                    )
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
                hass, DOMAIN, service, handler, schema=SERVICE_SCHEMA
            )
