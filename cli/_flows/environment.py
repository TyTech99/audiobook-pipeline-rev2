"""Repository-owned environment planning, apply, deploy, status, and smoke flows.

These flows operate on an ``Environment`` manifest and reach each machine
through a transport seam. Real runs use SSH aliases from the manifest; tests
inject a recording transport. The per-host work still delegates to the existing
``audiobookctl`` apply/update flows on the target machine.
"""
from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from cli._flows.base import EXIT_FAILED, EXIT_OK, EXIT_PRECONDITION
from cli.environments import (
    ROLE_SPECS,
    Environment,
    MachineSpec,
    RoleBinding,
)
from cli.transport import SshTransport

_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_SECRET_PAIR_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:PASSWORD|SECRET|TOKEN|API_KEY|ACCESS_KEY)[A-Z0-9_]*)"
    r"\s*([=:])\s*(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")


def sanitize_output(text: str, limit: int = 1000) -> str:
    text = _SECRET_PAIR_RE.sub(r"\1\2[REDACTED]", text or "")
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    flat = " | ".join(line.strip() for line in text.splitlines() if line.strip())
    return flat[-limit:]


def _combined_output(result: subprocess.CompletedProcess) -> str:
    stdout = result.stdout or ""
    stderr = result.stderr or ""
    return "\n".join(part for part in (stderr, stdout) if part)


def _run(transport, host: str, command: str) -> subprocess.CompletedProcess:
    try:
        return transport.run(host, command)
    except Exception as exc:  # noqa: BLE001 - transport failure is a deploy failure
        return subprocess.CompletedProcess(["ssh", host, command], 255, "", str(exc))


