"""End-to-end tests: coordinator + Redis + workers, through the node claim flow.

Boots the coordinator with real Redis and real Postgres, submits jobs, runs
the workers against the live coordinator (ASGI transport), and asserts the
jobs complete via the coordinator-issued claim token (#125). No operator-key
shortcut on the worker side.
"""

import hashlib
import io
import json
import os
import pathlib
import shutil
import struct
import sys
import tempfile
import uuid

import fitz
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "recipe"))

from common import mp4  # noqa: E402
from coordinator.config import Settings  # noqa: E402
from coordinator.main import create_app  # noqa: E402
from package_contract import MANIFEST_VERSION, build_manifest, validate_package_dir  # noqa: E402
from worker.prep.worker import PrepWorker  # noqa: E402


def _box(type_: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + type_ + body


def _full_box(type_: bytes, body: bytes = b"") -> bytes:
    return _box(type_, b"\x00\x00\x00\x00" + body)


def stub_m4b_bytes(titles: tuple[str, ...] = ("Opening Credits", "Chapter One")) -> bytes:
    """A container the worker's packaging gate accepts (#185).

    The old stub wrote ftyp plus a stray top-level stik — the exact defect
    #185 removed — so it is built with the same helpers the recipe uses.
    """
    ftyp = _box(b"ftyp", b"M4B " + b"\x00\x00\x00\x00" + b"M4B ")
    mvhd = _full_box(b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", 6000))
    chpl = mp4.chpl_payload(
        [{"start_ms": i * 2000, "title": title} for i, title in enumerate(titles)]
    )
    hdlr = _full_box(b"hdlr", b"\x00" * 4 + b"text" + b"\x00" * 12)
    stsz = _full_box(b"stsz", struct.pack(">I", 0) + struct.pack(">I", len(titles)))
    trak = _box(b"trak", _box(b"mdia", hdlr, _box(b"minf", _box(b"stbl", stsz))))
    meta_hdlr = bytes.fromhex(
        "0000002168646c72" "00000000" "00000000" "6d646972" "6170706c"
        "00000000" "00000000" "00"
    )
    udta = _box(
        b"udta",
        _full_box(b"meta", meta_hdlr + _box(b"ilst", mp4.stik_entry(2))),
    )
    return ftyp + _box(b"moov", mvhd, chpl, trak, udta) + _box(b"mdat", b"\x00" * 32)

DSN = os.environ.get(
    "DATABASE_URL",
    "postgresql://audiobook:***@127.0.0.1:5432/audiobook_test",
)

OP = {"Authorization": "Bearer operator-secret"}

HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def _make_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(
        fitz.Rect(50, 50, 500, 700),
        "Chapter 1\n\nThis is the first page of the book. It has some content to read.",
        fontsize=12,
    )
    page = doc.new_page()
    page.insert_textbox(
        fitz.Rect(50, 50, 500, 700),
        "This is the second page. It continues the story with more text.",
        fontsize=12,
    )
    buf = io.BytesIO()
    doc.save(buf)
    doc.close()
    return buf.getvalue()


@pytest.fixture(scope="module")
def e2e_app():
    import psycopg

    try:
        with psycopg.connect(DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except Exception:
        pytest.skip("DATABASE_URL is not reachable")

    # #125 P4/P5: the coordinator's artifact-prefix check and the workers'
    # storage writes must agree on the storage root. Point STORAGE_ROOT at a
    # module-scoped temp dir for the whole e2e module.
    storage_dir = tempfile.mkdtemp(prefix="audiobook-e2e-storage-")
    old_root = os.environ.get("STORAGE_ROOT")
    os.environ["STORAGE_ROOT"] = storage_dir

    settings = Settings(
        coordinator_id="coord-e2e",
        operator_api_keys=["operator-secret"],
        postgres_dsn=DSN,
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password=os.environ.get("REDIS_PASSWORD", "audiobook-test"),
        redis_db=0,
        s3_endpoint="",
        heartbeat_timeout_seconds=120,
        probe_timeout_seconds=90,
    )
    application = create_app(settings)
    application.state.e2e_storage_dir = storage_dir
    try:
        with TestClient(application) as client:
            yield client
    finally:
        if old_root is None:
            os.environ.pop("STORAGE_ROOT", None)
        else:
            os.environ["STORAGE_ROOT"] = old_root
        shutil.rmtree(storage_dir, ignore_errors=True)


@pytest.fixture
def clean_e2e(e2e_app):
    pool = e2e_app.app.state.pool
    redis_client = e2e_app.app.state.redis
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, nodes, workers, probes CASCADE")
        conn.commit()
    redis_client.flushdb()
    yield


def _invite_node(e2e_app, node_id, queues, gpu=None):
    """Invite a node, then commission it (hardware declaration)."""
    invited = e2e_app.post(
        "/api/v1/nodes",
        headers=OP,
        json={
            "node_id": node_id,
            "display_name": node_id,
            "allowed_queues": list(queues),
            "working_hours": HOURS,
        },
    )
    assert invited.status_code == 201, invited.text
    node_key = invited.json()["node_api_key"]
    registered = e2e_app.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {node_key}"},
        json={
            "queues": list(queues),
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": gpu},
            "working_hours": HOURS,
        },
    )
    assert registered.status_code == 200, registered.text
    return node_key


def test_e2e_prep_job(e2e_app, clean_e2e, tmp_path):
    pdf_data = _make_pdf()
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(pdf_data)

    response = e2e_app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": f"file://{pdf_path}",
            "metadata": {"title": "E2E Test Book", "author": "E2E Author"},
        },
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]

    initial = e2e_app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert initial.status_code == 200
    assert initial.json()["status"] == "submitted"

    redis_client = e2e_app.app.state.redis
    assert redis_client.llen("prep:pending") == 1

    # #125 P5: the roundtrip runs through the node claim flow — real node
    # key, real worker registration, coordinator-issued token on /start,
    # /progress and /complete. No operator-key shortcut.
    node_key = _invite_node(e2e_app, "e2e-prep-node", ["prep"])

    storage_dir = e2e_app.app.state.e2e_storage_dir
    worker_settings = {
        "node_id": "e2e-prep-node",
        "coordinator_url": "http://localhost:8000/api/v1",
        "api_key": node_key,
        "redis_host": "127.0.0.1",
        "redis_port": 6379,
        "redis_password": os.environ.get("REDIS_PASSWORD", "audiobook-test"),
        "redis_db": 0,
        "storage_root": storage_dir,
        # Offline e2e does not reach a live model; require=false skips analysis.
        "llm": {"base_url": "", "required": False},
    }

    # The TestClient doubles as the worker's HTTP client: the worker talks to
    # the real coordinator through the ASGI transport.
    worker = PrepWorker(worker_settings, http=e2e_app, redis_client=redis_client)
    worker.register()

    job = worker.claim_job(timeout=5)
    assert job is not None
    assert job["job_id"] == job_id
    # #125 item 5: the claim response carried the authoritative job row
    assert job["metadata"]["title"] == "E2E Test Book"

    package = worker.process_job(job)

    # The worker's own /complete (carrying the coordinator-issued token)
    # performed the completion — there is no operator-key call here.
    assert package["manifest"]["validation"]["page_parity"] is True
    assert package["manifest"]["statistics"]["total_pages"] == 2
    assert len(package["page_ledger"]["pages"]) == 2

    ledger_errors = []
    for entry in package["page_ledger"]["pages"]:
        if entry["action"] not in ("kept", "skipped"):
            ledger_errors.append(f"Invalid action: {entry['action']}")
        if not entry.get("reason"):
            ledger_errors.append("Missing reason")
        if not entry.get("section"):
            ledger_errors.append("Missing section")
    assert ledger_errors == []

    package_dir = pathlib.Path(storage_dir) / "packages" / job_id
    assert (package_dir / "book.epub").exists()
    assert (package_dir / "script.json").exists()
    assert (package_dir / "page-ledger.json").exists()
    assert (package_dir / "metadata.json").exists()
    assert (package_dir / "manifest.json").exists()
    assert (package_dir / "cover.jpg").exists()
    cover_data = (package_dir / "cover.jpg").read_bytes()
    assert cover_data[:2] == b"\xff\xd8", "cover.jpg should be a JPEG"

    final = e2e_app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert final.status_code == 200
    body = final.json()
    assert body["status"] == "prep_complete"
    assert body["package_url"] is not None
    assert body["prep"]["total_pages"] == 2

    # #126 D1: the manifest on disk is the contract manifest
    manifest = json.loads((package_dir / "manifest.json").read_text())
    assert manifest["version"] == MANIFEST_VERSION
    assert manifest["quality_profile"] == "high"
    assert manifest["job_id"] == job_id
    assert manifest["artifacts"]["epub"] == "book.epub"
    assert manifest["artifacts"]["script"] == "script.json"
    assert manifest["artifacts"]["page_ledger"] == "page-ledger.json"
    assert manifest["artifacts"]["llm_analysis"] == "llm-analysis.json"
    assert manifest["artifacts"]["cover"] == "cover.jpg"
    assert manifest["validation"]["page_parity"] is True
    assert manifest["statistics"]["total_pages"] == 2
    for filename, expected in manifest["checksums"].items():
        actual = hashlib.sha256((package_dir / filename).read_bytes()).hexdigest()
        assert actual == expected, f"checksum mismatch for {filename}"

    # #126 D5: the real prep output passes the contract gate
    violations = validate_package_dir(package_dir)
    assert [(v.code, v.message) for v in violations] == []


