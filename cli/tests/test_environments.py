from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import cli.main as cli_main
from cli._flows.environment import (
    apply_environment,
    deploy_environment,
    plan_environment,
    sanitize_output,
    smoke_environment,
    status_environment,
)
from cli._flows.base import EXIT_FAILED, EXIT_OK, EXIT_PRECONDITION
from cli.environments import (
    EnvironmentConfigError,
    load_environment,
    load_environment_file,
)

ROOT = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
OLD = "b" * 40


def _result(code=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _write_manifest(root: Path, alias: str, data: dict) -> Path:
    import yaml

    path = root / "docs" / "operations" / "environments" / f"{alias}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def _distributed_manifest(alias="dev"):
    return {
        "alias": alias,
        "machines": {
            "vps": {"repo": "/repos/audiobook"},
            "5060": {"repo": "/repos/audiobook"},
        },
        "roles": {
            "node": {"machine": "5060", "state": "/etc/audiobook/node.yaml"},
            "coordinator": {
                "machine": "vps",
                "state": "/etc/audiobook/coordinator.yaml",
            },
        },
        "storage": {"backend": "s3"},
    }


def _load_distributed(tmp_path: Path, alias="dev"):
    path = _write_manifest(tmp_path, alias, _distributed_manifest(alias))
    return load_environment_file(path, expected_alias=alias)


def _source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "cli").mkdir(parents=True)
    (source / "cli" / "flows.py").write_text("# cli\n")
    return source


class FakeCluster:
    def __init__(self, *, fail_update=None, keep_node_revision=None):
        self.revisions = {
            "vps": {"coordinator": OLD},
            "5060": {"node": OLD},
        }
        self.fail_update = fail_update
        self.keep_node_revision = keep_node_revision
        self.calls: list[tuple[str, str]] = []

    def run(self, host, command):
        self.calls.append((host, command))
        if "worktree prune" in command and "rev-parse HEAD" in command:
            return _result(0, COMMIT + "\n")
        if "coordinator update" in command:
            self.revisions[host]["coordinator"] = COMMIT
            if self.fail_update == "coordinator":
                return _result(3, "", "API_KEY_OPERATOR=super-secret-value\n")
            return _result(0, "coordinator updated\n")
        if "node update" in command:
            if self.fail_update == "node":
                self.revisions[host]["node"] = OLD
                return _result(
                    3,
                    "",
                    "REDIS_PASSWORD=hunter2\nAuthorization: Bearer tok123\nnode build failed\n",
                )
            if self.keep_node_revision is None:
                self.revisions[host]["node"] = COMMIT
            return _result(0, "node updated\n")
        if "coordinator apply" in command:
            if self.fail_update == "coordinator-apply":
                return _result(3, "", "apply failed\n")
            return _result(0, "coordinator applied\n")
        if "node apply" in command:
            if self.fail_update == "node-apply":
                return _result(3, "", "apply failed\n")
            return _result(0, "node applied\n")
        if command.startswith("cat ") and command.endswith("/REVISION"):
            role = "coordinator" if "/coordinator/REVISION" in command else "node"
            revision = self.revisions[host].get(role) or ""
            if not revision:
                return _result(1, "", "No such file")
            return _result(0, revision + "\n")
        if command.startswith("systemctl is-active"):
            return _result(0, "active\n")
        if command.startswith("cid=$(docker compose"):
            return _result(0, "running\n")
        if command.startswith("docker inspect"):
            return _result(0, "running\n")
        if "accept-dev.sh" in command:
            return _result(0, "health ok\n")
        raise AssertionError(f"unexpected remote command: {command!r}")


