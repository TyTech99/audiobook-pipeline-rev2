"""Systemd unit/task definitions and the host file staging for both roles.

These functions write to the host prefix, which is why they are separated
from the pure config helpers in :mod:`cli._flows.config`.
"""
from __future__ import annotations

from cli._flows.base import (
    RECORD_HARDWARE,
    SUPERVISOR_IMAGE,
    _copy_tree,
    _repo_root,
    _write_node_build_files,
)
from cli._flows.config import (
    _existing_llm_block,
    apply_endpoints_to_config_yaml,
    apply_llm_to_config_yaml,
    resolve_llm_config,
)


def _install_coordinator_files(host, prefix: str, state: dict) -> None:
    root = _repo_root()
    compose = (root / "deploy" / "docker-compose.dev.yml").read_text()
    compose = compose.replace("context: ..", "context: .").replace(
        "dockerfile: deploy/coordinator.Dockerfile",
        "dockerfile: coordinator.Dockerfile",
    )
    bind = state.get("redis_bind") or "127.0.0.1"
    compose = compose.replace('      - "127.0.0.1:6379:6379"', f'      - "{bind}:6379:6379"')
    host.write(prefix + "/docker-compose.dev.yml", compose)
    host.write(prefix + "/coordinator.Dockerfile", (root / "deploy" / "coordinator.Dockerfile").read_text())
    _copy_tree(host, root / "coordinator", prefix + "/coordinator")
    # #126: coordinator.Dockerfile COPYs package_contract into the image
    # (the admission gate imports it); PYTHONPATH is /opt/audiobook.
    _copy_tree(host, root / "package_contract", prefix + "/package_contract")
    host.write(prefix + "/config/coordinator.yaml", (root / "config" / "coordinator.yaml").read_text())


def _install_supervisor_files(host, prefix: str, state: dict | None = None) -> None:
    root = _repo_root()
    _write_node_build_files(host, root, prefix)
    host.write(prefix + "/record-hardware.sh", RECORD_HARDWARE)
    _copy_tree(host, root / "supervisor", prefix + "/supervisor")
    _copy_tree(host, root / "worker", prefix + "/worker")
    # #126: worker images COPY package_contract (the prep worker imports it).
    _copy_tree(host, root / "package_contract", prefix + "/package_contract")
    llm = resolve_llm_config(state, _existing_llm_block(host, prefix))
    coordinator_url = (state or {}).get("coordinator_url") or ""
    redis_cfg = (state or {}).get("redis") or {}
    if isinstance(redis_cfg, str):
        redis_cfg = {"host": redis_cfg}
    redis_host = str(redis_cfg.get("host") or "") if isinstance(redis_cfg, dict) else ""
    supervisor_yaml = (root / "config" / "supervisor.yaml").read_text()
    prep_yaml = (root / "config" / "worker-prep.yaml").read_text()
    tts_yaml = (root / "config" / "worker-tts.yaml").read_text()
    supervisor_yaml = apply_endpoints_to_config_yaml(supervisor_yaml, coordinator_url, redis_host)
    prep_yaml = apply_endpoints_to_config_yaml(prep_yaml, coordinator_url, redis_host)
    tts_yaml = apply_endpoints_to_config_yaml(tts_yaml, coordinator_url, redis_host)
    host.write(prefix + "/config/supervisor.yaml", apply_llm_to_config_yaml(supervisor_yaml, llm))
    host.write(
        prefix + "/config/worker-prep.yaml",
        apply_llm_to_config_yaml(prep_yaml, llm),
    )
    host.write(prefix + "/config/worker-tts.yaml", apply_llm_to_config_yaml(tts_yaml, llm))
    _copy_tree(host, root / "recipe", prefix + "/recipe")


def _coordinator_unit(prefix: str) -> str:
    # [Unit]/[Install] match the unit style actually installed on the drill
    # host (192.168.1.201, hand-written 2026-12-03): the generator must emit
    # an enableable unit, because RealHost.install_unit ends with
    # `systemctl enable --now` — which fails outright without [Install] —
    # and reboot tolerance (#146) needs WantedBy=multi-user.target. The
    # docker ordering is what makes a cold boot deterministic: compose only
    # runs once the daemon is up, so the restart: unless-stopped policies in
    # the compose file are what keep the stack alive afterwards.
    return (
        "[Unit]\n"
        "Description=Audiobook Pipeline Coordinator (rev2)\n"
        "After=docker.service network-online.target\n"
        "Requires=docker.service\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart=docker compose -f {prefix}/docker-compose.dev.yml up -d --build\n"
        f"ExecStop=docker compose -f {prefix}/docker-compose.dev.yml down\n"
        "EnvironmentFile=/etc/audiobook/coordinator.env\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _node_task() -> str:
    return (
        "docker run --name audiobook-supervisor --rm "
        "-v //./pipe/docker_engine://./pipe/docker_engine "
        "--env-file C:\\ProgramData\\audiobook\\node.env "
        "-e HARDWARE_FILE=C:\\ProgramData\\audiobook\\hardware.json "
        f"{SUPERVISOR_IMAGE}"
    )


def _node_unit(prefix: str) -> str:
    # Same [Unit]/[Install] shape as the coordinator unit (#146): an
    # enableable unit that only starts once the docker daemon is up, so the
    # ExecStartPre build chain below runs deterministically on a cold boot.
    return (
        "[Unit]\n"
        "Description=Audiobook Pipeline Node Supervisor (rev2)\n"
        "After=docker.service network-online.target\n"
        "Requires=docker.service\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        # ExecStartPre rebuilds every image; the TTS build alone installs
        # torch + CUDA wheels and runs minutes past systemd's 90s default,
        # which kills the start job mid-build (#3). Give real builds room;
        # cached restarts still return in seconds.
        "TimeoutStartSec=1800\n"
        f"ExecStartPre=/bin/sh {prefix}/record-hardware.sh\n"
        f"ExecStartPre=docker build -t {SUPERVISOR_IMAGE} -f {prefix}/supervisor.Dockerfile {prefix}\n"
        f"ExecStartPre=/bin/sh {prefix}/build-images.sh\n"
        "ExecStartPre=docker rm -f audiobook-supervisor\n"
        "ExecStart=docker run --name audiobook-supervisor --rm --network host "
        "-v /var/run/docker.sock:/var/run/docker.sock "
        "-v /var/lib/audiobook:/var/lib/audiobook "
        "--env-file /etc/audiobook/node.env "
        "-e HARDWARE_FILE=/etc/audiobook/hardware.json "
        "-v /etc/audiobook/hardware.json:/etc/audiobook/hardware.json:ro "
        f"{SUPERVISOR_IMAGE}\n"
        "EnvironmentFile=/etc/audiobook/node.env\n"
        # #192: an unexpected supervisor exit (coordinator outage past the
        # retry window, crash, OOM kill) must not leave the node failed until
        # a human notices. Restart=always with a 10s pause keeps the node
        # coming back; the in-process retries handle the normal transient case.
        "Restart=always\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
