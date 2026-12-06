from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

# --- support matrix (#127) -------------------------------------------------
# The flows ask for the logical package name "docker-ce"; RealHost maps it to
# the distro's real docker packages:
#   debian/ubuntu: docker-ce (Docker's own repo packages); the compose plugin
#     the coordinator unit needs arrives via the deb's recommends.
#   arch: docker (engine + CLI). Arch's docker package does NOT pull in the
#     `docker compose` plugin; it is the separate docker-compose package.
#   fedora: moby-engine (engine), docker-cli, docker-compose (Compose v2).
#     Fedora ships no package named "docker" — this is the official F41+ set
#     (docs.fedoraproject.org/en-US/quick-docs/installing-docker).
DOCKER_PACKAGES: dict[str, tuple[str, ...]] = {
    "debian": ("docker-ce",),
    "ubuntu": ("docker-ce",),
    "arch": ("docker", "docker-compose"),
    "fedora": ("moby-engine", "docker-cli", "docker-compose"),
}

# Distro -> package manager for the linux install path.
_PACKAGE_MANAGERS: dict[str, str] = {
    "debian": "apt-get",
    "ubuntu": "apt-get",
    "arch": "pacman",
    "fedora": "dnf",
}

SUPPORTED_DISTROS = tuple(DOCKER_PACKAGES)


class _Units:
    def __init__(self, directory: str):
        self.directory = Path(directory)

    def __contains__(self, name: str) -> bool:
        return (self.directory / name).exists()


class _Tasks:
    def __init__(self):
        self._known: dict[str, str] = {}

    def __contains__(self, name: str) -> bool:
        if name in self._known:
            return True
        if sys.platform.startswith("win"):
            result = subprocess.run(
                ["schtasks", "/Query", "/TN", name],
                capture_output=True,
                check=False,
            )
            return result.returncode == 0
        return False

    def get(self, name: str, default=None):
        return self._known.get(name, default)

    def remember(self, name: str, command: str) -> None:
        self._known[name] = command

    def forget(self, name: str) -> None:
        self._known.pop(name, None)


