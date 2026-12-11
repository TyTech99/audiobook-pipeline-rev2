"""Tests for TTS worker."""

import io
import json
import pathlib
import struct
import tempfile

import httpx
import pytest

import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "recipe"))

from common import mp4  # noqa: E402
from worker.tts.output_validator import validate_audiobook_output  # noqa: E402
from worker.tts.worker import RecipeRunner, TTSWorker  # noqa: E402


def _box(type_: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + type_ + body


def _full_box(type_: bytes, body: bytes = b"") -> bytes:
    return _box(type_, b"\x00\x00\x00\x00" + body)


def synthetic_m4b(
    titles: tuple[str, ...] = ("Opening Credits", "Chapter One"),
    *,
    brand: bytes = b"M4B ",
    stik: int | None = 2,
    with_chpl: bool = True,
    with_track: bool = True,
    seconds: int = 6,
) -> bytes:
    """A structurally real M4B for validator tests — no ffmpeg needed.

    Same box shape the recipe ships: ftyp brand, mvhd duration, a Nero
    chpl marker list, a QuickTime chapter text track, and stik inside
    moov/udta/meta/ilst.
    """
    ftyp = _box(b"ftyp", brand + b"\x00\x00\x00\x00" + brand)
    mvhd = _full_box(
        b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", seconds * 1000)
    )
    parts = [mvhd]
    if with_chpl:
        parts.append(
            mp4.chpl_payload(
                [{"start_ms": i * 2000, "title": title} for i, title in enumerate(titles)]
            )
        )
    if with_track:
        hdlr = _full_box(b"hdlr", b"\x00" * 4 + b"text" + b"\x00" * 12)
        stsz = _full_box(b"stsz", struct.pack(">I", 0) + struct.pack(">I", len(titles)))
        parts.append(_box(b"trak", _box(b"mdia", hdlr, _box(b"minf", _box(b"stbl", stsz)))))
    entries = [_box(b"\xa9nam", struct.pack(">I", 21) + b"data" + struct.pack(">I", 1) + b"\x00" * 4 + b"Synthetic")]
    if stik is not None:
        entries.append(mp4.stik_entry(stik))
    meta_hdlr = bytes.fromhex(
        "0000002168646c72" "00000000" "00000000" "6d646972" "6170706c"
        "00000000" "00000000" "00"
    )
    udta = _box(b"udta", _full_box(b"meta", meta_hdlr + _box(b"ilst", *entries)))
    parts.append(udta)
    return ftyp + _box(b"moov", *parts) + _box(b"mdat", b"\x00" * 32)


class StubRunner(RecipeRunner):
    """Stub recipe runner that writes fake output files."""

    def __init__(self, code=0):
        self.code = code
        self.calls = []

    def run(self, image: str, input_dir: str, output_dir: str, env: dict, models_dir: str | None = None, cancel_check=None, checkpoint_dir: str | None = None) -> int:
        self.calls.append({"image": image, "input": input_dir, "output": output_dir, "env": env})
        if self.code != 0:
            return self.code

        out = pathlib.Path(output_dir)
        (out / "m4b").mkdir(parents=True, exist_ok=True)
        (out / "mp3").mkdir(parents=True, exist_ok=True)

        m4b_path = out / "m4b" / "audiobook.m4b"
        m4b_data = self._make_fake_m4b()
        m4b_path.write_bytes(m4b_data)

        (out / "mp3" / "opening-credits.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "chapter-001.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "closing-credits.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "retail-sample.mp3").write_bytes(b"fake mp3")

        (out / "metadata.json").write_text(json.dumps({"job_id": "test"}))
        (out / "qc-report.json").write_text(json.dumps({"acx_compliant": True}))

        return 0

    def _make_fake_m4b(self) -> bytes:
        """A container the validator accepts: parsed, not byte-scanned."""
        return synthetic_m4b()


def test_validate_audiobook_output_valid(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()

    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(synthetic_m4b())
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    errors = validate_audiobook_output(str(tmp_path))
    assert errors == []


def test_validate_audiobook_output_missing_m4b(tmp_path):
    (tmp_path / "mp3").mkdir()
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    errors = validate_audiobook_output(str(tmp_path))
    assert any("audiobook.m4b" in e for e in errors)


def test_validate_m4b_stik_flag(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    ftyp_size = struct.pack(">I", 24)
    bad_m4b = ftyp_size + b"ftyp" + b"MP42" + b"\x00\x00\x00\x00" + b"isommp42"
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(bad_m4b)

    errors = validate_audiobook_output(str(tmp_path))
    assert any("M4B" in e for e in errors)


def test_tts_worker_process_job(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text(json.dumps({"chapters": []}))
    (input_dir / "cover.jpg").write_bytes(b"fake jpg")

    output_prefix = tmp_path / "output"
    output_prefix.mkdir()

    class FakeRedis:
        def exists(self, key):
            return 0

        def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
            return None

        def hset(self, name, key, value):
            return 1

        def hdel(self, name, key):
            return 1

        def lrem(self, name, count, value):
            return 0

        def delete(self, name):
            return 1

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            self.calls.append({"url": url})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    http = FakeHttp()
    runner = StubRunner(code=0)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(output_prefix) + "/",
        "storage_root": str(tmp_path),
        "llm": {
            "base_url": "http://llm:8080/v1",
            "api_key": "llm-key",
            "model": "annotator",
            "slots": 2,
        },
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=FakeRedis())

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"name": "test", "version": "1.0", "image": "test-recipe:latest"},
        "performance_style": "neutral",
    }

    result = worker.process_job(job)
    assert result["job_id"] == "test-job"
    assert runner.calls[0]["image"] == "test-recipe:latest"
    assert runner.calls[0]["env"]["LLM_BASE_URL"] == "http://llm:8080/v1"
    assert runner.calls[0]["env"]["LLM_MODEL"] == "annotator"
    assert runner.calls[0]["env"]["LLM_API_KEY"] == "llm-key"
    assert any("complete" in c["url"] for c in http.calls)

    out = pathlib.Path(output_prefix)
    m4b_path = out / "m4b" / "audiobook.m4b"
    assert m4b_path.exists()
    reported = mp4.report(m4b_path.read_bytes())
    assert reported["major_brand"] == "M4B "
    assert reported["stik"] == 2
    assert reported["chapters"] == [(0.0, "Opening Credits"), (2.0, "Chapter One")]

    assert (out / "mp3" / "chapter-001.mp3").exists()
    assert (out / "mp3" / "opening-credits.mp3").exists()
    assert (out / "mp3" / "closing-credits.mp3").exists()
    assert (out / "mp3" / "retail-sample.mp3").exists()

    errors = validate_audiobook_output(str(out))
    assert errors == []


def test_tts_worker_fails_on_nonzero_exit(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text("{}")

    class FakeRedis:
        def exists(self, key):
            return 0

        def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
            return None

        def hset(self, name, key, value):
            return 1

        def hdel(self, name, key):
            return 1

        def lrem(self, name, count, value):
            return 0

        def delete(self, name):
            return 1

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    http = FakeHttp()
    runner = StubRunner(code=1)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(tmp_path / "out") + "/",
        "storage_root": str(tmp_path),
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=FakeRedis())

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    }

    with pytest.raises(RuntimeError, match="exited 1"):
        worker.process_job(job)


# --- cancellation (#102) ---


def _cancel_fake_redis(flag_set=True):
    class FakeRedis:
        def __init__(self):
            self.flag = flag_set
            self.deleted = []

        def exists(self, key):
            return 1 if self.flag else 0

        def delete(self, key):
            self.deleted.append(key)
            return 1

        def hset(self, *a, **k):
            return 1

        def hdel(self, *a, **k):
            return 1

        def lrem(self, *a, **k):
            return 0

        def blmove(self, *a, **k):
            return None

    return FakeRedis()


def _fake_http_for_cancel():
    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            self.calls.append({"url": url})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    return FakeHttp()


def test_check_cancelled_raises_when_flag_set():
    from worker.tts.worker import TTSWorker, JobCancelled

    worker = TTSWorker(
        {"node_id": "n", "coordinator_url": "http://c:8000/api/v1", "api_key": "k",
         "redis_host": "localhost", "redis_port": 6379},
        runner=StubRunner(),
        http=_fake_http_for_cancel(),
        redis_client=_cancel_fake_redis(flag_set=True),
    )
    with pytest.raises(JobCancelled, match="test-job"):
        worker.check_cancelled("test-job")


def test_process_job_raises_job_cancelled_before_runner_when_flag_set(tmp_path):
    from worker.tts.worker import TTSWorker, JobCancelled

    redis_fixture = _cancel_fake_redis(flag_set=True)
    http = _fake_http_for_cancel()
    runner = StubRunner(code=0)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "storage_root": str(tmp_path),
        "output_prefix": str(tmp_path / "out") + "/",
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=redis_fixture)

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(tmp_path) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    }
    with pytest.raises(JobCancelled):
        worker.process_job(job)
    assert runner.calls == []


