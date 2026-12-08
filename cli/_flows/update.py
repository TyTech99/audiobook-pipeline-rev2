"""Update flow — sync code into an installed prefix, rebuild, verify.

The root-required, deploy-mutating half of the CLI. ``_git_revision``, ``_run``
and ``_VERIFY_WAIT_SECONDS`` are read through ``cli.flows`` at call time so
the existing test seams on those names keep working after the split.
"""
from __future__ import annotations

import time
from pathlib import Path

from cli._flows.base import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PRECONDITION,
    SUPERVISOR_IMAGE,
    _copy_tree,
    _facade,
    _image_ids_match,
    _tail,
    _write_node_build_files,
)
from cli.hosts import linux_paths


def update_role(host, source: str, role: str, messages: list[str]) -> dict:
    """Deploy code from a repo checkout into an installed prefix, then rebuild.

    Syncs package code and the repo deploy/ build inputs only. Runtime state —
    config/*.yaml, env files, and the rewritten compose file — is owned by
    install/apply and never touched here, so an update cannot clobber
    operator-edited LLM endpoints or secrets.

    Coordinator: sync into the nested package dir, then compose build and
    `up -d --force-recreate`, then verify the running container's image
    equals the built image (issue #53: a flat top-level rsync deploys
    nothing, and plain `up -d` was observed leaving a stale container
    running with a success message).
    Node: sync supervisor (nested), worker and recipe (flat), then
    `systemctl restart` the supervisor unit — its ExecStartPre chain already
    rebuilds the supervisor/worker/recipe images and recreates the
    supervisor container. Running workers self-replace on the next
    heartbeat once their image tag moves (#56).
    """
    if host.os_name == "windows":
        messages.append("update is linux-only")
        return {"code": EXIT_PRECONDITION, "changed": False}
    if not host.is_root():
        messages.append("update must run as root (sudo)")
        return {"code": EXIT_PRECONDITION, "changed": False}
    root = Path(source).resolve()
    if not (root / "cli" / "flows.py").is_file():
        messages.append(f"source is not the repo checkout: {source}")
        return {"code": EXIT_PRECONDITION, "changed": False}
    revision = _facade()._git_revision(root)
    if role == "coordinator":
        return _update_coordinator(host, root, revision, messages)
    return _update_node(host, root, revision, messages)


def _update_coordinator(host, root: Path, revision: str, messages: list[str]) -> dict:
    paths = linux_paths()
    prefix = paths["coordinator_prefix"]
    compose = prefix + "/docker-compose.dev.yml"
    if host.read(paths["coordinator_env"]) is None or host.read(compose) is None:
        messages.append("coordinator is not installed; run 'coordinator install' first")
        return {"code": EXIT_PRECONDITION, "changed": False}
    package = root / "coordinator"
    if not (package / "main.py").is_file() or not (root / "deploy" / "coordinator.Dockerfile").is_file():
        messages.append("source is missing coordinator/ or deploy/coordinator.Dockerfile")
        return {"code": EXIT_PRECONDITION, "changed": False}
    # The compose build context only sees the nested package dir (#53).
    host.remove_prefix(prefix + "/coordinator")
    _copy_tree(host, package, prefix + "/coordinator")
    # #126: coordinator.Dockerfile COPYs package_contract into the image;
    # the build context is the prefix, so sync it beside coordinator/.
    if not (root / "package_contract").is_dir():
        messages.append("source is missing the package_contract/ package")
        return {"code": EXIT_PRECONDITION, "changed": False}
    host.remove_prefix(prefix + "/package_contract")
    _copy_tree(host, root / "package_contract", prefix + "/package_contract")
    host.write(prefix + "/coordinator.Dockerfile", (root / "deploy" / "coordinator.Dockerfile").read_text())
    build = _facade()._run(["docker", "compose", "-f", compose, "build", "coordinator"])
    if build.returncode != 0:
        messages.append("coordinator build failed: " + _tail(build))
        return {"code": EXIT_FAILED, "changed": True}
    up = _facade()._run(["docker", "compose", "-f", compose, "up", "-d", "--force-recreate", "coordinator"])
    if up.returncode != 0:
        messages.append("coordinator recreate failed: " + _tail(up))
        return {"code": EXIT_FAILED, "changed": True}
    if not _verify_compose_service(compose, "coordinator", messages):
        return {"code": EXIT_FAILED, "changed": True}
    # REVISION records what is DEPLOYED — stamp it only after verification.
    host.write(prefix + "/REVISION", revision)
    messages.append(f"coordinator updated (revision {revision[:12]})")
    return {"code": EXIT_OK, "changed": True}


