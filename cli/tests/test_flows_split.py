"""Focused coverage for the issue #100 split of ``cli/flows.py``.

The facade must keep every historical import working, and the four seams
tests patch on ``cli.flows`` must still reach the split implementations.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import cli.flows as flows
from cli._flows import config, install, uninstall, units, update
from cli.flows import _coordinator_unit, _node_unit, probe_llm_endpoint
from cli.hosts import MemoryHost, linux_paths

ROOT = Path(__file__).resolve().parents[2]


def test_named_functions_still_import_from_cli_flows():
    assert callable(probe_llm_endpoint)
    assert callable(_coordinator_unit)
    assert callable(_node_unit)
    assert _coordinator_unit is units._coordinator_unit
    assert _node_unit is units._node_unit


@pytest.mark.parametrize("name", [
    "apply_coordinator", "apply_node", "install_coordinator", "install_node",
    "install_standalone", "invite_node",
    "uninstall_coordinator", "uninstall_node", "update_role",
    "coordinator_packages", "node_packages", "render_coordinator_env",
    "render_node_env", "resolve_llm_config", "apply_llm_to_config_yaml",
    "apply_endpoints_to_config_yaml", "_existing_llm_block",
    "_distro_unsupported", "_check_linux_coordinator", "_guard_urls",
    "_wait_for_coordinator", "_copy_tree", "_repo_root", "_tail",
    "_image_ids_match", "_keep", "_write_node_build_files",
    "_install_coordinator_files", "_install_supervisor_files",
    "_update_coordinator", "_update_node", "_verify_compose_service",
    "_node_task", "EXIT_OK", "EXIT_PRECONDITION", "EXIT_FAILED",
    "EXIT_REBOOT", "SUPERVISOR_IMAGE", "_VERIFY_WAIT_SECONDS",
    "RECORD_HARDWARE", "_WEIGHT_FILE_SUFFIXES", "_deployed_revision",
    "_git_revision", "_run", "_facade",
])
def test_historical_names_are_reexported(name):
    assert hasattr(flows, name), name


def test_implementation_lives_outside_the_facade():
    source = (ROOT / "cli" / "flows.py").read_text()
    assert "def install_coordinator(" not in source
    assert "def update_role(" not in source
    assert "def _coordinator_unit(" not in source
    for module in ("base", "config", "units", "install", "update", "uninstall"):
        assert (ROOT / "cli" / "_flows" / f"{module}.py").is_file()
    assert flows.install_coordinator is install.install_coordinator
    assert flows.update_role is update.update_role
    assert flows.uninstall_node is uninstall.uninstall_node
    assert flows.render_node_env is config.render_node_env


def test_probe_seam_stays_patchable_through_the_facade(monkeypatch):
    seen = []
    monkeypatch.setattr(flows, "probe_llm_endpoint", lambda url, timeout=2.0: seen.append(url) or True)
    host = MemoryHost(os_name="linux", distro="ubuntu", ips=["10.0.0.5"])
    state = {
        "node_id": "prep-1",
        "coordinator_url": "http://10.0.0.5:8000/api/v1",
        "coordinator_id": "coord-fixed",
        "node_api_key": "node-secret",
        "operator_api_key": "operator-secret",
        "queues": ["prep"],
        "redis": {"host": "10.0.0.5", "port": 6379},
        "llm": {"base_url": "http://127.0.0.1:8081/v1"},
    }
    result = flows.install_node(host, state, None, [])
    assert result["code"] == flows.EXIT_OK
    assert seen == ["http://127.0.0.1:8081/v1"]


def test_git_and_run_seams_reach_the_split_update(monkeypatch, tmp_path):
    (tmp_path / "cli").mkdir()
    (tmp_path / "cli" / "flows.py").write_text("# cli\n")
    (tmp_path / "coordinator").mkdir()
    (tmp_path / "coordinator" / "main.py").write_text("MAIN = 'new'\n")
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "coordinator.Dockerfile").write_text("# Dockerfile\n")
    (tmp_path / "package_contract").mkdir()
    (tmp_path / "package_contract" / "contract.py").write_text("CONTRACT = 'new'\n")

    calls = []

    def fake_run(argv):
        calls.append(argv)
        if "ps" in argv and "-q" in argv:
            return subprocess.CompletedProcess(argv, 0, "cid\n", "")
        if "inspect" in argv or "images" in argv:
            return subprocess.CompletedProcess(argv, 0, "sha256:" + "a" * 64 + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "patched-rev")
    monkeypatch.setattr(flows, "_run", fake_run)
    host = MemoryHost()
    coordinator_state = {
        "api_url": "http://127.0.0.1:8000/api/v1",
        "redis_bind": "127.0.0.1",
        "redis_advertise": "127.0.0.1",
        "coordinator_id": "coord-fixed",
        "operator_api_key": "",
        "s3_endpoint": "",
    }
    assert flows.install_coordinator(host, coordinator_state, [])["code"] == flows.EXIT_OK
    result = flows.update_role(host, str(tmp_path), "coordinator", [])
    assert result["code"] == flows.EXIT_OK
    assert host.read(linux_paths()["coordinator_prefix"] + "/REVISION") == "patched-rev"
    assert any(argv[:2] == ["docker", "compose"] for argv in calls)