def _local_git(source: Path, args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(source), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _resolve_commit(source, commit: str | None, messages: list[str]) -> str | None:
    source_path = Path(source).resolve()
    if not (source_path / "cli" / "flows.py").is_file():
        messages.append(f"source is not the repo checkout: {source}")
        return None
    if commit is not None:
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            messages.append(f"commit must be a 7-40 character hex revision: {commit}")
            return None
        return commit.lower()
    status = _local_git(source_path, ["status", "--porcelain"])
    if status.returncode != 0:
        messages.append("source checkout status failed: " + sanitize_output(_combined_output(status)))
        return None
    if status.stdout.strip():
        messages.append("source checkout has uncommitted changes; commit or remove them before deploy")
        return None
    head = _local_git(source_path, ["rev-parse", "HEAD"])
    revision = (head.stdout or "").strip()
    if head.returncode != 0 or not _COMMIT_RE.fullmatch(revision):
        messages.append("source checkout has no readable HEAD commit")
        return None
    return revision.lower()


def _revision_matches(actual: str | None, expected: str) -> bool:
    if not actual:
        return False
    if len(expected) >= 40:
        return actual == expected
    return actual.startswith(expected)


def _worktree_path(machine: MachineSpec, commit: str) -> str:
    return machine.repo.rstrip("/") + "/.worktrees/deploy-" + commit[:12]


def _prepare_checkout_command(machine: MachineSpec, commit: str) -> tuple[str, str]:
    worktree = _worktree_path(machine, commit)
    script = "\n".join(
        [
            "set -eu",
            f"repo={shlex.quote(machine.repo)}",
            f"wt={shlex.quote(worktree)}",
            f"sha={shlex.quote(commit)}",
            'git -C "$repo" fetch origin',
            'git -C "$repo" worktree prune',
            'if [ -d "$wt" ]; then',
            '  git -C "$wt" checkout --force --detach "$sha"',
            "else",
            '  mkdir -p "$repo/.worktrees"',
            '  git -C "$repo" worktree add --detach "$wt" "$sha"',
            "fi",
            'git -C "$wt" rev-parse HEAD',
        ]
    )
    return script + "\n", worktree


def _remote_cli_command(worktree: str, args: list[str]) -> str:
    cli_args = " ".join(shlex.quote(arg) for arg in args)
    return (
        f"cd {shlex.quote(worktree)} && "
        f"sudo env PYTHONPATH={shlex.quote(worktree)} python3 -m cli {cli_args}"
    )


def _format_revisions(revisions: dict) -> str:
    parts = []
    for host, roles in revisions.items():
        for role, revision in roles.items():
            parts.append(f"{host}/{role}={revision or 'unavailable'}")
    return ", ".join(parts) if parts else "none"


def _mixed_revisions(revisions: dict) -> tuple[bool, bool]:
    values = []
    missing = False
    for roles in revisions.values():
        for revision in roles.values():
            if revision:
                values.append(revision)
            else:
                missing = True
    return len(set(values)) > 1, missing


def _read_revisions(env: Environment, transport) -> dict:
    revisions: dict = {}
    for alias in env.machines:
        bindings = env.bindings_for_machine(alias)
        if not bindings:
            continue
        revisions[alias] = {}
        for binding in bindings:
            spec = ROLE_SPECS[binding.role]
            path = spec.prefix + "/REVISION"
            result = _run(transport, alias, f"cat {shlex.quote(path)}")
            stdout = (result.stdout or "").strip()
            if result.returncode == 0 and stdout:
                revisions[alias][binding.role] = stdout.splitlines()[-1].strip()
            else:
                revisions[alias][binding.role] = None
    return revisions


def _failure(
    env: Environment,
    host: str,
    role: str,
    commit: str,
    command: str,
    expected: str,
    actual: str,
    output: str,
    revisions: dict,
) -> dict:
    return {
        "environment": env.alias,
        "host": host,
        "role": role,
        "commit": commit,
        "command": command,
        "expected": expected,
        "actual": actual,
        "output": sanitize_output(output),
        "revisions": revisions,
    }


def _append_failure(messages: list[str], payload: dict) -> None:
    failure = payload["failure"]
    messages.append("deployment automation failed")
    for key in (
        "environment",
        "host",
        "role",
        "commit",
        "command",
        "expected",
        "actual",
        "output",
    ):
        value = failure.get(key)
        if value not in (None, ""):
            messages.append(f"{key}: {value}")
    revisions = failure.get("revisions") or {}
    messages.append("revisions: " + _format_revisions(revisions))
    mixed, _ = _mixed_revisions(revisions)
    if mixed:
        messages.append("mixed revisions: " + _format_revisions(revisions))


def _append_revisions(messages: list[str], revisions: dict, mixed: bool) -> None:
    messages.append("revisions: " + _format_revisions(revisions))
    if mixed:
        messages.append("mixed revisions: " + _format_revisions(revisions))


def _append_check_summary(messages: list[str], checks: list[dict]) -> None:
    for check in checks:
        messages.append(
            f"smoke {check['host']}/{check['role']} {check['name']}: "
            f"{check['actual']}"
        )


def plan_environment(env: Environment, messages: list[str]) -> dict:
    deploy_order = [f"{binding.machine}/{binding.role}" for binding in env.ordered_bindings()]
    bindings_payload = []
    steps = []
    seen_machines: set[str] = set()

    for binding in env.ordered_bindings():
        machine = env.machines[binding.machine]
        spec = ROLE_SPECS[binding.role]
        if binding.machine not in seen_machines:
            seen_machines.add(binding.machine)
            worktree = machine.repo.rstrip("/") + "/.worktrees/deploy-<commit>"
            steps.append(
                {
                    "host": binding.machine,
                    "role": "machine",
                    "action": "checkout",
                    "command": (
                        f"git -C {shlex.quote(machine.repo)} fetch origin && "
                        f"git -C {shlex.quote(machine.repo)} worktree add --detach "
                        f"{shlex.quote(worktree)} <commit>"
                    ),
                }
            )
        worktree = machine.repo.rstrip("/") + "/.worktrees/deploy-<commit>"
        apply_command = _remote_cli_command(
            worktree, [*spec.apply_argv, "--state", binding.state]
        )
        deploy_command = _remote_cli_command(
            worktree, [*spec.update_argv, "--source", worktree]
        )
        bindings_payload.append(
            {
                "role": binding.role,
                "host": binding.machine,
                "state": binding.state,
                "apply_command": apply_command,
                "deploy_command": deploy_command,
            }
        )
        steps.append(
            {
                "host": binding.machine,
                "role": binding.role,
                "action": "apply",
                "command": apply_command,
            }
        )
        steps.append(
            {
                "host": binding.machine,
                "role": binding.role,
                "action": "deploy",
                "command": deploy_command,
            }
        )

    messages.append(
        f"environment {env.alias}: storage={env.storage.backend}; "
        f"roles: {', '.join(deploy_order)}"
    )
    for entry in bindings_payload:
        messages.append(
            f"{entry['host']}/{entry['role']}: state={entry['state']}; "
            f"apply: {entry['apply_command']}; deploy: {entry['deploy_command']}"
        )
    return {
        "code": EXIT_OK,
        "environment": env.alias,
        "storage": {"backend": env.storage.backend, "endpoint": env.storage.endpoint},
        "deploy_order": deploy_order,
        "bindings": bindings_payload,
        "steps": steps,
    }


def _checkout(
    machine: MachineSpec,
    commit: str,
    transport,
    role_label: str,
) -> tuple[str | None, str | None, dict | None]:
    command, worktree = _prepare_checkout_command(machine, commit)
    result = _run(transport, machine.alias, command)
    if result.returncode != 0:
        return None, None, {
            "host": machine.alias,
            "role": role_label,
            "command": command,
            "expected": f"detached worktree at {commit}",
            "actual": f"exit {result.returncode}",
            "output": _combined_output(result),
        }
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    resolved = lines[-1] if lines else ""
    if not _revision_matches(resolved, commit):
        return None, None, {
            "host": machine.alias,
            "role": role_label,
            "command": command,
            "expected": f"detached worktree at {commit}",
            "actual": resolved or "no revision returned",
            "output": _combined_output(result),
        }
    return worktree, resolved, None


def _mutate_environment(
    env: Environment,
    action: str,
    source,
    messages: list[str],
    transport=None,
    commit: str | None = None,
    force: bool = False,
) -> dict:
    transport = transport or SshTransport()
    resolved_commit = _resolve_commit(source, commit, messages)
    if resolved_commit is None:
        return {
            "code": EXIT_PRECONDITION,
            "environment": env.alias,
            "changed": False,
        }

    worktrees: dict[str, str] = {}
    results: list[dict] = []
    for binding in env.ordered_bindings():
        host = binding.machine
        machine = env.machines[host]
        spec = ROLE_SPECS[binding.role]

        if host not in worktrees:
            role_label = "+".join(
                item.role for item in env.bindings_for_machine(host)
            )
            worktree, machine_commit, error = _checkout(
                machine, resolved_commit, transport, role_label
            )
            if error is not None:
                revisions = _read_revisions(env, transport)
                mixed, _ = _mixed_revisions(revisions)
                failure = _failure(
                    env,
                    error["host"],
                    error["role"],
                    resolved_commit,
                    error["command"],
                    error["expected"],
                    error["actual"],
                    error["output"],
                    revisions,
                )
                payload = {
                    "code": EXIT_FAILED,
                    "environment": env.alias,
                    "commit": resolved_commit,
                    "results": results,
                    "revisions": revisions,
                    "mixed_revisions": mixed,
                    "failure": failure,
                }
                messages.append(f"{action} failed")
                _append_failure(messages, payload)
                return payload
            if len(resolved_commit) < 40 and machine_commit:
                resolved_commit = machine_commit
            worktrees[host] = worktree

        if action == "apply":
            args = [*spec.apply_argv, "--state", binding.state]
            if force:
                args.append("--force")
        else:
            args = [*spec.update_argv, "--source", worktrees[host]]
        command = _remote_cli_command(worktrees[host], args)
        result = _run(transport, host, command)
        results.append(
            {
                "host": host,
                "role": binding.role,
                "action": action,
                "command": command,
                "exit_code": result.returncode,
            }
        )
        if result.returncode != 0:
            revisions = _read_revisions(env, transport)
            mixed, _ = _mixed_revisions(revisions)
            failure = _failure(
                env,
                host,
                binding.role,
                resolved_commit,
                command,
                "exit 0",
                f"exit {result.returncode}",
                _combined_output(result),
                revisions,
            )
            payload = {
                "code": EXIT_FAILED,
                "environment": env.alias,
                "commit": resolved_commit,
                "results": results,
                "revisions": revisions,
                "mixed_revisions": mixed,
                "failure": failure,
            }
            messages.append(f"{action} failed")
            _append_failure(messages, payload)
            return payload
        messages.append(f"{host}/{binding.role}: {action} exited 0")

    if action == "deploy":
        checks, failed_check = _run_smoke_checks(
            env, transport, resolved_commit, worktrees=worktrees
        )
        revisions = _read_revisions(env, transport)
        mixed, _ = _mixed_revisions(revisions)
        if failed_check is not None:
            failure = _failure(
                env,
                failed_check["host"],
                failed_check["role"],
                resolved_commit,
                failed_check["command"],
                failed_check["expected"],
                failed_check["actual"],
                failed_check["output"],
                revisions,
            )
            payload = {
                "code": EXIT_FAILED,
                "environment": env.alias,
                "commit": resolved_commit,
                "results": results,
                "checks": checks,
                "revisions": revisions,
                "mixed_revisions": mixed,
                "failure": failure,
            }
            messages.append("smoke failed; deploy stopped")
            _append_failure(messages, payload)
            return payload
        values = [
            revision
            for roles in revisions.values()
            for revision in roles.values()
        ]
        if not values or any(
            not _revision_matches(revision, resolved_commit)
            for revision in values
        ):
            failure = _failure(
                env,
                "all",
                "all",
                resolved_commit,
                "read deployed revisions",
                f"all roles at {resolved_commit}",
                _format_revisions(revisions),
                "",
                revisions,
            )
            payload = {
                "code": EXIT_FAILED,
                "environment": env.alias,
                "commit": resolved_commit,
                "results": results,
                "checks": checks,
                "revisions": revisions,
                "mixed_revisions": mixed,
                "failure": failure,
            }
            messages.append("deploy verification failed")
            _append_failure(messages, payload)
            return payload
        payload = {
            "code": EXIT_OK,
            "environment": env.alias,
            "commit": resolved_commit,
            "results": results,
            "checks": checks,
            "revisions": revisions,
            "mixed_revisions": mixed,
        }
        messages.append(f"deployed {env.alias} at {resolved_commit}")
        _append_check_summary(messages, checks)
        _append_revisions(messages, revisions, mixed)
        return payload

    revisions = _read_revisions(env, transport)
    mixed, _ = _mixed_revisions(revisions)
    payload = {
        "code": EXIT_OK,
        "environment": env.alias,
        "changed": True,
        "commit": resolved_commit,
        "results": results,
        "revisions": revisions,
        "mixed_revisions": mixed,
    }
    messages.append(f"applied {env.alias} from {resolved_commit}")
    _append_revisions(messages, revisions, mixed)
    return payload


def apply_environment(
    env: Environment,
    source,
    messages: list[str],
    transport=None,
    commit: str | None = None,
    force: bool = False,
) -> dict:
    return _mutate_environment(
        env,
        "apply",
        source,
        messages,
        transport=transport,
        commit=commit,
        force=force,
    )


def deploy_environment(
    env: Environment,
    source,
    messages: list[str],
    transport=None,
    commit: str | None = None,
) -> dict:
    return _mutate_environment(
        env,
        "deploy",
        source,
        messages,
        transport=transport,
        commit=commit,
    )


def _run_smoke_checks(
    env: Environment,
    transport,
    commit: str | None,
    worktrees: dict[str, str] | None = None,
) -> tuple[list[dict], dict | None]:
    checks: list[dict] = []

    def record(
        binding: RoleBinding,
        name: str,
        command: str,
        expected: str,
        actual: str,
        output: str,
        ok: bool,
    ) -> None:
        checks.append(
            {
                "host": binding.machine,
                "role": binding.role,
                "name": name,
                "command": command,
                "expected": expected,
                "actual": actual,
                "output": sanitize_output(output),
                "ok": ok,
            }
        )

    for binding in env.ordered_bindings():
        spec = ROLE_SPECS[binding.role]
        machine = env.machines[binding.machine]

        command = f"cat {shlex.quote(spec.prefix + '/REVISION')}"
        result = _run(transport, binding.machine, command)
        stdout = (result.stdout or "").strip()
        actual = stdout.splitlines()[-1].strip() if stdout else (
            f"exit {result.returncode}" if result.returncode else "missing"
        )
        expected = f"revision {commit}" if commit else "REVISION present"
        ok = (
            result.returncode == 0
            and actual != "missing"
            and (commit is None or _revision_matches(actual, commit))
        )
        record(
            binding,
            "revision",
            command,
            expected,
            actual,
            _combined_output(result),
            ok,
        )
        if not ok:
            return checks, checks[-1]

        command = f"systemctl is-active {shlex.quote(spec.unit)}"
        result = _run(transport, binding.machine, command)
        service = (result.stdout or "").strip() or f"exit {result.returncode}"
        ok = result.returncode == 0 and service == "active"
        record(
            binding,
            "service",
            command,
            "active",
            service,
            _combined_output(result),
            ok,
        )
        if not ok:
            return checks, checks[-1]

        if binding.role == "coordinator":
            compose = shlex.quote(spec.prefix + "/docker-compose.dev.yml")
            command = (
                f"cid=$(docker compose -f {compose} ps -q coordinator | head -n 1); "
                'if [ -n "$cid" ]; then docker inspect --format "{{.State.Status}}" "$cid"; '
                "else echo missing; fi"
            )
            result = _run(transport, binding.machine, command)
            status = (result.stdout or "").strip().splitlines()[-1].strip() if (result.stdout or "").strip() else f"exit {result.returncode}"
            ok = result.returncode == 0 and status == "running"
            record(
                binding,
                "container",
                command,
                "running",
                status,
                _combined_output(result),
                ok,
            )
            if not ok:
                return checks, checks[-1]

            checkout = (worktrees or {}).get(binding.machine)
            if not checkout:
                checkout = _worktree_path(machine, commit) if commit else machine.repo
            inner = (
                "set -a; . /etc/audiobook/coordinator.env; set +a; "
                f"cd {shlex.quote(checkout)} && ./deploy/accept-dev.sh"
            )
            command = "sudo sh -c " + shlex.quote(inner)
            result = _run(transport, binding.machine, command)
            actual = f"exit {result.returncode}"
            ok = result.returncode == 0
            record(
                binding,
                "accept",
                command,
                "exit 0",
                actual,
                _combined_output(result),
                ok,
            )
            if not ok:
                return checks, checks[-1]
        else:
            command = "docker inspect --format '{{.State.Status}}' audiobook-supervisor"
            result = _run(transport, binding.machine, command)
            status = (result.stdout or "").strip().splitlines()[-1].strip() if (result.stdout or "").strip() else f"exit {result.returncode}"
            ok = result.returncode == 0 and status == "running"
            record(
                binding,
                "container",
                command,
                "running",
                status,
                _combined_output(result),
                ok,
            )
            if not ok:
                return checks, checks[-1]

    return checks, None


def smoke_environment(
    env: Environment,
    messages: list[str],
    transport=None,
    commit: str | None = None,
) -> dict:
    transport = transport or SshTransport()
    checks, failed_check = _run_smoke_checks(env, transport, commit)
    revisions = _read_revisions(env, transport)
    mixed, _ = _mixed_revisions(revisions)
    if failed_check is not None:
        failure = _failure(
            env,
            failed_check["host"],
            failed_check["role"],
            commit or "",
            failed_check["command"],
            failed_check["expected"],
            failed_check["actual"],
            failed_check["output"],
            revisions,
        )
        payload = {
            "code": EXIT_FAILED,
            "environment": env.alias,
            "commit": commit,
            "checks": checks,
            "revisions": revisions,
            "mixed_revisions": mixed,
            "failure": failure,
        }
        messages.append("smoke failed")
        _append_failure(messages, payload)
        return payload
    messages.append(f"smoke checks passed: {len(checks)}")
    _append_check_summary(messages, checks)
    _append_revisions(messages, revisions, mixed)
    return {
        "code": EXIT_OK,
        "environment": env.alias,
        "commit": commit,
        "checks": checks,
        "revisions": revisions,
        "mixed_revisions": mixed,
    }


def status_environment(
    env: Environment,
    messages: list[str],
    transport=None,
) -> dict:
    transport = transport or SshTransport()
    revisions = _read_revisions(env, transport)
    services: dict = {}
    errors: list[dict] = []
    for binding in env.ordered_bindings():
        spec = ROLE_SPECS[binding.role]
        command = f"systemctl is-active {shlex.quote(spec.unit)}"
        result = _run(transport, binding.machine, command)
        stdout = (result.stdout or "").strip()
        actual = stdout or f"exit {result.returncode}"
        services.setdefault(binding.machine, {})[binding.role] = actual
        if result.returncode == 255:
            errors.append(
                {
                    "host": binding.machine,
                    "role": binding.role,
                    "command": command,
                    "output": sanitize_output(_combined_output(result)),
                }
            )
    mixed, _ = _mixed_revisions(revisions)
    messages.append(f"environment {env.alias} status")
    for binding in env.ordered_bindings():
        revision = revisions.get(binding.machine, {}).get(binding.role) or "unavailable"
        service = services.get(binding.machine, {}).get(binding.role) or "unknown"
        messages.append(
            f"{binding.machine}/{binding.role}: revision={revision} service={service}"
        )
    _append_revisions(messages, revisions, mixed)
    code = EXIT_FAILED if errors else EXIT_OK
    payload = {
        "code": code,
        "environment": env.alias,
        "revisions": revisions,
        "services": services,
        "mixed_revisions": mixed,
    }
    if errors:
        payload["errors"] = errors
        for error in errors:
            messages.append(
                f"status error on {error['host']}/{error['role']}: {error['output']}"
            )
    return payload
