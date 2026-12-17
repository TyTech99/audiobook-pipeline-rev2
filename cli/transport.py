from __future__ import annotations

import subprocess


class SshTransport:
    """Run repository-owned commands on a tailnet machine through its SSH alias."""

    def run(self, host: str, command: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", host, command],
            capture_output=True,
            text=True,
            check=False,
        )