def test_e2e_convert_job_with_stub_runner(e2e_app, clean_e2e, tmp_path):
    """Submit a convert job, run it with StubRunner through the node claim flow."""
    import struct

    # Create a contract-valid prep package and a completed prep job that
    # references it (#126: convert is admitted by prep_job_id; the admission
    # gate validates the package before the job is queued).
    package_dir = tmp_path / "package"
    script = {
        "book_id": "b1",
        "job_id": "prep-e2e",
        "title": "Test",
        "author": "Test",
        "source_format": "pdf",
        "source_file": "test.pdf",
        "language": "en",
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter One",
                "section": "ch1",
                "source_ref": "pages 1-1",
                "segments": [
                    {
                        "id": "seg-001",
                        "text": "Body text.",
                        "source_ref": "page 1",
                        "content_type": "body_text",
                    }
                ],
            }
        ],
        "metadata": {"total_segments": 1, "total_chapters": 1, "estimated_word_count": 2},
    }
    ledger = {
        "source_format": "pdf",
        "source_file": "test.pdf",
        "total_pages": 1,
        "pages": [{"page": 1, "action": "kept", "reason": "body text", "section": "ch1"}],
        "structure": [{"section": "ch1", "pages": [1]}],
        "created_at": "2026-12-06T00:00:00Z",
        "summary": {"total": 1, "kept": 1, "skipped": 0, "skipped_breakdown": {}},
    }
    files = {
        "book.epub": b"PK\x03\x04 fake-epub",
        "script.json": json.dumps(script),
        "page-ledger.json": json.dumps(ledger),
        "cover.jpg": b"\xff\xd8\xff\xe0fake-jpeg",
        "metadata.json": json.dumps({"title": "Test", "author": "Test"}),
        "llm-analysis.json": json.dumps({"summary": "ok"}),
    }
    manifest = build_manifest("prep-e2e", files, quality_profile="high")
    files["manifest.json"] = json.dumps(manifest)
    package_dir.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (package_dir / name).write_bytes(
            content.encode() if isinstance(content, str) else content
        )

    prep_job_id = str(uuid.uuid4())
    with e2e_app.app.state.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, type, status, input_format, input_url, package_url, metadata,
                prep, convert, progress, error, retry_count, created_at, updated_at
            ) VALUES (
                %s, 'prep', 'prep_complete', 'pdf', 'file:///input/x.pdf', %s, '{}'::jsonb,
                '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
            )
            """,
            (prep_job_id, f"file://{package_dir}/"),
        )
        conn.commit()

    # Invite + commission a convert node. The convert queue requires a GPU
    # declaration (effective_queues drops convert without one).
    node_key = _invite_node(
        e2e_app,
        "e2e-convert-node",
        ["convert"],
        gpu={"model": "RTX 4090", "vram_gb": 24},
    )

    # Submit convert job against the prep job (#126: admitted by prep_job_id)
    response = e2e_app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_job_id,
            "metadata": {},
        },
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]

    redis_client = e2e_app.app.state.redis
    assert redis_client.llen("convert:pending") == 1

    # Use StubRunner to simulate TTS
    from worker.tts.worker import RecipeRunner, TTSWorker

    class StubRunner(RecipeRunner):
        def run(self, image, input_dir, output_dir, env, models_dir=None, cancel_check=None, checkpoint_dir=None):
            out = pathlib.Path(output_dir)
            (out / "m4b").mkdir(parents=True, exist_ok=True)
            (out / "mp3").mkdir(parents=True, exist_ok=True)
            (out / "m4b" / "audiobook.m4b").write_bytes(stub_m4b_bytes())
            (out / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
            (out / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
            (out / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
            (out / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
            (out / "metadata.json").write_text("{}")
            (out / "qc-report.json").write_text("{}")
            return 0

    storage_dir = e2e_app.app.state.e2e_storage_dir
    worker_settings = {
        "node_id": "e2e-convert-node",
        "coordinator_url": "http://localhost:8000/api/v1",
        "api_key": node_key,
        "redis_host": "127.0.0.1",
        "redis_port": 6379,
        "redis_password": os.environ.get("REDIS_PASSWORD", "audiobook-test"),
        "redis_db": 0,
        "storage_root": storage_dir,
        "default_recipe_image": "audiobook-recipe-michael-cosyvoice:local",
    }

    # Real Redis: the claim flow pops through blmove like production.
    worker = TTSWorker(worker_settings, runner=StubRunner(), http=e2e_app, redis_client=redis_client)
    worker.register()

    # #125 P5: claim through the coordinator (real blmove + POST /claim).
    job = worker.claim_job(timeout=5)
    assert job is not None
    assert job["job_id"] == job_id
    # Convert queue messages carry package_url = input_url; the claim
    # response's authoritative row must carry it too (#125 item 5).
    assert job["type"] == "convert"
    assert job["input_url"] == f"file://{package_dir}/"
    assert job["package_url"] == f"file://{package_dir}/"

    result = worker.process_job(job)
    assert result["job_id"] == job_id

    # The worker's own /complete (carrying the coordinator-issued token)
    # performed the completion; output landed under {STORAGE_ROOT}/audio/{job_id}/.
    audio_dir = pathlib.Path(storage_dir) / "audio" / job_id
    assert (audio_dir / "m4b" / "audiobook.m4b").exists()
    assert (audio_dir / "mp3" / "chapter-001.mp3").exists()

    final = e2e_app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert final.status_code == 200
    body = final.json()
    assert body["status"] == "complete"
    assert body["output_url"] is not None