"""Every recipe's mastering-chain.yaml must declare loudness inside the ACX window.

The ACX window is -23.0 to -18.0 LUFS inclusive (docs/data-models/voice-recipe.md).
A declared loudnorm I above -18 (e.g. -16) is outside the window and would fail
the ACX gate. This test scans every recipe/*/mastering-chain.yaml in the repo —
it is not tied to any one recipe's behaviour.
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
ACX_WINDOW = (-23.0, -18.0)


def _mastering_chain_files():
    return sorted(REPO_ROOT.glob("recipe/*/mastering-chain.yaml"))


def test_repo_has_mastering_chain_files():
    assert _mastering_chain_files(), "expected at least one recipe/mastering-chain.yaml"


@pytest.mark.parametrize("path", _mastering_chain_files(), ids=lambda p: p.parent.name)
def test_declared_loudness_within_acx_window(path):
    data = yaml.safe_load(path.read_text())
    chain = data.get("chain") or []
    loudnorm = next((s for s in chain if s.get("filter") == "loudnorm"), None)
    assert loudnorm is not None, f"{path}: no loudnorm stage declared"
    i = float(loudnorm["params"]["I"])
    assert ACX_WINDOW[0] <= i <= ACX_WINDOW[1], (
        f"{path}: declared loudnorm I={i} is outside the ACX window {ACX_WINDOW}"
    )

    qc = data.get("qc") or {}
    target = qc.get("target_loudness_lufs")
    if target is not None:
        target = float(target)
        assert ACX_WINDOW[0] <= target <= ACX_WINDOW[1], (
            f"{path}: qc target_loudness_lufs={target} is outside the ACX window {ACX_WINDOW}"
        )