def test_process_job_raises_job_cancelled_mid_run_and_skips_complete(tmp_path):
    from worker.tts.worker import TTSWorker, JobCancelled

    redis_fixture = _cancel_fake_redis(flag_set=False)
    http = _fake_http_for_cancel()

    class CancelDuringRunner(StubRunner):
        def run(self, image, input_dir, output_dir, env, models_dir=None, cancel_check=None, checkpoint_dir=None):
            redis_fixture.flag = True  # cancel arrives while the recipe runs
            cancel_check()  # propagate the cancel, as the polling loop would

    runner = CancelDuringRunner(code=0)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "storage_root": str(tmp_path),
        "output_prefix": str(tmp_path / "out") + "/",
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=redis_fixture)

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(tmp_path) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    }
    with pytest.raises(JobCancelled):
        worker.process_job(job)
    assert not any("complete" in c["url"] for c in http.calls)


def test_run_loop_stops_on_job_cancelled_without_fail_post(monkeypatch, tmp_path):
    from worker.tts.worker import TTSWorker, JobCancelled

    class FakeRedis:
        def exists(self, key):
            return 0

        def blmove(self, *args, **kwargs):
            return json.dumps({
                "job_id": "j1", "type": "convert", "package_url": "file:///pkg/",
                "input_url": "file:///pkg/",
            })

        def hset(self, *a, **k):
            return 1

        def hdel(self, *a, **k):
            return 1

        def lrem(self, *a, **k):
            return 0

        def delete(self, *a, **k):
            return 1

        def set(self, *a, **k):
            return True

        def exists(self, *a, **k):
            return 0

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})

            class _Resp:
                status_code = 200
                text = "{}"

                def json(self):
                    return {"job": {"job_id": "j1", "status": "submitted"}, "claim_token": "tok-coord"}

                def raise_for_status(self):
                    pass

            return _Resp()

        def delete(self, url, headers=None):
            self.calls.append({"url": url})
            return type("R", (), {"raise_for_status": lambda self=None: None})()

    redis = FakeRedis()
    http = FakeHttp()
    worker = TTSWorker(
        {"node_id": "n", "coordinator_url": "http://c:8000/api/v1", "api_key": "k",
         "redis_host": "localhost", "redis_port": 6379},
        runner=StubRunner(), http=http, redis_client=redis,
    )

    def _raise_cancelled(job):
        raise JobCancelled("j1")

    monkeypatch.setattr(worker, "process_job", _raise_cancelled)
    worker.run(max_jobs=1)

    fails = [c for c in http.calls if "/fail" in c["url"]]
    assert fails == [], f"cancelled jobs must not post /fail: {fails}"


