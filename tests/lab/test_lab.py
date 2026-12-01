"""Regression tests for target evidence and recovery of the dedicated controller."""

from types import SimpleNamespace

import lab
import pytest


def test_cold_boot_milestones_count_route_warnings_and_distinct_peers():
    from c6 import boot_milestones

    lines = [
        b"I(157) chip: Returned from app_main()",
        b"W (201) OPENTHREAD: Failed to find valid route for: peer",
        b"I (310) chip: Msg RX from 1:1 [X] (IM:SubscribeResponse)",
        b"I (320) chip: Msg RX from 1:1 [X] (IM:SubscribeResponse)",
    ]
    assert boot_milestones(lines) == {"app_main_return": 157, "route_drops": 1}
    lines.append(b"I (450) chip: Msg RX from 1:2 [X] (IM:SubscribeResponse)")
    assert boot_milestones(lines)["both_subscribe_responses"] == 450


@pytest.mark.parametrize(
    "failure", ["extra", "wrong_sender", "wrong_tilt", "late_duplicate"]
)
def test_reject_incorrect_target_receipts(monkeypatch, failure):
    commands = []

    def fixture(peer, action):
        if action == "double":
            commands.append(
                {"command": "on", "sender": "43" if failure == "wrong_sender" else "42"}
            )
            if failure == "extra":
                commands.append(commands[-1])
        elif action == "long":
            commands.append(
                {
                    "command": "tilt",
                    "value": 7500 if failure == "wrong_tilt" else 2500,
                    "sender": "42",
                }
            )
        elif action == "snapshot":
            return {"commands": list(commands), "on": True, "tilt": 2500}

    def settle(_):
        if failure == "late_duplicate":
            commands.append(commands[-1])

    monkeypatch.setattr(lab.time, "sleep", settle)
    with pytest.raises(RuntimeError):
        lab.phase("42", 1, peer_call=fixture)


@pytest.mark.parametrize("failure", [None, "before", "outage", "interrupt"])
def test_outage_restores_server(monkeypatch, failure):
    running = True
    operations = []

    def podman(command, *args):
        nonlocal running
        if command == "inspect":
            return str(running).lower()
        operations.append(command)
        running = command == "start"

    class HAState:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self):
            return self.content

    def urlopen(req, timeout):
        response = HAState()
        state = (
            "unavailable"
            if not running
            else ("on" if req.full_url.endswith("synced") else "off")
        )
        response.content = lab.json.dumps({"state": state}).encode()
        return response

    def phase(sender, settle, **kwargs):
        origin = sender or "10"
        operations.append(origin)
        if failure == "before" and len(operations) == 1:
            raise RuntimeError("preflight")
        if not running and failure == "outage":
            raise RuntimeError("direct command failed")
        if not running and failure == "interrupt":
            raise KeyboardInterrupt
        return origin

    monkeypatch.setenv("HA_TOKEN", "local-test")
    monkeypatch.setattr(lab, "podman", podman)
    monkeypatch.setattr(lab, "urlopen", urlopen)
    monkeypatch.setattr(
        lab,
        "call",
        lambda *args: {
            "fabrics": 1,
            "subscribers": [{"node": "10", "id": "1"}, {"node": "42", "id": "2"}],
        },
    )
    monkeypatch.setattr(lab, "phase", phase)
    monkeypatch.setattr(lab.time, "sleep", lambda seconds: None)
    args = SimpleNamespace(
        reflex_node="42",
        controller_node=None,
        ha_url="http://lab",
        synced_entity="synced",
        active_entity="active",
        server="test-server",
        settle=4,
    )
    if failure is None:
        lab.run(args)
        assert operations == ["10", "stop", "42", "start", "10"]
    else:
        with pytest.raises(
            KeyboardInterrupt if failure == "interrupt" else RuntimeError
        ):
            lab.run(args)
        assert operations == (
            ["10"] if failure == "before" else ["10", "stop", "42", "start"]
        )
    assert running


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("sender", "After contact"),
        ("fade", "After occupancy"),
        ("silent", "contact should have stayed quiet"),
        ("state", "contact command and resulting actuator state"),
        ("same-side", "without a new crossing"),
        ("baseline", "during sensor rearm"),
    ],
)
def test_sensor_phase_rejects_incorrect_evidence(monkeypatch, fault, message):
    from ha_smoke import sensor_phase
    from sensor_cases import SENSOR_CASES

    cases = {case.sensor: case for case in SENSOR_CASES}
    commands = []
    state = {"plug": False, "on": False, "level": 1, "lift": 0}

    def fixture(peer, command):
        if command == "snapshot":
            return {"commands": []}
        if command == "sensor-snapshot":
            return {"commands": commands.copy(), **state}
        name = command.removeprefix("sensor ")
        if name in cases:
            case = cases[name]
            receipt = {**case.receipt, "sender": "42"}
            if fault == "sender":
                receipt["sender"] = "99"
            if fault == "fade" and name == "occupancy":
                receipt["transition"] = 0
            commands.append(receipt)
            if fault != "state":
                state.update(case.state_change)
        elif name == fault:
            commands.append(commands[-1])

    def check_now(check, description, *args, timeout):
        if not check(*args):
            raise RuntimeError(description)

    monkeypatch.setattr(lab, "eventually", check_now)
    with pytest.raises(RuntimeError, match=message):
        sender = {name: None for name in cases} if fault == "silent" else "42"
        sensor_phase(sender, fixture, settle=0)


