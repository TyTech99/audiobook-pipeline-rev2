"""Install/apply flows — the root-required paths for coordinator and node.

These functions mutate the host (packages, env files, systemd units). They
live apart from the pure config helpers so review can focus here. The LLM
reachability probe is resolved through ``cli.flows`` at call time to keep the
existing monkeypatch seam intact.
"""
from __future__ import annotations

from cli._flows.base import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PRECONDITION,
    EXIT_REBOOT,
    _deployed_revision,
    _facade,
    _wait_for_coordinator,
)
from cli._flows.config import (
    _check_linux_coordinator,
    _distro_unsupported,
    _existing_llm_block,
    _guard_urls,
    coordinator_packages,
    node_packages,
    render_coordinator_env,
    render_node_env,
    resolve_llm_config,
)
from cli._flows.units import (
    _coordinator_unit,
    _install_coordinator_files,
    _install_supervisor_files,
    _node_task,
    _node_unit,
)
from cli.hosts import linux_paths, windows_paths
from cli.policy import PolicyError, validate_api_url
from cli.state import dump_env, parse_env


def install_coordinator(host, state: dict, messages: list[str], force: bool = False) -> dict:
    blocked = _check_linux_coordinator(host, messages)
    if blocked:
        return {"code": blocked, "changed": False}
    api_url = state.get("api_url") or "http://127.0.0.1:8000/api/v1"
    redis_host = state.get("redis_advertise") or state.get("redis_bind") or "127.0.0.1"
    blocked = _guard_urls(state, api_url, redis_host)
    if blocked:
        return {"code": blocked, "changed": False}
    paths = linux_paths()
    existing = parse_env(host.read(paths["coordinator_env"]))
    rendered = render_coordinator_env(state, existing)
    text = dump_env(rendered)
    unit = _coordinator_unit(paths["coordinator_prefix"])
    same = host.read(paths["coordinator_env"]) == text and paths["coordinator_unit"] in host.units
    if same and not force:
        messages.append("coordinator unchanged")
        return {"code": EXIT_OK, "changed": False}
    if same and force:
        messages.append("coordinator unchanged (forced redeploy)")
    host.install_packages(coordinator_packages(state))
    host.write(paths["coordinator_env"], text)
    # Also write a .env file in the coordinator prefix so manual `docker compose`
    # invocations (outside systemd) can find the credentials. Must be readable
    # by the user running docker compose (not just root).
    host.write(paths["coordinator_prefix"] + "/.env", text)
    host.chmod(paths["coordinator_prefix"] + "/.env", 0o644)
    host.write(paths["coordinator_prefix"] + "/REVISION", _deployed_revision())
    _install_coordinator_files(host, paths["coordinator_prefix"], state)
    host.install_unit(paths["coordinator_unit"], unit)
    messages.append("coordinator installed")
    return {"code": EXIT_OK, "changed": True}


def apply_coordinator(host, state: dict, messages: list[str], force: bool = False) -> dict:
    return install_coordinator(host, state, messages, force=force)


def install_node(host, state: dict, api, messages: list[str], force: bool = False) -> dict:
    if not host.is_root():
        return {"code": EXIT_PRECONDITION, "changed": False}
    windows = host.os_name == "windows"
    if _distro_unsupported(host, messages):
        return {"code": EXIT_PRECONDITION, "changed": False}
    api_url = state.get("coordinator_url") or ""
    redis_host = str((state.get("redis") or {}).get("host") or "")
    blocked = _guard_urls(state, api_url, redis_host)
    if blocked:
        return {"code": blocked, "changed": False}
    if windows and host.reboot_pending and not host.docker_ready:
        host.install_packages(["Docker.DockerDesktop"])
        return {"code": EXIT_REBOOT, "changed": False}
    code, packages = node_packages(state, host, windows)
    if code != EXIT_OK:
        messages.append("NVIDIA driver is missing. The installer does not install drivers.")
        return {"code": code, "changed": False}
    if windows and (not host.docker_ready) and host.reboot_pending:
        host.install_packages(packages)
        return {"code": EXIT_REBOOT, "changed": False}
    expected = state.get("coordinator_id") or ""
    if api is not None and expected:
        found = api.health(api_url).get("coordinator_id")
        if found != expected:
            messages.append("coordinator_id does not match. Refusing to register.")
            return {"code": EXIT_PRECONDITION, "changed": False}
    paths = windows_paths() if windows else linux_paths()
    try:
        llm = resolve_llm_config(state, _existing_llm_block(host, paths["node_prefix"]))
    except PolicyError as exc:
        messages.append(str(exc))
        return {"code": EXIT_PRECONDITION, "changed": False}
    env_path = paths["node_env"]
    text = dump_env(render_node_env(state, llm))
    unit_name = paths.get("node_task") if windows else paths["node_unit"]
    same = host.read(env_path) == text and (
        (windows and unit_name in host.tasks) or (not windows and unit_name in host.units)
    )
    if same and not force:
        messages.append("node unchanged")
        return {"code": EXIT_OK, "changed": False}
    if same and force:
        messages.append("node unchanged (forced redeploy)")
    if not _facade().probe_llm_endpoint(llm["base_url"]):
        messages.append(
            f"warning: LLM endpoint {llm['base_url']} is unreachable; install continues"
        )
    host.install_packages(packages)
    host.write(env_path, text)
    host.write(paths["node_prefix"] + "/REVISION", _deployed_revision())
    if windows:
        if host.reboot_pending:
            return {"code": EXIT_REBOOT, "changed": False}
        host.write(r"C:\ProgramData\audiobook\hardware.json", '{"cpu":1,"ram_gb":1.0,"gpu":null}\n')
        host.install_task(paths["node_task"], _node_task())
    else:
        _install_supervisor_files(host, paths["node_prefix"], state)
        host.install_unit(paths["node_unit"], _node_unit(paths["node_prefix"]))
    messages.append("node installed")
    return {"code": EXIT_OK, "changed": True}


