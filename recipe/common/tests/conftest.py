"""Import bootstrap for the recipe/common test suite (#130).

The recipe images run with PYTHONPATH=<recipe root>, so recipe code does
``from common.annotation import ...`` — the same import strata the recipe
test files bootstrap by hand. pytest.ini only puts the repo root on
sys.path, so ``common`` is unimportable here without this conftest; the
collection error it fixes was ``ModuleNotFoundError: No module named
'common'`` (issue #130, evidence 2).
"""

import pathlib
import sys

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]  # <repo>/recipe

if str(RECIPE_ROOT) not in sys.path:
    sys.path.insert(0, str(RECIPE_ROOT))
