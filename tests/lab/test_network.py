"""Regression tests for the ESPHome takeover profiles."""

import sys

import lab
import pytest
from c6 import esphome, network


def test_wait_parent_requires_a_new_report_in_the_current_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(network, "RUN", tmp_path)
    board = object.__new__(esphome.NetworkBoard)
    board.run = tmp_path
    parent = b"0123456789abcdef"
    network.observe_radio("reflex", b"router=" + parent)

    def report(sleepy):
        network.observe_radio("contact", b"parent=" + parent + b" sleepy=" + sleepy)

    report(b"1")

    def check_samples(check, description, *, timeout):
        assert not check()  # A matching report from before the reboot.
        report(b"0")
        assert not check()
        report(b"1")
        assert check()
        network.observe_radio("contact", b"[lab_radio] role=detached")
        assert not check()

    monkeypatch.setattr(esphome, "eventually", check_samples)
    board.wait_parent("reflex", sleepy=True)


@pytest.mark.parametrize("transport", ["wifi", "combined"])
def test_toggle_recovery_requires_standalone_thread(transport, monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv",
        ["lab.py", "takeover", "--mode", "direct", "--transport", transport, "--toggle-recovery"],
    )
    with pytest.raises(SystemExit) as exc:
        lab.main()
    assert exc.value.code == 2
    assert "--toggle-recovery requires --transport thread" in capsys.readouterr().err
