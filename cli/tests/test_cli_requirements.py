from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_cli_requirements_cover_runtime_deps():
    # #4: the CLI imports httpx (lazily, LiveApi in cli/main.py) and PyYAML
    # (module-level, cli/flows.py + cli/state.py) at runtime. The documented
    # install path runs the CLI with the system interpreter, which on a clean
    # host has neither, so the install breaks at the node-invite step with
    # ModuleNotFoundError. The fix: declare the deps and document the install.
    req = ROOT / "cli" / "requirements.txt"
    assert req.exists(), "cli/requirements.txt is missing (#4)"
    declared = req.read_text().lower()
    assert "httpx" in declared, "cli/requirements.txt must declare httpx (#4)"
    assert "pyyaml" in declared, "cli/requirements.txt must declare PyYAML (#4)"

    readme = (ROOT / "README.md").read_text()
    assert "cli/requirements.txt" in readme, (
        "README must mention installing the CLI dependencies (#4)"
    )