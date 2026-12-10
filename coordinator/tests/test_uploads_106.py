"""#106 slice 2: authenticated PUT /api/v1/uploads is the canonical input path.

Covers principal attribution, the id-scoped storage path, the declared-length
and streamed-copy caps, the source-format allowlist, and removal of the old
operator-only POST /api/v1/jobs/upload stopgap.
"""

from io import BytesIO
from pathlib import Path

import pytest

from coordinator.errors import ApiError
from coordinator.services import storage
from coordinator.services.rules import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")


@pytest.fixture(autouse=True)
def clean_uploads(app):
    with app.app.state.pool.connection() as conn:
        conn.execute("TRUNCATE uploads")
        conn.commit()
    yield


OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
PAYLOAD = b"%PDF-1.4 test source"


@pytest.fixture
def storage_root(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture
def with_agent_key(app, storage_root, monkeypatch):
    monkeypatch.setattr(app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False)
    return storage_root


def test_agent_upload_is_attributed_and_stored_under_its_id(app, sql, with_agent_key):
    response = app.put(
        "/api/v1/uploads",
        headers=AGENT,
        files={"file": ("book.pdf", PAYLOAD, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    rows = sql("SELECT owner, filename, size_bytes FROM uploads WHERE id = %s", (body["id"],))
    assert rows[0]["owner"] == "agent"
    assert rows[0]["filename"] == "book.pdf"
    assert rows[0]["size_bytes"] == len(PAYLOAD)
    path = Path(body["input_url"].removeprefix("file://"))
    assert path.is_file()
    assert path.parent == with_agent_key / "uploads" / body["id"]
    assert path.read_bytes() == PAYLOAD


def test_operator_upload_is_attributed(app, sql, storage_root):
    response = app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": ("book.pdf", PAYLOAD, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    rows = sql("SELECT owner FROM uploads WHERE id = %s", (response.json()["id"],))
    assert rows[0]["owner"] == "operator"


def test_unknown_key_cannot_upload(app, sql, storage_root):
    response = app.put(
        "/api/v1/uploads",
        headers={"Authorization": "Bearer not-a-key"},
        files={"file": ("book.pdf", PAYLOAD, "application/pdf")},
    )
    assert response.status_code == 401
    assert sql("SELECT count(*) AS n FROM uploads")[0]["n"] == 0


def test_disallowed_format_rejected_before_writing(app, sql, with_agent_key):
    response = app.put(
        "/api/v1/uploads",
        headers=AGENT,
        files={"file": ("notes.txt", PAYLOAD, "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_format"
    assert sql("SELECT count(*) AS n FROM uploads")[0]["n"] == 0
    assert not list((with_agent_key / "uploads").glob("*/*"))


def test_content_length_over_cap_is_rejected(app, sql, with_agent_key, monkeypatch):
    monkeypatch.setattr(app.app.state.settings, "max_upload_bytes", 8)
    response = app.put(
        "/api/v1/uploads",
        headers=AGENT,
        files={"file": ("book.pdf", PAYLOAD, "application/pdf")},
    )
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "upload_too_large"
    assert sql("SELECT count(*) AS n FROM uploads")[0]["n"] == 0


def test_streamed_copy_enforces_cap_without_a_declared_length(monkeypatch, tmp_path):
    monkeypatch.setenv("STORAGE_ROOT", str(tmp_path))
    with pytest.raises(ApiError) as exc:
        storage.save_upload("streamed-id", "book.pdf", BytesIO(b"x" * 40), 8, (".pdf", ".epub"))
    assert exc.value.status == 413
    assert not list((tmp_path / "uploads").glob("*/*"))


def test_old_jobs_upload_stopgap_is_gone(app, sql, storage_root):
    response = app.post(
        "/api/v1/jobs/upload",
        headers=OP,
        files={"file": ("book.pdf", PAYLOAD, "application/pdf")},
    )
    assert response.status_code in (404, 405), response.text
    assert sql("SELECT count(*) AS n FROM uploads")[0]["n"] == 0
