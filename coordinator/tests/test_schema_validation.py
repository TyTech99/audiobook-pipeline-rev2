"""#100: the raw submit body is validated against schemas/job.json (Draft7)
before Pydantic parses it."""

import pytest

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}


def test_submit_rejects_non_object_body(app):
    response = app.post("/api/v1/jobs", headers=OP, json=[1, 2, 3])
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "invalid_request"


def test_submit_rejects_invalid_type_enum(app):
    response = app.post("/api/v1/jobs", headers=OP, json={"type": "bogus"})
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "invalid_request"


def test_submit_rejects_non_object_metadata(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/inputs/test/source.pdf",
            "metadata": "not-an-object",
        },
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "invalid_request"


def test_submit_rejects_non_integer_page_range(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/inputs/test/source.pdf",
            "page_range": ["a", "b"],
        },
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "invalid_request"


def test_submit_rejects_non_string_metadata_title(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/inputs/test/source.pdf",
            "metadata": {"title": 123},
        },
    )
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["error"]["code"] == "invalid_request"


def test_submit_accepts_valid_body(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/inputs/test/source.pdf",
            "metadata": {"title": "Test Book"},
            "page_range": [1, 50],
        },
    )
    assert response.status_code == 201, response.text