def test_manifest_example_and_validation_rules(tmp_path):
    example = load_environment_file(ROOT / "docs/operations/environments/example.yaml")
    assert example.alias == "dev"
    assert example.storage.backend == "s3"
    assert [b.role for b in example.ordered_bindings()] == ["coordinator", "node"]

    local_multi = _distributed_manifest()
    local_multi["storage"] = {"backend": "local"}
    with pytest.raises(EnvironmentConfigError, match="storage.backend must be 's3'"):
        load_environment_file(_write_manifest(tmp_path, "dev", local_multi))

    file_endpoint = _distributed_manifest()
    file_endpoint["storage"] = {"backend": "s3", "endpoint": "file:///tmp/store"}
    with pytest.raises(EnvironmentConfigError, match="file://"):
        load_environment_file(_write_manifest(tmp_path, "dev", file_endpoint))

    standalone = {
        "alias": "solo",
        "machines": {"box": {"repo": "/repos/audiobook"}},
        "roles": {
            "coordinator": {"machine": "box", "state": "/etc/audiobook/coordinator.yaml"},
            "node": {"machine": "box", "state": "/etc/audiobook/node.yaml"},
        },
        "storage": {"backend": "local"},
    }
    solo = load_environment_file(_write_manifest(tmp_path, "solo", standalone))
    assert solo.storage.backend == "local"
    assert [b.role for b in solo.ordered_bindings()] == ["coordinator", "node"]

    bad_role = _distributed_manifest()
    bad_role["roles"]["worker"] = {"machine": "vps", "state": "/etc/audiobook/w.yaml"}
    with pytest.raises(EnvironmentConfigError, match="unsupported role"):
        load_environment_file(_write_manifest(tmp_path, "dev", bad_role))

    missing_machine = _distributed_manifest()
    missing_machine["roles"]["node"]["machine"] = "ghost"
    with pytest.raises(EnvironmentConfigError, match="roles.node.machine"):
        load_environment_file(_write_manifest(tmp_path, "dev", missing_machine))

    relative_state = _distributed_manifest()
    relative_state["roles"]["node"]["state"] = "node.yaml"
    with pytest.raises(EnvironmentConfigError, match="absolute host path"):
        load_environment_file(_write_manifest(tmp_path, "dev", relative_state))

    secret_field = _distributed_manifest()
    secret_field["roles"]["node"]["api_key"] = "do-not-store"
    with pytest.raises(EnvironmentConfigError, match="unknown key"):
        load_environment_file(_write_manifest(tmp_path, "dev", secret_field))

    mismatch = _write_manifest(tmp_path, "dev", _distributed_manifest("other"))
    with pytest.raises(EnvironmentConfigError, match="does not match"):
        load_environment_file(mismatch, expected_alias="dev")

    with pytest.raises(EnvironmentConfigError, match="no environment manifest"):
        load_environment("missing", root=tmp_path)


def test_plan_resolves_role_order_and_commands(tmp_path):
    env = _load_distributed(tmp_path)
    messages = []
    payload = plan_environment(env, messages)
    assert payload["code"] == EXIT_OK
    assert payload["deploy_order"] == ["vps/coordinator", "5060/node"]
    assert payload["bindings"][0]["role"] == "coordinator"
    assert payload["bindings"][1]["role"] == "node"
    assert "coordinator apply --state /etc/audiobook/coordinator.yaml" in payload["bindings"][0]["apply_command"]
    assert "node update --source" in payload["bindings"][1]["deploy_command"]
    assert payload["steps"][0]["action"] == "checkout"
    assert any("roles: vps/coordinator, 5060/node" in line for line in messages)


def test_plan_single_machine_checks_out_once(tmp_path):
    data = {
        "alias": "solo",
        "machines": {"box": {"repo": "/repos/audiobook"}},
        "roles": {
            "node": {"machine": "box", "state": "/etc/audiobook/node.yaml"},
            "coordinator": {"machine": "box", "state": "/etc/audiobook/coordinator.yaml"},
        },
        "storage": {"backend": "local"},
    }
    env = load_environment_file(_write_manifest(tmp_path, "solo", data))
    payload = plan_environment(env, [])
    checkouts = [step for step in payload["steps"] if step["action"] == "checkout"]
    assert len(checkouts) == 1
    assert payload["deploy_order"] == ["box/coordinator", "box/node"]