class RealHost:
    """Linux systemd host, or a Windows scheduled-task host. Tests use MemoryHost."""

    def __init__(self):
        self.os_name = "windows" if sys.platform.startswith("win") else "linux"
        self.distro = _distro()
        self.restarts: list[str] = []
        self.packages: list[str] = []
        self.units = _Units("/etc/systemd/system")
        self.tasks = _Tasks()
        self.reboot_pending = _reboot_pending()
        self.docker_ready = _docker_ready()

    def is_root(self) -> bool:
        if self.os_name == "windows":
            try:
                import ctypes

                return bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                return False
        return os.geteuid() == 0

    def nvidia_smi(self) -> bool:
        binary = shutil.which("nvidia-smi")
        if not binary:
            return False
        result = subprocess.run([binary, "-L"], capture_output=True, check=False)
        return result.returncode == 0

    def local_ips(self) -> list[str]:
        return ["127.0.0.1"]

    def read(self, path: str) -> str | None:
        file = Path(path)
        if not file.exists():
            return None
        return file.read_text()

    def write(self, path: str, content: str) -> None:
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
        if file.name.endswith(".env"):
            os.chmod(file, 0o600)

    def write_bytes(self, path: str, data: bytes) -> None:
        file = Path(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)

    def chmod(self, path: str, mode: int) -> None:
        os.chmod(path, mode)

    def remove(self, path: str) -> None:
        file = Path(path)
        if file.is_file():
            file.unlink()

    def remove_prefix(self, prefix: str) -> None:
        path = Path(prefix)
        if path.exists():
            import shutil as sh

            sh.rmtree(path)

    def install_packages(self, names: list[str]) -> None:
        if not names:
            return
        self.packages.extend(names)
        if self.os_name == "windows":
            for name in names:
                subprocess.run(
                    [
                        "winget",
                        "install",
                        "--exact",
                        "--id",
                        name,
                        "--accept-package-agreements",
                        "--accept-source-agreements",
                    ],
                    check=True,
                )
        else:
            subprocess.run(self._package_install_command(names), check=True)
        self.reboot_pending = _reboot_pending()
        self.docker_ready = _docker_ready()

    def _package_install_command(self, names: list[str]) -> list[str]:
        """Package-manager command for the detected distro (#127).

        The logical name "docker-ce" maps to the distro's real docker packages
        (DOCKER_PACKAGES); anything else passes through unchanged. Unsupported
        distros fail fast naming themselves.
        """
        resolved: list[str] = []
        for name in names:
            if name == "docker-ce":
                resolved.extend(DOCKER_PACKAGES.get(self.distro, (name,)))
            else:
                resolved.append(name)
        manager = _PACKAGE_MANAGERS.get(self.distro)
        if manager is None:
            raise RuntimeError(
                f"unsupported distro {self.distro!r}: no package manager mapping; "
                f"supported distros are {', '.join(SUPPORTED_DISTROS)}"
            )
        if manager == "apt-get":
            return ["apt-get", "install", "-y", *resolved]
        if manager == "pacman":
            return ["pacman", "-S", "--noconfirm", "--needed", *resolved]
        return ["dnf", "install", "-y", *resolved]

    def install_unit(self, name: str, text: str) -> None:
        path = Path("/etc/systemd/system") / name
        path.write_text(text)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", name], check=True)

    def restart(self, name: str) -> None:
        self.restarts.append(name)
        if self.os_name == "windows":
            subprocess.run(["schtasks", "/End", "/TN", name], check=False)
            subprocess.run(["schtasks", "/Run", "/TN", name], check=True)
            return
        subprocess.run(["systemctl", "restart", name], check=True)

    def stop_unit(self, name: str) -> None:
        subprocess.run(["systemctl", "disable", "--now", name], check=False)
        path = Path("/etc/systemd/system") / name
        if path.exists():
            path.unlink()
        subprocess.run(["systemctl", "daemon-reload"], check=False)

    def install_task(self, name: str, command: str) -> None:
        subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], check=False)
        subprocess.run(
            [
                "schtasks",
                "/Create",
                "/TN",
                name,
                "/SC",
                "ONSTART",
                "/RU",
                "SYSTEM",
                "/RL",
                "HIGHEST",
                "/TR",
                command,
                "/F",
            ],
            check=True,
        )
        self.tasks.remember(name, command)

    def stop_task(self, name: str) -> None:
        subprocess.run(["schtasks", "/Delete", "/TN", name, "/F"], check=False)
        self.tasks.forget(name)


def detect_host() -> RealHost:
    return RealHost()


def _distro() -> str:
    text = ""
    path = Path("/etc/os-release")
    if path.exists():
        text = path.read_text()
    detected = _distro_from_release(text)
    if detected:
        return detected
    return platform.system().lower()


def _distro_from_release(text: str) -> str:
    """Map /etc/os-release contents to a distro name (#127).

    Matches the ID field first, then ID_LIKE tokens. "fedora" is deliberately
    NOT matched through ID_LIKE: fedora derivatives (rhel, almalinux, rocky,
    centos) declare ID_LIKE="fedora" but ship their own repos and none of
    Fedora's docker packages, so a distro that only declares fedora lineage
    must fail fast under its own name instead of being treated as fedora.
    Unknown distros return their own ID so the error can name them; "" when
    the file is missing or has no ID field.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        fields[key.strip().lower()] = value.strip().strip("\"'").lower()
    ident = fields.get("id", "")
    if ident in SUPPORTED_DISTROS:
        return ident
    for token in fields.get("id_like", "").split():
        if token != "fedora" and token in SUPPORTED_DISTROS:
            return token
    return ident


def _reboot_pending() -> bool:
    if sys.platform.startswith("win"):
        result = subprocess.run(
            ["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Control\Session Manager", "/v", "PendingFileRenameOperations"],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0
    return Path("/var/run/reboot-required").exists()


def _docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    result = subprocess.run(["docker", "info"], capture_output=True, check=False)
    return result.returncode == 0
