"""Install, update and verify flows for the CLI.

This module is now a thin compatibility facade: the implementations live in
``cli/_flows/``, split by flow so the root-required paths (install, update,
uninstall) can be reviewed on their own. Every historical ``cli.flows.<name>``
import still resolves here. The four seams tests patch (``_git_revision``,
``_run``, ``_VERIFY_WAIT_SECONDS``, ``probe_llm_endpoint``) are defined or
re-exported here and resolved late by the implementation modules.
"""
from __future__ import annotations

import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from cli._flows.base import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PRECONDITION,
    EXIT_REBOOT,
    RECORD_HARDWARE,
    SUPERVISOR_IMAGE,
    _VERIFY_WAIT_SECONDS,
    _WEIGHT_FILE_SUFFIXES,
    _copy_tree,
    _deployed_revision,
    _facade,
    _image_ids_match,
    _keep,
    _repo_root,
    _tail,
    _wait_for_coordinator,
    _write_node_build_files,
)
from cli._flows.config import (
    _check_linux_coordinator,
    _distro_unsupported,
    _existing_llm_block,
    _guard_urls,
    apply_endpoints_to_config_yaml,
    apply_llm_to_config_yaml,
    coordinator_packages,
    node_packages,
    render_coordinator_env,
    render_node_env,
    resolve_llm_config,
)
from cli._flows.environment import (
    apply_environment,
    deploy_environment,
    plan_environment,
    smoke_environment,
    status_environment,
)
from cli._flows.install import (
    apply_coordinator,
    apply_node,
    install_coordinator,
    install_node,
    install_standalone,
    invite_node,
)
from cli._flows.uninstall import uninstall_coordinator, uninstall_node
from cli._flows.units import (
    _coordinator_unit,
    _install_coordinator_files,
    _install_supervisor_files,
    _node_task,
    _node_unit,
)
from cli._flows.update import (
    _update_coordinator,
    _update_node,
    _verify_compose_service,
    update_role,
)

__all__ = [
    "EXIT_OK", "EXIT_PRECONDITION", "EXIT_FAILED", "EXIT_REBOOT",
    "SUPERVISOR_IMAGE", "_VERIFY_WAIT_SECONDS", "RECORD_HARDWARE",
    "_WEIGHT_FILE_SUFFIXES", "_git_revision", "_deployed_revision", "_run",
    "_tail", "_image_ids_match", "_keep", "_wait_for_coordinator",
    "_repo_root", "_copy_tree", "_write_node_build_files",
    "coordinator_packages", "node_packages", "render_coordinator_env",
    "resolve_llm_config", "_existing_llm_block", "apply_llm_to_config_yaml",
    "apply_endpoints_to_config_yaml", "probe_llm_endpoint", "render_node_env",
    "_distro_unsupported", "_check_linux_coordinator", "_guard_urls",
    "install_coordinator", "apply_coordinator", "install_node", "apply_node",
    "update_role", "_update_coordinator", "_update_node",
    "_verify_compose_service", "uninstall_node", "uninstall_coordinator",
    "install_standalone", "invite_node", "_install_coordinator_files",
    "_install_supervisor_files",
    "_coordinator_unit", "_node_task", "_node_unit", "_facade",
    "apply_environment", "deploy_environment", "plan_environment",
    "smoke_environment", "status_environment",
]


def _git_revision(cwd: Path) -> str:
    """Return the git commit hash at cwd, or 'unknown' if unavailable."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5,
            cwd=str(cwd),
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "unknown"


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    """Run a deploy command and capture output without raising. Tests stub this."""
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def probe_llm_endpoint(base_url: str, timeout: float = 2.0) -> bool:
    """True when the endpoint answers at all — any HTTP status counts.

    Reachability is all we probe: 404 or 401 still proves the endpoint is
    up. Only connection-level failures (refused, timeout, DNS) warn.
    """
    try:
        urllib.request.urlopen(base_url, timeout=timeout)
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False
    return True
