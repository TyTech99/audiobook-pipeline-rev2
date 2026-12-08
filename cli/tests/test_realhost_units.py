"""RealHost unit installation enables units at boot (#146).

``RealHost.install_unit`` is the only place generated units reach systemd.
Reboot tolerance (#146) depends on its exact sequence: write the unit,
``daemon-reload``, then ``enable --now`` — the enable is what makes the
unit's ``WantedBy=multi-user.target`` effective across a power cut, and it
is idempotent when the unit is already enabled. These tests pin that
sequence without touching the real systemd or /etc.
"""

import subprocess
from pathlib import Path

import cli.realhost as realhost


def test_install_unit_writes_then_reloads_and_enables(monkeypatch):
    runs: list[list[str]] = []
    written: dict[str, str] = {}

    def fake_run(argv, **kwargs):
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def fake_write_text(self, data, *args, **kwargs):
        written[str(self)] = data

    monkeypatch.setattr(realhost.subprocess, "run", fake_run)
    monkeypatch.setattr(Path, "write_text", fake_write_text)

    host = realhost.RealHost()
    host.install_unit(
        "audiobook-coordinator.service",
        "[Install]\nWantedBy=multi-user.target\n",
    )

    assert written["/etc/systemd/system/audiobook-coordinator.service"] == (
        "[Install]\nWantedBy=multi-user.target\n"
    )
    # RealHost.__init__ may probe docker; only the systemctl sequence of
    # install_unit is pinned here, in order.
    systemctl_calls = [run for run in runs if run and run[0] == "systemctl"]
    assert systemctl_calls == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "audiobook-coordinator.service"],
    ]