def test_docker_runner_cancels_container_promptly(monkeypatch):
    monkeypatch.setenv("GPU_DEVICE", "1")
    from requests.exceptions import ReadTimeout
    from worker.tts import worker as tts_worker
    from worker.tts.worker import DockerRecipeRunner, JobCancelled

    class FakeContainer:
        def __init__(self):
            self.killed = False
            self.removed = False

        def wait(self, timeout=None):
            raise ReadTimeout()

        def kill(self):
            self.killed = True

        def remove(self, force=False):
            self.removed = True

    class FakeClient:
        def __init__(self, container):
            self.container = container

        @property
        def containers(self):
            outer = self

            class _Containers:
                def run(self, **kwargs):
                    return outer.container

            return _Containers()

    container = FakeContainer()
    runner = DockerRecipeRunner.__new__(DockerRecipeRunner)
    runner.client = FakeClient(container)

    def cancel_check():
        raise JobCancelled("test-job")

    with pytest.raises(JobCancelled):
        runner.run("img", "in", "out", {}, cancel_check=cancel_check)
    assert container.killed
    assert container.removed


def test_validate_rejects_a_stik_appended_after_mdat(tmp_path):
    """The old shape: 12 bytes after mdat whose size field claims 8 (#185)."""
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()
    for name in ("chapter-001.mp3", "opening-credits.mp3", "closing-credits.mp3", "retail-sample.mp3"):
        (tmp_path / "mp3" / name).write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")
    old_patch = struct.pack(">I", 8) + b"stik" + struct.pack(">I", 2)
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(synthetic_m4b(stik=None) + old_patch)

    errors = validate_audiobook_output(str(tmp_path))
    assert any("stik" in error for error in errors)


