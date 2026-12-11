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

from run import mastering_chain, mastering_filter  # noqa: E402


def test_mastering_chain_loads_chain_file():
    chain = mastering_chain()
    assert chain.get("chain"), "mastering-chain.yaml must declare a chain"
    loudnorm = next(s for s in chain["chain"] if s.get("filter") == "loudnorm")
    assert loudnorm["params"]["I"] == -16


def test_mastering_filter_uses_chain_file_loudnorm_params():
    af = mastering_filter()
    assert "I=-16" in af
    assert "TP=-3" in af
    assert "LRA=11" in af
    assert "aresample=44100" in af


def test_mastering_filter_not_hardcoded_minus_18():
    af = mastering_filter()
    assert "I=-18" not in af