@pytest.mark.parametrize(
    ("mode", "healthy", "server_down", "esp_down"),
    [
        ("direct", ["esp"] * 7, ["esp"] * 7, ["ha"] * 7),
        ("fallback", ["ha"] * 7, ["esp"] * 7, ["ha"] * 7),
        (
            "advanced",
            ["esp", "esp", "ha", "esp", "ha", "none", "none"],
            ["esp", "esp", "esp", "esp", "none", "none", "esp"],
            ["ha", "ha", "ha", "none", "ha", "ha", "none"],
        ),
    ],
)
def test_expected_actuator_senders(mode, healthy, server_down, esp_down):
    from modes import executor
    from sensor_cases import SENSOR_CASES

    rules = ["multi_press_2", "long_press", *(case.sensor for case in SENSOR_CASES)]
    for offline, expected in ((None, healthy), ("ha", server_down), ("esp", esp_down)):
        assert [executor(mode, rule, offline) for rule in rules] == expected


@pytest.mark.parametrize("elapsed", [0, 5, 10, 110, 114])
def test_peer_repair_before_grace_is_rejected(elapsed):
    from datetime import UTC, datetime, timedelta

    from c6.peer_outage import check_repair_grace

    start = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(AssertionError, match="expected 120s grace"):
        check_repair_grace(
            start.isoformat(), (start + timedelta(seconds=elapsed)).isoformat()
        )


@pytest.mark.parametrize("elapsed", [115, 120, 130])
def test_peer_repair_grace_allows_sampling_tolerance(elapsed):
    from datetime import UTC, datetime, timedelta

    from c6.peer_outage import check_repair_grace

    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert (
        check_repair_grace(
            start.isoformat(), (start + timedelta(seconds=elapsed)).isoformat()
        )
        == elapsed
    )


@pytest.mark.parametrize("transport", ["wifi", "combined"])
def test_peer_outage_requires_standalone_thread(transport, monkeypatch, capsys):
    import sys

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "lab.py",
            "takeover",
            "--mode",
            "fallback",
            "--transport",
            transport,
            "--peer-outage",
        ],
    )
    monkeypatch.setattr(lab.signal, "signal", lambda *_: None)
    with pytest.raises(SystemExit) as exc:
        lab.main()
    assert exc.value.code == 2
    assert "--peer-outage requires --transport thread" in capsys.readouterr().err