def _update_node(host, root: Path, revision: str, messages: list[str]) -> dict:
    paths = linux_paths()
    prefix = paths["node_prefix"]
    unit = paths["node_unit"]
    if host.read(paths["node_env"]) is None or unit not in host.units:
        messages.append("node is not installed; run 'node install' first")
        return {"code": EXIT_PRECONDITION, "changed": False}
    # #126: package_contract ships beside worker/ (worker-prep.Dockerfile COPYs it).
    packages = {"supervisor": root / "supervisor", "worker": root / "worker", "package_contract": root / "package_contract", "recipe": root / "recipe"}
    for name, path in packages.items():
        if not path.is_dir() or not any(path.iterdir()):
            messages.append(f"source is missing the {name}/ package")
            return {"code": EXIT_PRECONDITION, "changed": False}
    # supervisor/ is nested; worker/ and recipe/ deploy flat (#53).
    host.remove_prefix(prefix + "/supervisor")
    _copy_tree(host, packages["supervisor"], prefix + "/supervisor")
    host.remove_prefix(prefix + "/worker")
    _copy_tree(host, packages["worker"], prefix + "/worker")
    host.remove_prefix(prefix + "/package_contract")
    _copy_tree(host, packages["package_contract"], prefix + "/package_contract")
    host.remove_prefix(prefix + "/recipe")
    _copy_tree(host, packages["recipe"], prefix + "/recipe")
    _write_node_build_files(host, root, prefix)
    try:
        host.restart(unit)
    except Exception as exc:  # noqa: BLE001 - a failed systemctl restart is a deploy failure
        messages.append(f"supervisor unit restart failed: {exc}")
        return {"code": EXIT_FAILED, "changed": True}
    # systemctl returns as the new container is being created; docker inspect
    # can miss it for a moment. Bounded retry before declaring failure.
    deadline = time.monotonic() + _facade()._VERIFY_WAIT_SECONDS
    container = _facade()._run(["docker", "inspect", "audiobook-supervisor", "--format", "{{.Image}}"])
    while container.returncode != 0 and time.monotonic() < deadline:
        time.sleep(1)
        container = _facade()._run(["docker", "inspect", "audiobook-supervisor", "--format", "{{.Image}}"])
    built = _facade()._run(["docker", "image", "inspect", SUPERVISOR_IMAGE, "--format", "{{.Id}}"])
    if container.returncode != 0 or built.returncode != 0:
        messages.append("supervisor container or image is missing after restart")
        return {"code": EXIT_FAILED, "changed": True}
    if not _image_ids_match(container.stdout.strip(), built.stdout.strip()):
        messages.append("supervisor container does not run the built image; check journalctl -u " + unit)
        return {"code": EXIT_FAILED, "changed": True}
    # REVISION records what is DEPLOYED — stamp it only after verification.
    host.write(prefix + "/REVISION", revision)
    messages.append(f"node updated (revision {revision[:12]})")
    messages.append("worker images rebuilt; running workers self-replace on the next heartbeat")
    return {"code": EXIT_OK, "changed": True}


def _verify_compose_service(compose: str, service: str, messages: list[str]) -> bool:
    """Fail unless the service's running container uses the freshly built image.

    `docker compose up -d` was observed printing "Running" without
    recreating a container whose image was stale (issue #53) — image
    equality is the only trustworthy post-deploy check.
    """
    ps = _facade()._run(["docker", "compose", "-f", compose, "ps", "-q", service])
    cid = ps.stdout.strip().splitlines()[0].strip() if ps.stdout.strip() else ""
    if not cid:
        messages.append(service + " container is not running")
        return False
    container = _facade()._run(["docker", "inspect", cid, "--format", "{{.Image}}"])
    built = _facade()._run(["docker", "compose", "-f", compose, "images", "-q", service])
    built_id = built.stdout.strip().splitlines()[0].strip() if built.stdout.strip() else ""
    if not _image_ids_match(container.stdout.strip(), built_id):
        messages.append(
            service + " container image "
            + container.stdout.strip()[:19]
            + " does not match built image "
            + built_id[:19]
        )
        return False
    return True
