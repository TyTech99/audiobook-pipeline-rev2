"""mastering-chain.yaml drives the mastering step (#181 slice 1).

The chain file declares the loudnorm params and resample rate; the code
must read them, not hardcode I=-18.
"""

import sys
import pathlib

# Same import bootstrap as the sibling test files.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent.parent))

sys.modules.pop("run", None)

from run import mastering_chain, mastering_filter, mastering_loudnorm_params  # noqa: E402

# Documented ACX window: -23.0 to -18.0 LUFS inclusive.
ACX_WINDOW = (-23.0, -18.0)


def test_mastering_chain_loads_chain_file():
    chain = mastering_chain()
    assert chain.get("chain"), "mastering-chain.yaml must declare a chain"
    loudnorm = next(s for s in chain["chain"] if s.get("filter") == "loudnorm")
    assert loudnorm["params"]["I"] == -18


def test_declared_loudness_within_acx_window():
    params = mastering_loudnorm_params()
    i = float(params["I"])
    assert ACX_WINDOW[0] <= i <= ACX_WINDOW[1], (
        f"declared loudnorm I={i} is outside the ACX window {ACX_WINDOW}"
    )


def test_qc_target_matches_declared_loudness():
    chain = mastering_chain()
    qc = chain.get("qc") or {}
    assert float(qc.get("target_loudness_lufs")) == float(mastering_loudnorm_params()["I"])


def test_mastering_filter_carries_declared_loudness():
    params = mastering_loudnorm_params()
    af = mastering_filter()
    assert f"I={params['I']}" in af
    assert "TP=-3" in af
    assert "LRA=11" in af
    assert "aresample=44100" in af
