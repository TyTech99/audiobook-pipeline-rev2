"""Dead-declaration guards (#181).

The recipe manifest declared a mastering target_rms_db that nothing
read — the code reads the chain file's loudnorm I instead. The packaging
manifest declared a retail-sample duration_seconds that nothing read —
the code uses RETAIL_SAMPLE_SECONDS. These tests pin the contract:
nothing reads the dead symbols, and the packaging duration matches the
code.
"""

import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

sys.modules.pop("run", None)

import yaml  # noqa: E402
import run  # noqa: E402

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_manifest_declares_no_dead_target_rms_db():
    manifest = yaml.safe_load((RECIPE_ROOT / "recipe.yaml").read_text())
    assert "target_rms_db" not in manifest.get("mastering", {}), (
        "recipe.yaml must not declare target_rms_db — nothing reads it; "
        "the code reads mastering-chain.yaml's loudnorm I"
    )


def test_run_py_never_reads_target_rms_db():
    source = (RECIPE_ROOT / "run.py").read_text()
    assert "target_rms_db" not in source, (
        "run.py must not reference target_rms_db — the dead declaration"
    )


def test_packaging_duration_matches_code():
    packaging = yaml.safe_load((RECIPE_ROOT / "packaging.yaml").read_text())
    declared = packaging["formats"]["mp3"]["extras"]["retail_sample"]["duration_seconds"]
    assert declared == run.RETAIL_SAMPLE_SECONDS, (
        f"packaging.yaml declares retail duration {declared}s but the code "
        f"uses RETAIL_SAMPLE_SECONDS={run.RETAIL_SAMPLE_SECONDS}"
    )
