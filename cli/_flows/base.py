"""Shared low-level helpers for the CLI flows.

Git/subprocess probes and file-copy primitives used by more than one flow.
The four patchable seams (``_git_revision``, ``_run``,
``_VERIFY_WAIT_SECONDS``, ``probe_llm_endpoint``) deliberately stay on
``cli.flows``; callers resolve them through :func:`_facade` at call time so
existing tests that monkeypatch ``cli.flows.<name>`` keep working.
"""
from __future__ import annotations

import secrets
import subprocess
import time
from pathlib import Path

EXIT_OK = 0
EXIT_PRECONDITION = 2
EXIT_FAILED = 3
EXIT_REBOOT = 4

SUPERVISOR_IMAGE = "audiobook-supervisor:local"

# Seconds to wait for the recreated supervisor container to appear in
# `docker inspect` before declaring the deploy failed. systemctl returns as
# the unit's docker run forks, so the container registration can lag the
# restart call by a moment (observed live on ubuDual5060).
_VERIFY_WAIT_SECONDS = 15.0

#: Weight files travel as pinned HF downloads, never through the prefix copy.
#: Everything else ships with the tree — including binary voice assets
#: (base.wav / voices/*.wav) the recipe image bakes in (#91).
_WEIGHT_FILE_SUFFIXES = {".pt", ".pth", ".safetensors", ".bin", ".gguf", ".onnx"}

RECORD_HARDWARE = """#!/bin/sh
out=/etc/audiobook/hardware.json
cpu=$(nproc 2>/dev/null || echo 1)
ram=$(awk '/MemTotal/ {printf "%.1f", $2/1024/1024}' /proc/meminfo 2>/dev/null || echo 1.0)
gpu=null
if command -v nvidia-smi >/dev/null 2>&1; then
  info=$(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null | head -n 1)
  if [ -n "$info" ]; then
    name=$(printf '%s' "$info" | cut -d, -f1 | sed 's/^ *//;s/ *$//;s/"//g')
    vram=$(printf '%s' "$info" | cut -d, -f2 | sed 's/^ *//;s/ *$//')
    gb=$(awk -v m="$vram" 'BEGIN {printf "%.1f", m/1024}')
    gpu=$(printf '{"model":"%s","vram_gb":%s}' "$name" "$gb")
  fi
fi
mkdir -p /etc/audiobook
printf '{"cpu":%s,"ram_gb":%s,"gpu":%s}\\n' "$cpu" "$ram" "$gpu" > "$out"
"""


def _facade():
    """Resolve ``cli.flows`` at call time, so monkeypatched seams are seen."""
    from cli import flows

    return flows


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _deployed_revision() -> str:
    """Return the git commit hash of the deployed code, or 'unknown' if unavailable."""
    return _facade()._git_revision(_repo_root())


def _tail(result: subprocess.CompletedProcess, limit: int = 400) -> str:
    text = (result.stderr or result.stdout or "").strip().replace("\n", " | ")
    return text[-limit:]


def _image_ids_match(container_image: str, built_image: str) -> bool:
    """Compare a container's image reference with a built image ID.

    `docker inspect --format {{.Image}}` returns `sha256:<full id>`;
    compose image listings may return a short id. Compare on the hex part.
    """
    a = (container_image or "").split("sha256:")[-1]
    b = (built_image or "").split("sha256:")[-1]
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _keep(existing: dict, state_value: str, generated: str) -> str:
    if state_value:
        return state_value
    if existing.get(generated):
        return existing[generated]
    return secrets.token_hex(32)


def _wait_for_coordinator(api, url: str, timeout: int = 120, interval: int = 2) -> bool:
    """Poll the coordinator health endpoint until it responds or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            api.health(url)
            return True
        except Exception:  # noqa: BLE001 - any failure means not ready yet
            time.sleep(interval)
    return False


def _copy_tree(host, source: Path, dest_root: str) -> None:
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or "tests" in path.parts or path.suffix == ".pyc":
            continue
        if path.suffix in _WEIGHT_FILE_SUFFIXES:
            continue
        rel = dest_root + "/" + path.relative_to(source).as_posix()
        try:
            text = path.read_text()
        except (UnicodeDecodeError, ValueError):
            # Binary asset: copy as bytes, never drop it (#91) — the decode
            # failure is the signal to use the bytes path, not a skip reason.
            host.write_bytes(rel, path.read_bytes())
            continue
        host.write(rel, text)


def _write_node_build_files(host, root: Path, prefix: str) -> None:
    """Copy the repo deploy/ build inputs into the node prefix, verbatim.

    One definition of which build files the node prefix needs — used by both
    install (_install_supervisor_files) and update (_update_node).
    """
    for name in (
        "supervisor.Dockerfile",
        "worker-prep.Dockerfile",
        "worker-tts.Dockerfile",
        "recipe-michael-cosyvoice.Dockerfile",
        "recipe-ggardner-indextts.Dockerfile",
        "probe.Dockerfile",
        "build-images.sh",
    ):
        host.write(prefix + "/" + name, (root / "deploy" / name).read_text())
