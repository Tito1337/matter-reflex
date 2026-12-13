"""Recover ACL intent from real HA storage without claiming user grants."""

import asyncio
import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.matter_reflex.acl import ACL, AclManager
from custom_components.matter_reflex.transport import ReflexError

NODE = 15
SUBJECT = 0x100000000000011
KEY = "matter_reflex.recovery.acl"
ADMIN = {"1": 5, "2": 2, "3": [112233], "4": None, "254": 2}
# This exact-subject user grant must never become managed during recovery.
USER = {
    "1": 1,
    "2": 2,
    "3": [SUBJECT],
    "4": [{"0": 59, "1": 4, "2": None}],
    "254": 2,
}
WANTED = {NODE: {(1, 6, 3), (4, 59, 1)}}


CRASH = 71


class Peer:
    def __init__(self):
        self.rows = copy.deepcopy([ADMIN, USER])
        self.server_info = SimpleNamespace(schema_version=14)
        self.writes = 0

    def get_nodes(self):
        return [SimpleNamespace(node_id=NODE)]

    async def read(self, node, attribute_paths, fabric_filtered):
        assert node == NODE and fabric_filtered
        assert set(attribute_paths) == {ACL, "0/62/5", "0/31/3", "0/31/4"}
        return SimpleNamespace(
            attributes={
                ACL: copy.deepcopy(self.rows),
                "0/62/5": 2,
                "0/31/3": 3,
                "0/31/4": 5,
            }
        )

    async def write_attribute(self, node, path, value):
        assert node == NODE and path == ACL
        self.writes += 1
        self.rows = copy.deepcopy(value)
        return [{"Status": 0}]


async def manager(directory):
    """Each restart gets a new HA instance as well as a new Store and manager."""
    hass = HomeAssistant(str(directory))
    store = Store(hass, 1, KEY, private=True, atomic_writes=True)
    acl = AclManager(store, SUBJECT)
    await acl.load()
    return hass, acl


def persisted(directory):
    return json.loads((directory / ".storage" / KEY).read_text(encoding="utf-8"))[
        "data"
    ]


def crash_writer(directory, committed):
    """Stop the writer without unwinding HA tasks or flushing at shutdown."""

    async def write():
        hass, acl = await manager(directory)
        peer = Peer()

        def crash():
            # Only the simulated device state crosses the process boundary.
            # The journal must be durable through HA's own Store.
            (directory / "device.json").write_text(
                json.dumps(peer.rows), encoding="utf-8"
            )
            os._exit(CRASH)

        if committed:
            save = acl.store.async_save

            async def fail_final_save(value):
                if peer.writes:
                    assert "pending" not in value[str(NODE)]
                    crash()
                await save(value)

            acl.store.async_save = fail_final_save
        else:

            async def fail_before_write(node, path, value):
                assert node == NODE and path == ACL
                crash()

            peer.write_attribute = fail_before_write
        await acl.reconcile(peer, WANTED, True)
        await hass.async_stop(force=True)
        raise AssertionError("Expected the writer to be interrupted")

    asyncio.run(write())


@pytest.fixture(params=[False, True], ids=["before-write", "before-final-save"])
def interrupted_peer(tmp_path, request):
    committed = request.param
    # Load by filename so this also works with pytest --import-mode=importlib.
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import runpy, sys; from pathlib import Path; "
                "runpy.run_path(sys.argv[1])['crash_writer'](Path(sys.argv[2]), sys.argv[3] == '1')"
            ),
            str(Path(__file__).resolve()),
            str(tmp_path),
            str(int(committed)),
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert process.returncode == CRASH, process.stderr
    peer = Peer()
    peer.rows = json.loads((tmp_path / "device.json").read_text(encoding="utf-8"))
    state = persisted(tmp_path)[str(NODE)]
    assert state["owned"] == []
    pending = state["pending"]
    assert pending["before"] == [ADMIN, USER]
    assert pending["after"][:2] == [ADMIN, USER] and len(pending["after"]) == 3
    assert peer.rows == pending["after" if committed else "before"]
    return peer, committed


@pytest.mark.asyncio
async def test_permission_restart_converges(tmp_path, interrupted_peer):
    peer, committed = interrupted_peer
    writes = 0 if committed else 1
    hass, recovered = await manager(tmp_path)
    try:
        await recovered.reconcile(peer, WANTED, True)
        assert peer.writes == writes
        assert peer.rows[:2] == [ADMIN, USER]
        assert len(peer.rows) == 3
        managed = copy.deepcopy(peer.rows[2])
        assert managed["4"] == [{"0": 6, "1": 1, "2": None}]
        assert recovered.records == {str(NODE): {"owned": [managed]}}
        assert persisted(tmp_path) == recovered.records
        # Repeated reconcile must neither duplicate nor rewrite the grant.
        await recovered.reconcile(peer, WANTED, True)
        assert peer.writes == writes
        await recovered.reconcile(peer, {}, True)
        assert peer.rows == [ADMIN, USER]
        assert peer.writes == writes + 1
        assert persisted(tmp_path) == {}
    finally:
        await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_permission_restart_refuses_external_edit(tmp_path, interrupted_peer):
    peer, _ = interrupted_peer
    journal = persisted(tmp_path)
    # An administrator changes a grant after the interrupted operation. Neither
    # before nor after now matches, so recovery must retain evidence and stop.
    peer.rows[1]["4"].append({"0": 59, "1": 5, "2": None})
    edited = copy.deepcopy(peer.rows)
    writes = peer.writes
    journal_path = tmp_path / ".storage" / KEY
    durable_bytes = journal_path.read_bytes()
    for _ in range(2):
        restarted_hass, restarted = await manager(tmp_path)
        try:
            with pytest.raises(
                ReflexError, match="ACL changed during interrupted write"
            ):
                await restarted.reconcile(peer, WANTED, True)
            assert restarted.records == journal
            assert peer.rows == edited and peer.writes == writes
            assert journal_path.read_bytes() == durable_bytes
            assert persisted(tmp_path) == journal
        finally:
            await restarted_hass.async_stop(force=True)
