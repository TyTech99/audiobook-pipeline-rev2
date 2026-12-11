"""Dead-declaration guards (#181).

The recipe declared a mastering-chain.yaml that nothing read — the code
reads recipe.yaml's target_rms_db instead. These tests pin the contract:
the chain file is gone, the manifest no longer points at it, and run.py
never references it.
"""

import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

sys.modules.pop("run", None)

import yaml  # noqa: E402
import run  # noqa: E402

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_mastering_chain_file_is_gone():
    assert not (RECIPE_ROOT / "mastering-chain.yaml").exists(), (
        "mastering-chain.yaml must be deleted — nothing reads it"
    )


def test_manifest_declares_no_mastering_chain_config():
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    assert "config" not in manifest.get("mastering", {}), (
        "recipe.yaml must not declare mastering.config — the chain file is gone"
    )


def test_run_py_never_reads_mastering_chain():
    source = (RECIPE_ROOT / "run.py").read_text()
    assert "mastering-chain" not in source
    assert "mastering_chain" not in source
