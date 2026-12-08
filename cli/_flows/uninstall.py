"""Uninstall flows — the root-required teardown paths for node/coordinator."""
from __future__ import annotations

from cli._flows.base import EXIT_OK, EXIT_PRECONDITION
from cli._flows.config import _check_linux_coordinator, _distro_unsupported
from cli.hosts import linux_paths, windows_paths


def uninstall_node(host, state: dict, api, purge: bool, local_only: bool, messages: list[str]) -> dict:
    if _distro_unsupported(host, messages):
        return {"code": EXIT_PRECONDITION, "changed": False}
    paths = windows_paths() if host.os_name == "windows" else linux_paths()
    if not local_only and api is not None and state.get("operator_api_key") and state.get("node_id"):
        api.drain(state["coordinator_url"], state["operator_api_key"], state["node_id"])
        api.delete(state["coordinator_url"], state["operator_api_key"], state["node_id"])
    elif local_only:
        messages.append("coordinator was not updated. The node row may still be there.")
    if host.os_name == "windows":
        host.stop_task(paths["node_task"])
    else:
        host.stop_unit(paths["node_unit"])
    host.remove_prefix(paths["node_prefix"])
    if purge:
        host.remove(paths["node_env"])
    messages.append("node uninstalled")
    return {"code": EXIT_OK, "changed": True}


def uninstall_coordinator(host, purge: bool, messages: list[str]) -> dict:
    blocked = _check_linux_coordinator(host, messages)
    if blocked:
        return {"code": blocked, "changed": False}
    paths = linux_paths()
    host.stop_unit(paths["coordinator_unit"])
    host.remove_prefix(paths["coordinator_prefix"])
    if purge:
        host.remove(paths["coordinator_env"])
    messages.append("coordinator uninstalled")
    return {"code": EXIT_OK, "changed": True}