def test_validate_rejects_missing_nero_chapters(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()
    for name in ("chapter-001.mp3", "opening-credits.mp3", "closing-credits.mp3", "retail-sample.mp3"):
        (tmp_path / "mp3" / name).write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(synthetic_m4b(with_chpl=False))

    errors = validate_audiobook_output(str(tmp_path))
    assert any("chpl" in error for error in errors)


def test_validate_rejects_a_wrong_stik_value(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()
    for name in ("chapter-001.mp3", "opening-credits.mp3", "closing-credits.mp3", "retail-sample.mp3"):
        (tmp_path / "mp3" / name).write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(synthetic_m4b(stik=1))

    errors = validate_audiobook_output(str(tmp_path))
    assert any("expected 2" in error for error in errors)


class _FakeRedis:
    def exists(self, key):
        return 0

    def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
        return None

    def hset(self, name, key, value):
        return 1

    def hdel(self, name, key):
        return 1

    def lrem(self, name, count, value):
        return 0

    def delete(self, name):
        return 1


class _FakeHttp:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    def delete(self, url, headers=None):
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()


class BrokenPackagingRunner(StubRunner):
    """Writes output whose M4B fails validation: no stik, no chapters."""

    def _make_fake_m4b(self) -> bytes:
        return synthetic_m4b(stik=None, with_chpl=False, with_track=False)


def test_process_job_fails_the_job_when_packaging_is_invalid(tmp_path):
    """#185: a container the docs describe wrong must never complete."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text("{}")

    http = _FakeHttp()
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(tmp_path / "out") + "/",
        "storage_root": str(tmp_path),
    }
    worker = TTSWorker(settings, runner=BrokenPackagingRunner(), http=http, redis_client=_FakeRedis())
    job = {
        "job_id": "bad-packaging-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"name": "test", "version": "1.0", "image": "test-recipe:latest"},
    }

    with pytest.raises(RuntimeError, match="packaging validation failed"):
        worker.process_job(job)
    assert not any("complete" in call["url"] for call in http.calls)