def apply_node(host, state: dict, api, messages: list[str], force: bool = False) -> dict:
    paths = windows_paths() if host.os_name == "windows" else linux_paths()
    before = host.read(paths["node_env"])
    restarts_before = len(host.restarts)
    result = install_node(host, state, api, messages, force=force)
    if result["code"] != EXIT_OK:
        return result
    after = host.read(paths["node_env"])
    if before is not None and before != after:
        name = paths.get("node_task", paths["node_unit"])
        if host.os_name == "windows":
            host.install_task(name, host.tasks.get(name, ""))
        host.restart(name)
        result["changed"] = True
    elif before == after and len(host.restarts) == restarts_before:
        result["changed"] = False
    return result


def install_standalone(host, state: dict, api, messages: list[str], force: bool = False) -> dict:
    # Fail fast before the coordinator half is touched: same resolution the
    # node step uses, so a rerun can never disagree with it.
    try:
        resolve_llm_config(state, _existing_llm_block(host, linux_paths()["node_prefix"]))
    except PolicyError as exc:
        messages.append(str(exc))
        return {"code": EXIT_PRECONDITION, "changed": False}
    coordinator_state = dict(state)
    coordinator_state.setdefault("api_url", "http://127.0.0.1:8000/api/v1")
    coordinator_state.setdefault("redis_bind", "127.0.0.1")
    coordinator_state.setdefault("redis_advertise", "127.0.0.1")
    result = install_coordinator(host, coordinator_state, messages, force=force)
    if result["code"] != EXIT_OK:
        return result
    env = parse_env(host.read(linux_paths()["coordinator_env"]))
    if not _wait_for_coordinator(api, coordinator_state["api_url"]):
        messages.append("coordinator not ready; rerun install")
        return {"code": EXIT_FAILED, "changed": False}
    node_state = {
        "node_id": state.get("node_id") or "local",
        "coordinator_url": coordinator_state["api_url"],
        "coordinator_id": env["COORDINATOR_ID"],
        "node_api_key": "",
        "operator_api_key": env["API_KEY_OPERATOR"],
        "queues": list(state.get("queues") or ["prep"]),
        "working_hours": state.get("working_hours") or {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"},
        # #107: node state carries prototype/production so registration can
        # declare which routing policy this node participates in.
        "mode": state.get("mode") or "production",
        "redis": {
            "host": "127.0.0.1",
            "port": 6379,
            "password": env["REDIS_PASSWORD"],
        },
        "probe_image": state.get("probe_image") or "audiobook-probe:dev",
        "llm": state.get("llm") if isinstance(state.get("llm"), dict) else {},
    }
    invited = api.invite(
        node_state["coordinator_url"],
        env["API_KEY_OPERATOR"],
        {
            "node_id": node_state["node_id"],
            "allowed_queues": node_state["queues"],
            "working_hours": node_state["working_hours"],
        },
    )
    if invited.get("already_exists"):
        # Node already exists — read the existing key from the node's env file.
        node_env = parse_env(host.read(linux_paths()["node_env"]))
        node_state["node_api_key"] = node_env.get("API_KEY", "")
        if not node_state["node_api_key"]:
            messages.append("node already exists but no API key found in env file")
            return {"code": EXIT_FAILED, "changed": False}
        messages.append(f"node '{node_state['node_id']}' already exists, reusing existing key")
    else:
        node_state["node_api_key"] = invited["node_api_key"]
    # Ensure working_hours and allowed_queues match the state file even if the
    # node row already existed (e.g. coordinator reinstalled, node row persisted).
    api.patch_node(
        node_state["coordinator_url"],
        env["API_KEY_OPERATOR"],
        node_state["node_id"],
        {
            "allowed_queues": node_state["queues"],
            "working_hours": node_state["working_hours"],
        },
    )
    node_result = install_node(host, node_state, api, messages, force=force)
    node_result["invited"] = True
    return node_result


def invite_node(api, coordinator_url: str, operator_key: str, node_id: str, queues: list[str], redis_host: str, redis_port: int, redis_password: str = "") -> dict:
    validate_api_url(coordinator_url)
    if not _wait_for_coordinator(api, coordinator_url):
        raise RuntimeError("coordinator not ready; rerun install")
    health = api.health(coordinator_url)
    created = api.invite(
        coordinator_url,
        operator_key,
        {"node_id": node_id, "allowed_queues": queues, "working_hours": {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}},
    )
    return {
        "node_api_key": created["node_api_key"],
        "coordinator_id": health.get("coordinator_id") or created.get("coordinator_id"),
        "coordinator_url": coordinator_url,
        "redis": {"host": redis_host, "port": redis_port, "password": redis_password},
    }