def test_apply_delegates_apply_commands_in_role_order(tmp_path):
    env = _load_distributed(tmp_path)
    cluster = FakeCluster()
    messages = []
    payload = apply_environment(
        env,
        _source(tmp_path),
        messages,
        transport=cluster,
        commit=COMMIT,
        force=True,
    )
    assert payload["code"] == EXIT_OK
    apply_calls = [
        (host, command)
        for host, command in cluster.calls
        if " coordinator apply " in command or " node apply " in command
    ]
    assert [host for host, _ in apply_calls] == ["vps", "5060"]
    assert "coordinator apply --state /etc/audiobook/coordinator.yaml --force" in apply_calls[0][1]
    assert "node apply --state /etc/audiobook/node.yaml --force" in apply_calls[1][1]
    checkouts = [call for call in cluster.calls if "worktree prune" in call[1]]
    assert [host for host, _ in checkouts] == ["vps", "5060"]


def test_deploy_updates_all_roles_and_runs_smoke_without_pytest(tmp_path):
    env = _load_distributed(tmp_path)
    cluster = FakeCluster()
    messages = []
    payload = deploy_environment(
        env,
        _source(tmp_path),
        messages,
        transport=cluster,
        commit=COMMIT,
    )
    assert payload["code"] == EXIT_OK
    updates = [
        host
        for host, command in cluster.calls
        if "coordinator update" in command or "node update" in command
    ]
    assert updates == ["vps", "5060"]
    assert payload["revisions"] == {
        "vps": {"coordinator": COMMIT},
        "5060": {"node": COMMIT},
    }
    assert payload["mixed_revisions"] is False
    assert len(payload["checks"]) == 7
    assert all(check["ok"] for check in payload["checks"])
    assert all("pytest" not in command for _, command in cluster.calls)
    assert any("deployed dev at " + COMMIT in line for line in messages)


def test_deploy_stops_on_failure_and_reports_sanitized_issue_fields(tmp_path):
    env = _load_distributed(tmp_path)
    cluster = FakeCluster(fail_update="node")
    messages = []
    payload = deploy_environment(
        env,
        _source(tmp_path),
        messages,
        transport=cluster,
        commit=COMMIT,
    )
    assert payload["code"] == EXIT_FAILED
    failure = payload["failure"]
    assert failure["environment"] == "dev"
    assert failure["host"] == "5060"
    assert failure["role"] == "node"
    assert failure["commit"] == COMMIT
    assert "node update" in failure["command"]
    assert failure["expected"] == "exit 0"
    assert failure["actual"] == "exit 3"
    assert "[REDACTED]" in failure["output"]
    for secret in ("super-secret-value", "hunter2", "tok123"):
        assert secret not in failure["output"]
        assert secret not in " ".join(messages)
    assert failure["revisions"] == {
        "vps": {"coordinator": COMMIT},
        "5060": {"node": OLD},
    }
    assert payload["mixed_revisions"] is True
    assert any("mixed revisions" in line for line in messages)
    assert not any("accept-dev.sh" in command for _, command in cluster.calls)


def test_deploy_checkout_failure_stops_before_later_roles(tmp_path):
    env = _load_distributed(tmp_path)

    def handler(host, command):
        if host == "5060" and "worktree prune" in command:
            return _result(1, "", "fatal: cannot create worktree\n")
        return FakeCluster().run(host, command)

    calls = []

    class Transport:
        def run(self, host, command):
            calls.append((host, command))
            return handler(host, command)

    messages = []
    payload = deploy_environment(
        env,
        _source(tmp_path),
        messages,
        transport=Transport(),
        commit=COMMIT,
    )
    assert payload["code"] == EXIT_FAILED
    assert payload["failure"]["host"] == "5060"
    assert payload["failure"]["role"] == "node"
    assert "fatal: cannot create worktree" in payload["failure"]["output"]
    assert not any("node update" in command for _, command in calls)
    assert not any("node apply" in command for _, command in calls)


