"""#126 D6: the enforceable contract and the generated API reference must
match the implemented routes and models.

Three guarantees:

1. The live OpenAPI document exposes JobSubmitIn with the #126 contract:
   only ``type`` is required; convert carries ``prep_job_id``; prep carries
   ``input_format``/``input_url``.
2. ``schemas/job.json`` (the enforceable JSON contract for job submission)
   matches the implemented Pydantic model field-for-field.
3. ``docs/reference/openapi.json`` (the generated reference artifact) equals the
   live app's OpenAPI document. Regenerate it with
   ``docs/reference/generate_openapi.py`` after any route or model change.
"""

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

JOB_SUBMIT_FIELDS = (
    "type",
    "prep_job_id",
    "input_format",
    "input_url",
    "metadata",
    "page_range",
)


def _job_submit_component(app):
    spec = app.app.openapi()
    return spec["components"]["schemas"]["JobSubmitIn"]


def test_openapi_job_submit_model_has_prep_job_id(app):
    schema = _job_submit_component(app)
    assert schema["required"] == ["type"], (
        "only `type` may be required: convert submits prep_job_id, prep submits "
        "input_format/input_url (#126)"
    )
    props = schema["properties"]
    for field in JOB_SUBMIT_FIELDS:
        assert field in props, field


def test_job_json_schema_matches_model(app):
    schema = json.loads((REPO_ROOT / "schemas" / "job.json").read_text())
    assert schema["required"] == ["type"], schema["required"]
    model_fields = set(_job_submit_component(app)["properties"])
    assert set(schema["properties"]) == model_fields, (
        f"schemas/job.json properties {sorted(set(schema['properties']))} != "
        f"JobSubmitIn fields {sorted(model_fields)}"
    )


def test_generated_openapi_reference_matches_app(app):
    path = REPO_ROOT / "docs" / "api" / "openapi.json"
    assert path.exists(), (
        "docs/reference/openapi.json is missing — regenerate with "
        ".venv/bin/python docs/reference/generate_openapi.py"
    )
    checked_in = json.loads(path.read_text())
    live = app.app.openapi()
    assert checked_in == live, (
        "docs/reference/openapi.json is stale — regenerate with "
        ".venv/bin/python docs/reference/generate_openapi.py and commit"
    )