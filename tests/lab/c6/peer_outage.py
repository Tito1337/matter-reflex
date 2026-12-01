"""Exercise the real HA connectivity Repair with only the target unreachable."""

import json
import re
import subprocess
import time

from lab import PODMAN, eventually, podman

# Read the private token only inside the disposable HA container. Export only
# fixture state and matching issue IDs; never send the token through host logs.
PROBE = """
import json
from pathlib import Path
import requests
token, _, entry = json.loads(Path('/config/lab-observer').read_text())
headers = {'Authorization': 'Bearer ' + token}
states = requests.get('http://127.0.0.1:8123/api/states', headers=headers, timeout=10).json()
values = {s['entity_id']: s['state'] for s in states}
path = Path('/config/.storage/repairs.issue_registry')
issues = json.loads(path.read_text())['data']['issues'] if path.exists() else []
print(json.dumps({
    'synchronized': next((v for k, v in values.items() if k.startswith('binary_sensor.matter_reflex_') and k.endswith('_synchronized')), None),
    'connected': next((v for k, v in values.items() if k.startswith('binary_sensor.matter_reflex_') and k.endswith('_peers_connected')), None),
    'repair': any(i['domain'] == 'matter_reflex' and i['issue_id'] == entry + '.peers' for i in issues),
}))
"""


def verify_peer_outage(board, reflex, prefix):
    def state():
        return json.loads(podman("exec", prefix + "ha", "python", "-c", PROBE))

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
        time.sleep(5)
        assert not state()["repair"], "transient failure raised a premature Repair"
        print(
            "Target blocked: rules synchronized, peer connectivity off, no immediate Repair.",
            flush=True,
        )
        eventually(
            lambda: (
                state() == {"synchronized": "on", "connected": "off", "repair": True}
            ),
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
