"""Environment manifests: topology, role bindings, and config validation.

A manifest under ``docs/operations/environments/<alias>.yaml`` is the source of
truth for how logical roles map onto tailnet machines. It holds role bindings
and configuration paths only; secrets stay in host-owned state and env files.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

ENVIRONMENT_DIR = Path("docs/operations/environments")

_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MACHINE_RE = re.compile(r"^[^\s]+$")


class EnvironmentConfigError(ValueError):
    """A manifest is missing or does not describe a valid environment."""


@dataclass(frozen=True)
class MachineSpec:
    alias: str
    repo: str


@dataclass(frozen=True)
class RoleSpec:
    name: str
    order: int
    apply_argv: tuple[str, str]
    update_argv: tuple[str, str]
    unit: str
    prefix: str


ROLE_SPECS: dict[str, RoleSpec] = {
    "coordinator": RoleSpec(
        name="coordinator",
        order=0,
        apply_argv=("coordinator", "apply"),
        update_argv=("coordinator", "update"),
        unit="audiobook-coordinator.service",
        prefix="/opt/audiobook/coordinator",
    ),
    "node": RoleSpec(
        name="node",
        order=1,
        apply_argv=("node", "apply"),
        update_argv=("node", "update"),
        unit="audiobook-supervisor.service",
        prefix="/opt/audiobook/supervisor",
    ),
}


@dataclass(frozen=True)
class RoleBinding:
    role: str
    machine: str
    state: str


@dataclass(frozen=True)
class StorageSpec:
    backend: str
    endpoint: str = ""


@dataclass(frozen=True)
class Environment:
    alias: str
    machines: dict[str, MachineSpec]
    roles: dict[str, RoleBinding]
    storage: StorageSpec

    def ordered_bindings(self) -> tuple[RoleBinding, ...]:
        machine_order = {alias: index for index, alias in enumerate(self.machines)}
        return tuple(
            sorted(
                self.roles.values(),
                key=lambda binding: (
                    ROLE_SPECS[binding.role].order,
                    machine_order[binding.machine],
                ),
            )
        )

    def bindings_for_machine(self, machine_alias: str) -> tuple[RoleBinding, ...]:
        return tuple(
            binding
            for binding in self.ordered_bindings()
            if binding.machine == machine_alias
        )


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def environment_path(alias: str, root: str | Path | None = None) -> Path:
    if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
        raise EnvironmentConfigError(f"invalid environment alias {alias!r}")
    base = Path(root) if root is not None else _repo_root()
    return base / ENVIRONMENT_DIR / f"{alias}.yaml"


def load_environment(alias: str, root: str | Path | None = None) -> Environment:
    path = environment_path(alias, root)
    if not path.is_file():
        display = path.relative_to(Path(root)) if root is not None else path.relative_to(_repo_root())
        raise EnvironmentConfigError(
            f"no environment manifest for {alias!r}: expected {display}"
        )
    return load_environment_file(path, expected_alias=alias)


def load_environment_file(
    path: str | Path, expected_alias: str | None = None
) -> Environment:
    manifest_path = Path(path)
    try:
        raw = yaml.safe_load(manifest_path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise EnvironmentConfigError(f"{manifest_path}: cannot read manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise EnvironmentConfigError(f"{manifest_path}: manifest must be a mapping")

    _check_keys(manifest_path, "manifest", raw, {"alias", "machines", "roles", "storage"})

    alias = raw.get("alias")
    if not isinstance(alias, str) or not _ALIAS_RE.fullmatch(alias):
        raise EnvironmentConfigError(f"{manifest_path}: alias must be a non-empty name")
    if expected_alias is not None and alias != expected_alias:
        raise EnvironmentConfigError(
            f"{manifest_path}: alias {alias!r} does not match requested environment {expected_alias!r}"
        )

    machines = _parse_machines(manifest_path, raw.get("machines"))
    roles = _parse_roles(manifest_path, raw.get("roles"), machines)
    storage = _parse_storage(manifest_path, raw.get("storage"))

    used_machines = {binding.machine for binding in roles.values()}
    if len(used_machines) > 1:
        if storage.backend != "s3":
            raise EnvironmentConfigError(
                f"{manifest_path}: environment spans multiple machines "
                f"({', '.join(sorted(used_machines))}); storage.backend must be 's3' "
                "for shared S3/MinIO storage"
            )
        if storage.endpoint.lower().startswith("file://"):
            raise EnvironmentConfigError(
                f"{manifest_path}: multi-host environments cannot use a file:// storage endpoint"
            )

    return Environment(
        alias=alias,
        machines=machines,
        roles=roles,
        storage=storage,
    )


def _check_keys(path: Path, section: str, value: dict, allowed: set[str]) -> None:
    extra = sorted(set(value) - allowed)
    if extra:
        raise EnvironmentConfigError(
            f"{path}: unknown key(s) in {section}: {', '.join(extra)}"
        )


def _parse_machines(path: Path, raw) -> dict[str, MachineSpec]:
    if not isinstance(raw, dict) or not raw:
        raise EnvironmentConfigError(f"{path}: machines must be a non-empty mapping")
    machines: dict[str, MachineSpec] = {}
    for alias, body in raw.items():
        if not isinstance(alias, str) or not _MACHINE_RE.fullmatch(alias):
            raise EnvironmentConfigError(f"{path}: invalid machine alias {alias!r}")
        if not isinstance(body, dict):
            raise EnvironmentConfigError(f"{path}: machine {alias!r} must be a mapping")
        _check_keys(path, f"machines.{alias}", body, {"repo"})
        repo = body.get("repo")
        if not isinstance(repo, str) or not repo.startswith("/"):
            raise EnvironmentConfigError(
                f"{path}: machines.{alias}.repo must be an absolute path"
            )
        machines[alias] = MachineSpec(alias=alias, repo=repo)
    return machines


def _parse_roles(
    path: Path, raw, machines: dict[str, MachineSpec]
) -> dict[str, RoleBinding]:
    if not isinstance(raw, dict) or not raw:
        raise EnvironmentConfigError(f"{path}: roles must be a non-empty mapping")
    roles: dict[str, RoleBinding] = {}
    for role, body in raw.items():
        if role not in ROLE_SPECS:
            known = ", ".join(sorted(ROLE_SPECS))
            raise EnvironmentConfigError(
                f"{path}: unsupported role {role!r}; known roles: {known}"
            )
        if not isinstance(body, dict):
            raise EnvironmentConfigError(f"{path}: role {role!r} must be a mapping")
        _check_keys(path, f"roles.{role}", body, {"machine", "state"})
        machine = body.get("machine")
        state = body.get("state")
        if not isinstance(machine, str) or machine not in machines:
            raise EnvironmentConfigError(
                f"{path}: roles.{role}.machine must name one of: {', '.join(machines)}"
            )
        if not isinstance(state, str) or not state.startswith("/") or "\n" in state:
            raise EnvironmentConfigError(
                f"{path}: roles.{role}.state must be an absolute host path"
            )
        roles[role] = RoleBinding(role=role, machine=machine, state=state)
    return roles


def _parse_storage(path: Path, raw) -> StorageSpec:
    if not isinstance(raw, dict):
        raise EnvironmentConfigError(f"{path}: storage must be a mapping")
    _check_keys(path, "storage", raw, {"backend", "endpoint"})
    backend = raw.get("backend")
    if backend not in {"local", "s3"}:
        raise EnvironmentConfigError(
            f"{path}: storage.backend must be 'local' or 's3'"
        )
    endpoint = raw.get("endpoint", "")
    if not isinstance(endpoint, str):
        raise EnvironmentConfigError(f"{path}: storage.endpoint must be a string")
    return StorageSpec(backend=backend, endpoint=endpoint)