def test_deploy_reports_mixed_revisions_after_smoke_mismatch(tmp_path):
    env = _load_distributed(tmp_path)
    cluster = FakeCluster(keep_node_revision=OLD)
    messages = []
    payload = deploy_environment(
        env,
        _source(tmp_path),
        messages,
        transport=cluster,
        commit=COMMIT,
    )
    assert payload["code"] == EXIT_FAILED
    assert payload["mixed_revisions"] is True
    assert payload["revisions"]["vps"]["coordinator"] == COMMIT
    assert payload["revisions"]["5060"]["node"] == OLD
    assert payload["failure"]["host"] == "5060"
    assert payload["failure"]["role"] == "node"
    assert payload["failure"]["expected"].startswith("revision ")
    assert payload["failure"]["actual"] == OLD
    assert any("mixed revisions" in line for line in messages)


def test_deploy_refuses_dirty_source_checkout(tmp_path):
    source = _source(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "add", "-A"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=source, check=True)
    (source / "uncommitted.txt").write_text("dirty\n")
    cluster = FakeCluster()
    env = _load_distributed(tmp_path)
    messages = []
    payload = deploy_environment(
        env,
        source,
        messages,
        transport=cluster,
        commit=None,
    )
    assert payload["code"] == EXIT_PRECONDITION
    assert any("uncommitted changes" in line for line in messages)
    assert cluster.calls == []


def test_status_and_smoke_report_mixed_revisions_and_failures(tmp_path):
    env = _load_distributed(tmp_path)
    cluster = FakeCluster(keep_node_revision=OLD)
    cluster.revisions["vps"]["coordinator"] = COMMIT
    messages = []
    status = status_environment(env, messages, transport=cluster)
    assert status["code"] == EXIT_OK
    assert status["revisions"]["vps"]["coordinator"] == COMMIT
    assert status["revisions"]["5060"]["node"] == OLD
    assert status["mixed_revisions"] is True
    assert any("mixed revisions" in line for line in messages)

    smoke = smoke_environment(env, [], transport=cluster, commit=COMMIT)
    assert smoke["code"] == EXIT_FAILED
    assert smoke["failure"]["environment"] == "dev"
    assert smoke["mixed_revisions"] is True


def test_sanitize_output_redacts_secret_assignments_and_bearers():
    text = (
        "API_KEY_OPERATOR=abc123\n"
        "REDIS_PASSWORD=pw-value\n"
        "Authorization: Bearer tok-value\n"
        "ordinary failure line\n"
    )
    cleaned = sanitize_output(text)
    assert "abc123" not in cleaned
    assert "pw-value" not in cleaned
    assert "tok-value" not in cleaned
    assert "[REDACTED]" in cleaned
    assert "ordinary failure line" in cleaned


def test_cli_env_deploy_emits_json_payload(tmp_path, monkeypatch, capsys):
    env = _load_distributed(tmp_path)
    monkeypatch.setattr(cli_main, "load_environment", lambda alias: env)
    cluster = FakeCluster()
    code = cli_main.main(
        [
            "env",
            "deploy",
            "--env",
            "dev",
            "--source",
            str(_source(tmp_path)),
            "--commit",
            COMMIT,
            "--json",
        ],
        transport=cluster,
    )
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["environment"] == "dev"
    assert payload["revisions"]["vps"]["coordinator"] == COMMIT
    assert payload["revisions"]["5060"]["node"] == COMMIT


def test_cli_env_plan_reports_missing_manifest(capsys):
    code = cli_main.main(["env", "plan", "--env", "definitely-missing"])
    assert code == EXIT_PRECONDITION
    assert "no environment manifest" in capsys.readouterr().out
