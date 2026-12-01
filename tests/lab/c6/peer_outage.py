"""Exercise the real HA connectivity Repair with only the target unreachable."""

import json
import re
import subprocess
from datetime import datetime

from lab import PODMAN, eventually, podman

# Read the private token only inside the disposable HA container. Export only
# fixture state and matching issue IDs; never send the token through host logs.
PROBE = """
import asyncio
import json
from pathlib import Path
import aiohttp

token, _, entry = json.loads(Path('/config/lab-observer').read_text())

async def inspect():
    async with aiohttp.ClientSession() as session:
        async with session.ws_connect('http://127.0.0.1:8123/api/websocket') as ws:
            assert (await ws.receive_json())['type'] == 'auth_required'
            await ws.send_json({'type': 'auth', 'access_token': token})
            assert (await ws.receive_json())['type'] == 'auth_ok'
            await ws.send_json({'id': 1, 'type': 'get_states'})
            states = await ws.receive_json()
            assert states['success']
            await ws.send_json({'id': 2, 'type': 'repairs/list_issues'})
            issues = await ws.receive_json()
            assert issues['success']
    values = {s['entity_id']: s for s in states['result']}
    synchronized = next((s for k, s in values.items() if k.startswith('binary_sensor.matter_reflex_') and k.endswith('_synchronized')), None)
    connected = next((s for k, s in values.items() if k.startswith('binary_sensor.matter_reflex_') and k.endswith('_peers_connected')), None)
    issue = next((i for i in issues['result']['issues'] if i['domain'] == 'matter_reflex' and i['issue_id'] == entry + '.peers'), None)
    print(json.dumps({
        'synchronized': synchronized['state'] if synchronized else None,
        'connected': connected['state'] if connected else None,
        'repair': issue is not None,
        'connected_since': connected['last_changed'] if connected else None,
        'repair_created': issue['created'] if issue else None,
    }))

asyncio.run(inspect())
"""


def check_repair_grace(missing_since, repair_created):
    # Both timestamps come from HA, so neither container startup nor issue-registry
    # disk-save latency can make a premature Repair appear to pass. Allow five
    # seconds for the entity state to follow the grace timer's initial observation.
    elapsed = (
        datetime.fromisoformat(repair_created) - datetime.fromisoformat(missing_since)
    ).total_seconds()
    assert elapsed >= 115, (
        f"Repair appeared after only {elapsed:.1f}s (expected 120s grace)"
    )
    return elapsed


def verify_peer_outage(board, reflex, prefix):
    latest = {}

    def state():
        observed = json.loads(podman("exec", prefix + "ha", "python", "-c", PROBE))
        if observed != latest:
            print("Peer outage observation:", observed, flush=True)
        latest.update(observed)
        return {key: latest[key] for key in ("synchronized", "connected", "repair")}

    eventually(
        lambda: state() == {"synchronized": "on", "connected": "on", "repair": False},
        "healthy peer connectivity without Repairs",
    )
    pid = podman("inspect", "--format", "{{.State.Pid}}", prefix + "tap")
    nft = [*PODMAN, "unshare", "nsenter", f"--net=/proc/{int(pid)}/ns/net", "nft"]
    # The controller and targets share this disposable namespace. Only packets
    # arriving from the emulated Thread link to the target port are dropped.
    rules = """table ip6 reflex_peer_outage {
        chain input {
            type filter hook input priority 0; policy accept;
            iifname "tap0" udp dport 5571 counter drop
        }
    }"""
    board.power_off()
    log = board.run / "board.log"
    offset = log.stat().st_size
    subprocess.run([*nft, "-f", "-"], input=rules, text=True, check=True)
    try:
        board.power_on()
        eventually(
            lambda: (
                state() == {"synchronized": "on", "connected": "off", "repair": False}
            ),
            "synchronized rules and missing target, initially without a Repair",
            timeout=100,
        )
        print(
            "Target blocked: rules synchronized, peer connectivity off, no immediate Repair.",
            flush=True,
        )

        def repair_after_grace():
            observed = state()
            if not observed["repair"]:
                return False
            if observed["connected"] == "off":
                check_repair_grace(latest["connected_since"], latest["repair_created"])
            return observed == {
                "synchronized": "on",
                "connected": "off",
                "repair": True,
            }

        eventually(
            repair_after_grace,
            "delayed connectivity Repair while rules remain synchronized",
            timeout=160,
        )
        trace = log.read_bytes()[offset:]
        senders = {
            m.group(1)
            for m in re.finditer(rb"Msg RX from (\S+)[^\n]*IM:SubscribeResponse", trace)
        }
        assert len(senders) == 1, senders
        filtered = subprocess.check_output(
            [*nft, "list", "table", "ip6", "reflex_peer_outage"], text=True
        )
        assert re.search(r"counter packets [1-9]\d*", filtered)
        print(
            "Verified persistent target failure raises a Repair with the input still subscribed.",
            flush=True,
        )
    finally:
        subprocess.run(
            [*nft, "delete", "table", "ip6", "reflex_peer_outage"], check=True
        )
    eventually(
        lambda: state() == {"synchronized": "on", "connected": "on", "repair": False},
        "target subscription recovery and automatic Repair cleanup",
        timeout=120,
    )
    print(
        "Target recovered: peer connectivity on and Repair cleared automatically.",
        flush=True,
    )
