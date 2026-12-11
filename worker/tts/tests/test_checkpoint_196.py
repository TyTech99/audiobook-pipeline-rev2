"""#196: convert-job chapter checkpoints live under the job's storage prefix,
survive a failed attempt, and never ship as payload.

The worker deletes its staging tree on every exit and the coordinator retries
under the same job_id, so anything the recipe writes into staging is gone
before a retry can read it — and anything the recipe writes into its output
dir ships with the audio. These tests drive TTSWorker with a runner that
models the recipe's checkpoint contract (checkpoint into CHECKPOINT_DIR when
the worker supplies one, into its own output dir when it does not — main's
behavior).

Covers acceptance 2 (a successful job leaves no checkpoint residue) and the
worker half of acceptance 1 (a failed attempt keeps the checkpoint where a
retry can read it).
"""

import json
import pathlib
import struct
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "recipe"))

from common import mp4  # noqa: E402
from worker.tts.worker import RecipeRunner, TTSWorker  # noqa: E402


def _box(type_: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + type_ + body


def _full_box(type_: bytes, body: bytes = b"") -> bytes:
    return _box(type_, b"\x00\x00\x00\x00" + body)


def synthetic_m4b(titles: tuple[str, ...] = ("Opening Credits", "Chapter One")) -> bytes:
    """A container the worker's packaging gate accepts (#185).

    The pre-#185 stub wrote ftyp plus a stray top-level stik, which the gate
    now (correctly) rejects: the flag was invisible to players. Built with
    the shared box writer so it stays the shape the recipe ships.
    """
    ftyp = _box(b"ftyp", b"M4B " + b"\x00\x00\x00\x00" + b"M4B ")
    mvhd = _full_box(
        b"mvhd", b"\x00" * 8 + struct.pack(">I", 1000) + struct.pack(">I", 6000)
    )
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
    udta = _box(b"udta", _full_box(b"meta", meta_hdlr + _box(b"ilst", mp4.stik_entry(2))))
    return ftyp + _box(b"moov", mvhd, chpl, trak, udta) + _box(b"mdat", b"\x00" * 32)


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


class CheckpointRunner(RecipeRunner):
    """Models the recipe: masters chapter 1 into the checkpoint directory.

    With `checkpoint_dir` (bind-mounted, CHECKPOINT_DIR in env) the checkpoint
    is written there; without one it falls back to output_dir/checkpoint,
    which is exactly what main did before #196.
    """

    def __init__(self, code=0):
        self.code = code
        self.calls = []

    def run(
        self,
        image: str,
        input_dir: str,
        output_dir: str,
        env: dict,
        models_dir: str | None = None,
        cancel_check=None,
        checkpoint_dir: str | None = None,
    ) -> int:
        out = pathlib.Path(output_dir)
        env_cp = env.get("CHECKPOINT_DIR")
        # In production the worker bind-mounts the host checkpoint dir at
        # CHECKPOINT_DIR; in this in-process runner the host path is the
        # `checkpoint_dir` argument. Without one the recipe falls back to its
        # own output dir — exactly what main did before #196.
        cp = pathlib.Path(checkpoint_dir) if checkpoint_dir else (
            pathlib.Path(env_cp) if env_cp else out / "checkpoint"
        )
        self.calls.append({"env": dict(env), "checkpoint_dir": checkpoint_dir, "output": str(out)})
        cp.mkdir(parents=True, exist_ok=True)
        (cp / "chapter-001.wav").write_bytes(b"mastered chapter one")
        if self.code != 0:
            return self.code

        (out / "m4b").mkdir(parents=True, exist_ok=True)
        (out / "mp3").mkdir(parents=True, exist_ok=True)
        (out / "m4b" / "audiobook.m4b").write_bytes(synthetic_m4b())
        for name in ("opening-credits.mp3", "chapter-001.mp3", "closing-credits.mp3", "retail-sample.mp3"):
            (out / "mp3" / name).write_bytes(b"fake mp3")
        (out / "metadata.json").write_text(json.dumps({"job_id": "test"}))
        (out / "qc-report.json").write_text(json.dumps({"acx_compliant": True}))
        return 0


def _setup(tmp_path, code=0):
    tmp_path.mkdir(parents=True, exist_ok=True)
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text(json.dumps({"chapters": []}))
    prefix = tmp_path / "audio" / "test-job"
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": f"file://{prefix}/",
        "storage_root": str(tmp_path),
    }
    runner = CheckpointRunner(code=code)
    worker = TTSWorker(settings, runner=runner, http=FakeHttp(), redis_client=FakeRedis())
    job = {
        "job_id": "test-job",
        "output_prefix": f"file://{prefix}/",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    }
    return worker, runner, job, prefix


def test_checkpoint_location_follows_the_job_storage_prefix(tmp_path):
    from worker.common.storage import checkpoint_location

    # Local backend: the job prefix IS a filesystem path; no s3 mirror.
    local, s3_prefix = checkpoint_location(f"file://{tmp_path}/audio/job-9/", tmp_path)
    assert local == tmp_path / "audio" / "job-9" / "checkpoint"
    assert s3_prefix is None

    # S3 backend: the same job-scoped key path, materialized under the
    # worker's storage root and mirrored to the job's bucket prefix.
    local, s3_prefix = checkpoint_location("s3://bucket/audio/job-9/", tmp_path)
    assert local == tmp_path / "audio" / "job-9" / "checkpoint"
    assert s3_prefix == "s3://bucket/audio/job-9/checkpoint/"


def test_successful_job_ships_no_checkpoints_and_prunes_them(tmp_path):
    worker, runner, job, prefix = _setup(tmp_path, code=0)
    worker.process_job(job)

    # The recipe was given a checkpoint directory outside its output dir...
    seen = runner.calls[0]
    assert seen["checkpoint_dir"] is not None
    assert seen["env"]["CHECKPOINT_DIR"] == "/checkpoint"
    assert seen["checkpoint_dir"] != seen["output"]
    assert not seen["checkpoint_dir"].startswith(seen["output"])

    # ...under the job's own storage prefix (audio/{job_id}/checkpoint)...
    cp_local = pathlib.Path(seen["checkpoint_dir"])
    assert cp_local.parts[-3:] == ("audio", "test-job", "checkpoint")

    # ...and a successful job leaves no checkpoint residue anywhere: the
    # local checkpoint dir is pruned and nothing named checkpoint ships.
    assert not cp_local.exists()
    assert prefix.exists()
    assert not list(prefix.rglob("*checkpoint*"))
    assert all("checkpoint" not in p.parts for p in prefix.rglob("*"))


def test_failed_job_keeps_checkpoint_under_the_job_prefix(tmp_path):
    worker, runner, job, prefix = _setup(tmp_path, code=1)
    with pytest.raises(RuntimeError, match="exited 1"):
        worker.process_job(job)

    # The staging tree is still deleted...
    assert not (tmp_path / "tmp" / "test-job").exists()
    # ...but the checkpoint survives where a retry reads it: the job prefix.
    cp = prefix / "checkpoint" / "chapter-001.wav"
    assert cp.exists()
    assert cp.read_bytes() == b"mastered chapter one"
