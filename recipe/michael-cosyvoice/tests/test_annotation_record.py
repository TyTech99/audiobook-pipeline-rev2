"""Req 4 (#181): every run leaves an explicit annotation record.

annotated-script.json is written unconditionally — including when LLM
annotation is disabled or every chapter came from a checkpoint. The record
names the state, so a resumed run can tell what happened instead of finding
no file at all.
"""

import ast
import json
import pathlib
import sys

RECIPE_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RECIPE_ROOT))
sys.path.insert(0, str(RECIPE_ROOT.parent))

sys.modules.pop("run", None)

import run  # noqa: E402


CASES = [
    # (llm_settings, contract.configured, chapters_to_annotate, expected state)
    (None, True, ["ch1"], "disabled:llm-unset"),
    ({"model": "m"}, False, ["ch1"], "disabled:no-contract"),
    ({"model": "m"}, True, [], "annotated:all-chapters-checkpointed"),
    ({"model": "m"}, True, ["ch1"], "annotated"),
]


def test_annotation_record_states_are_explicit():
    cues = {"s1": {"cues": {"direction": "calm"}, "state_after": "calm"}}
    for llm, configured, chapters, expected in CASES:
        record = run.annotation_record("cosyvoice3", cues, llm, configured, chapters)
        assert record["engine"] == "cosyvoice3"
        assert record["state"] == expected
        assert record["segments"]["s1"]["cues"]["direction"] == "calm"


def test_write_annotation_record_writes_even_without_cues(tmp_path):
    path = tmp_path / "annotated-script.json"
    run.write_annotation_record(path, "cosyvoice3", {}, None, True, [])
    record = json.loads(path.read_text())
    assert record["state"] == "disabled:llm-unset"
    assert record["segments"] == {}


def test_main_writes_annotation_record_outside_annotation_branches():
    """The write must not be gated by the LLM/contract/checkpoint branches."""
    tree = ast.parse((RECIPE_ROOT / "run.py").read_text())
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    calls = [
        node for node in ast.walk(main)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "write_annotation_record"
    ]
    assert len(calls) == 1, "main must call write_annotation_record exactly once"
    # A direct statement of main's body (not nested under an if/for/try).
    assert any(
        isinstance(stmt, ast.Expr) and calls[0] in ast.walk(stmt)
        for stmt in main.body
    ), "write_annotation_record must be called unconditionally in main"


def test_unreachable_llm_does_not_produce_an_annotated_state():
    """Cues that are all None are evidence of no annotations, not success."""
    cues = {
        "s1": {"cues": None, "state_after": None, "error": "ConnectionRefusedError: refused"},
    }
    record = run.annotation_record("cosyvoice3", cues, {"model": "m"}, True, ["ch1"])
    assert record["state"] == "no-annotations-produced"

    # A failed attempt may still carry state_after; that is not a produced cue.
    cues["s1"]["state_after"] = "calm"
    record = run.annotation_record("cosyvoice3", cues, {"model": "m"}, True, ["ch1"])
    assert record["state"] == "no-annotations-produced"


def test_no_checkpoints_does_not_produce_a_checkpointed_state():
    """A no-segment job with zero checkpoints must not claim a resume."""
    record = run.annotation_record(
        "cosyvoice3", {}, {"model": "m"}, True, [], checkpoint_count=0,
    )
    assert record["state"] == "no-annotations-produced"
