"""Worker loop for the TTS worker. Claims jobs from Redis, runs recipe container, reports to coordinator."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import threading
import time
import uuid

import httpx
import redis

from worker.common.llm_client import llm_env, llm_settings_from_mapping
from worker.common.settings import flatten_worker_settings
from worker.common.storage import (
    _s3_key,
    checkpoint_location,
    download_dir,
    get_presigned,
    presign_job_objects,
    put_presigned,
    upload_dir,
)
from worker.tts.output_validator import validate_audiobook_output

logger = logging.getLogger("worker.tts")


class JobCancelled(Exception):
    """Raised when a job is cancelled while being processed."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        super().__init__(f"Job {job_id} was cancelled")


class RecipeRunner:
    """Runs the recipe container. Tests replace this with a stub."""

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
        raise NotImplementedError


class DockerRecipeRunner(RecipeRunner):
    def __init__(self, client=None):
        if client is not None:
            self.client = client
            return
        import docker

        self.client = docker.from_env()

    def run(
        self,
        image: str,
        input_dir: str,
        output_dir: str,
        env: dict,
        models_dir: str | None = None,
        cancel_check=None,
        checkpoint_dir: str | None = None,
        poll_seconds: float = 5,
    ) -> int:
        import docker.types
        from requests.exceptions import ConnectionError as RequestsConnectionError
        from requests.exceptions import ReadTimeout

        volumes = {
            input_dir: {"bind": "/input", "mode": "ro"},
            output_dir: {"bind": "/output", "mode": "rw"},
        }
        # #196: chapter checkpoints live under the job's storage prefix, not
        # in the staging output tree; the recipe writes them through this
        # mount (CHECKPOINT_DIR=/checkpoint) and the worker keeps them across
        # attempts, so a retry resumes completed chapters instead of
        # re-synthesizing them.
        if checkpoint_dir:
            volumes[str(checkpoint_dir)] = {"bind": "/checkpoint", "mode": "rw"}
        # Persistent model cache: engine weights download once, not per job
        # (#88). The worker owns the convention (env HF_HOME=/models/huggingface);
        # the runner only mounts the host dir at /models.
        if models_dir:
            volumes[str(models_dir)] = {"bind": "/models", "mode": "rw"}

        kwargs = {
            "image": image,
            "detach": True,
            "environment": env,
            "volumes": volumes,
        }
        # Attach a GPU request when the node declares one. GPU_DEVICE (set
        # by the supervisor from node.env) is the declaration that matters:
        # the Docker daemon resolves device_ids on the HOST, so this worker
        # container does not need to see any device file — and with
        # GPU_DEVICE=1 it only holds /dev/nvidia1 anyway. The old
        # os.path.exists('/dev/nvidia0') gate therefore never fired inside
        # the worker and recipe containers silently ran CPU-only (#101).
        # Bare-metal workers without GPU_DEVICE keep the presence fallback.
        device = os.environ.get("GPU_DEVICE", "").strip()
        if device and device.lower() != "all":
            kwargs["device_requests"] = [
                docker.types.DeviceRequest(
                    device_ids=[d.strip() for d in device.split(",") if d.strip()],
                    capabilities=[["gpu"]],
                )
            ]
        elif device.lower() == "all" or (not device and os.path.exists("/dev/nvidia0")):
            kwargs["device_requests"] = [docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])]
        # GPU or fail (#103): a TTS recipe container without a GPU device
        # request is a configuration error, and a failed GPU launch is
        # never retried on CPU — the job fails loudly instead.
        if "device_requests" not in kwargs:
            raise RuntimeError(
                "no GPU device request for the recipe container "
                "(GPU_DEVICE unset and no host NVIDIA device) — "
                "TTS is GPU-or-fail (#103)"
            )
        try:
            container = self.client.containers.run(**kwargs)
        except Exception as exc:
            raise RuntimeError(f"recipe container GPU launch failed: {exc}") from exc
        try:
            # Poll the container in short waits so a cancellation flag set
            # mid-run stops the container promptly instead of after the full
            # 7200s wait (#102). cancel_check raises JobCancelled; the finally
            # below then force-removes the running container.
            deadline = time.monotonic() + 7200
            while True:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Recipe container timed out after 7200s")
                try:
                    result = container.wait(timeout=poll_seconds)
                    break
                # docker-py surfaces a wait(timeout=) expiry as either a
                # requests ReadTimeout or a ConnectionError from the Unix
                # socket pool ("Read timed out"). Both mean "not finished
                # yet": check cancellation and keep polling until the
                # deadline, never abort the job on the first short poll.
                except (ReadTimeout, RequestsConnectionError):
                    if cancel_check is not None:
                        try:
                            cancel_check()
                        except JobCancelled:
                            try:
                                container.kill()
                            except Exception:
                                pass
                            raise
            code = int(result.get("StatusCode", 1))
            if code != 0:
                # Preserve the recipe's dying words (#105): the container's
                # last log lines are the only record of why it exited, and
                # the remove() below destroys them. Surface them in the
                # error so the job row carries the evidence.
                try:
                    tail = container.logs(tail=80)
                    if isinstance(tail, bytes):
                        tail = tail.decode("utf-8", errors="replace")
                    tail = tail.strip()
                except Exception:
                    tail = ""
                msg = f"Recipe container exited {code}"
                if tail:
                    msg += f"; last log lines:\n{tail}"
                raise RuntimeError(msg)
            return code
        finally:
            container.remove(force=True)


class TTSWorker:
    foreign_pin_backoff = 0.5
    _foreign_pin_logged_job_id: str | None = None

    def __init__(
        self,
        settings: dict,
        runner: RecipeRunner | None = None,
        http: httpx.Client | None = None,
        redis_client: redis.Redis | None = None,
    ):
        self.settings = settings
        self.runner = runner or DockerRecipeRunner()
        self.http = http or httpx.Client(timeout=30)
        self.redis = redis_client or redis.Redis(
            host=settings["redis_host"],
            port=settings["redis_port"],
            password=settings.get("redis_password") or None,
            db=settings.get("redis_db", 0),
        )
        self.worker_id = str(uuid.uuid4())
        self.node_id = settings["node_id"]
        self.coordinator_url = settings["coordinator_url"].rstrip("/")
        self.api_key = settings["api_key"]
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_interval = int(settings.get("heartbeat_interval_seconds", 30))
        self._raw_queue_payloads: dict[str, str] = {}
        self._foreign_pin_logged_job_id: str | None = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _presign(self, job: dict, objects: list[dict]) -> dict[str, str]:
        """Runtime-only per-object URLs from the claim-bound coordinator endpoint."""
        return presign_job_objects(
            self.coordinator_url,
            self.api_key,
            str(job["job_id"]),
            objects,
            job.get("_claim_token"),
            self.http,
        )

    def _download_s3_package(self, job: dict, package_url: str, dest_dir: str | os.PathLike) -> None:
        """Fetch a prep bundle from S3 with presigned GETs, no worker keys."""
        import pathlib

        bucket, _, prefix = package_url[len("s3://"):].partition("/")
        base = f"s3://{bucket}/{prefix.rstrip('/')}/"
        manifest_uri = base + "manifest.json"
        urls = self._presign(job, [{"key": _s3_key(manifest_uri), "method": "get"}])
        manifest = json.loads(get_presigned(urls[_s3_key(manifest_uri)], self.http))
        names = sorted(set(manifest.get("checksums") or {}) | {"manifest.json"})
        uris = [base + name for name in names]
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "get"} for uri in uris])
        for uri in uris:
            name = uri[len(base):]
            target = pathlib.Path(dest_dir) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(get_presigned(urls[_s3_key(uri)], self.http))

    def _upload_s3_output(self, job: dict, bucket: str, output_dir: str | os.PathLike) -> str:
        """Publish rendered audio with presigned PUTs; report its s3:// prefix."""
        import pathlib

        root = pathlib.Path(output_dir)
        files = [
            (path.relative_to(root).as_posix(), path.read_bytes())
            for path in sorted(root.rglob("*"))
            if path.is_file()
        ]
        prefix = f"audio/{job['job_id']}"
        uris = [f"s3://{bucket}/{prefix}/{name}" for name, _ in files]
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "put"} for uri in uris])
        for (_, data), uri in zip(files, uris):
            put_presigned(urls[_s3_key(uri)], data, self.http)
        return f"s3://{bucket}/{prefix}/"

    def _restore_checkpoints(self, job: dict, prefix: str, dest) -> None:
        """Fetch this job's completed-chapter checkpoints (#196).

        `prefix` is the s3:// checkpoint prefix under the job's storage
        prefix; `dest` is the local dir the recipe container mounts. The
        manifest is written last by _persist_checkpoints, so its presence
        means the listed chapter WAVs were uploaded as a set. A missing or
        unreadable manifest is a clean start, not a failure.
        """
        manifest_uri = prefix + "manifest.json"
        try:
            urls = self._presign(job, [{"key": _s3_key(manifest_uri), "method": "get"}])
            manifest = json.loads(get_presigned(urls[_s3_key(manifest_uri)], self.http))
        except Exception as exc:  # noqa: BLE001 - absent manifest = first attempt
            logger.info("No readable checkpoint manifest at %s (%s); starting clean", manifest_uri, exc)
            return
        # Names must be plain filenames: a manifest must never steer writes
        # outside the checkpoint dir.
        names = [
            name for name in manifest.get("files", [])
            if name and pathlib.Path(name).name == name
        ]
        if not names:
            return
        uris = [prefix + name for name in names]
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "get"} for uri in uris])
        restored = 0
        for name, uri in zip(names, uris):
            try:
                (pathlib.Path(dest) / name).write_bytes(get_presigned(urls[_s3_key(uri)], self.http))
                restored += 1
            except Exception as exc:  # noqa: BLE001 - resume with what is readable
                logger.warning("Checkpoint %s unavailable: %s", uri, exc)
        logger.info("Restored %d/%d chapter checkpoints from %s", restored, len(names), prefix)

    def _persist_checkpoints(self, job: dict, prefix: str | None, src) -> None:
        """Upload this attempt's completed-chapter checkpoints (#196).

        Runs before the staging tree is deleted, on success and on failure:
        a failed attempt's finished chapters are exactly what the retry
        resumes. The manifest goes last so a half-uploaded set is never
        treated as complete.
        """
        if not prefix:
            return
        files = sorted(pathlib.Path(src).glob("chapter-*.wav"))
        if not files:
            return
        uri_of = {path.name: prefix + path.name for path in files}
        manifest_uri = prefix + "manifest.json"
        objects = [{"key": _s3_key(uri), "method": "put"} for uri in uri_of.values()]
        objects.append({"key": _s3_key(manifest_uri), "method": "put"})
        urls = self._presign(job, objects)
        for name, uri in uri_of.items():
            put_presigned(urls[_s3_key(uri)], (pathlib.Path(src) / name).read_bytes(), self.http)
        put_presigned(
            urls[_s3_key(manifest_uri)],
            json.dumps({"files": sorted(uri_of)}).encode(),
            self.http,
        )
        logger.info("Persisted %d chapter checkpoints to %s", len(files), prefix)

    def check_cancelled(self, job_id: str) -> None:
        """Check if a job has been cancelled. Raises JobCancelled if so."""
        if self.redis.exists(f"job:cancel:{job_id}"):
            self.redis.delete(f"job:cancel:{job_id}")
            raise JobCancelled(job_id)

    def _cancel_check(self, job_id: str):
        """Callable the recipe runner polls while the container runs:
        raises JobCancelled when the cancel flag is set (#102)."""

        def check() -> None:
            self.check_cancelled(job_id)

        return check

    def _start_job_heartbeat(self, job_id: str) -> None:
        """Start a background thread that updates the worker heartbeat in
        Redis and renews the coordinator claim lease (#125 item 6)."""
        self._heartbeat_stop.clear()

        def _beat():
            while not self._heartbeat_stop.is_set():
                try:
                    self.redis.set(
                        f"worker:heartbeat:{self.worker_id}",
                        json.dumps({"job_id": job_id, "ts": time.time()}),
                        ex=self._heartbeat_interval * 4,
                    )
                except Exception as e:
                    logger.warning("Heartbeat update failed: %s", e)
                #125 item 6: also renew the coordinator claim lease while
                # the job runs — heartbeat_worker extends the unexpired
                # job_claims lease, so a job outlasting claim_lease_seconds
                # is not reclaimed and /complete is not stale_claim.
                try:
                    self.heartbeat(job_id)
                except Exception as e:
                    logger.warning("Coordinator heartbeat failed: %s", e)
                self._heartbeat_stop.wait(self._heartbeat_interval)

        self._heartbeat_thread = threading.Thread(target=_beat, daemon=True)
        self._heartbeat_thread.start()

    def _stop_job_heartbeat(self) -> None:
        """Stop the background heartbeat thread."""
        self._heartbeat_stop.set()
        if self._heartbeat_thread:
            self._heartbeat_thread.join(timeout=5)
            self._heartbeat_thread = None
        self.redis.delete(f"worker:heartbeat:{self.worker_id}")

    def register(self) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/workers/register",
            headers=self._headers(),
            json={
                "worker_id": self.worker_id,
                "node_id": self.node_id,
                "type": "tts",
                "queues": ["convert"],
                "capabilities": {
                    "llm_slots": llm_settings_from_mapping(self.settings).slots,
                },
            },
        )
        response.raise_for_status()

    def heartbeat(self, current_job: str | None = None) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/workers/{self.worker_id}/heartbeat",
            headers=self._headers(),
            json={"status": "idle", "current_job": current_job},
        )
        response.raise_for_status()

    def claim_job(self, timeout: int = 30) -> dict | None:
        result = self.redis.blmove(
            "convert:pending", "convert:processing",
            timeout=timeout,
            src="RIGHT", dest="LEFT"
        )
        if result is None:
            return None
        job = json.loads(result)
        job_id = job.get("job_id")
        # #107: a pinned job rides the normal queue.
        # If it targets another worker, put the exact popped message back and let that worker take
        # it; the coordinator still enforces the pin on the claim call.
        target = job.get("target_worker")
        if target and str(target) != str(self.worker_id):
            if str(job_id) != self._foreign_pin_logged_job_id:
                logger.info("Skipping job %s pinned to worker %s", job_id, target)
                self._foreign_pin_logged_job_id = str(job_id)
            else:
                logger.debug("Still skipping job %s pinned to worker %s", job_id, target)
            self.redis.lpush("convert:pending", result)
            self.redis.lrem("convert:processing", 1, result)
            time.sleep(self.foreign_pin_backoff)
            return None
        self._raw_queue_payloads[str(job_id)] = result
        # #125 P5 (COS ruling 2026-12-05): claim with the coordinator. It
        # issues the token and returns the authoritative job row (#125 item
        # 5 — no broad node read needed). The Redis job:claims hset stays:
        # the reaper's liveness contract reads it.
        response = self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/claim",
            headers=self._headers(),
            json={"worker_id": self.worker_id},
        )
        if response.status_code == 409:
            # Refused (terminal job, lease held elsewhere, ...): ack the
            # popped copy so the run loop does not spin on it.
            logger.warning("Claim refused for job %s: %s", job_id, response.text)
            self.ack_job(job)
            return None
        response.raise_for_status()
        claimed = response.json()
        job.update(claimed.get("job") or {})
        claim_token = claimed["claim_token"]
        job["_claim_token"] = claim_token
        self.redis.hset("job:claims", job_id, f"{time.time()}:{claim_token}")
        return job

    def ack_job(self, job: dict) -> None:
        """Remove job from processing queue after successful completion."""
        job_id = job.get("job_id")
        raw = self._raw_queue_payloads.pop(str(job_id))
        self.redis.lrem("convert:processing", 1, raw)
        self.redis.hdel("job:claims", job_id)

    def nack_job(self, job: dict, error: str) -> None:
        """Remove job from processing queue after failure."""
        job_id = job.get("job_id")
        raw = self._raw_queue_payloads.pop(str(job_id))
        self.redis.lrem("convert:processing", 1, raw)
        self.redis.hdel("job:claims", job_id)

    def process_job(self, job: dict) -> dict:
        job_id = job["job_id"]
        self._start_job_heartbeat(job_id)
        try:
            return self._process_job_inner(job, job_id)
        finally:
            self._stop_job_heartbeat()

    def _process_job_inner(self, job: dict, job_id: str) -> dict:
        recipe = job.get("voice_recipe", {})
        image = recipe.get("image") or self.settings.get("default_recipe_image") or os.environ.get("DEFAULT_RECIPE_IMAGE") or "audiobook-recipe-michael-cosyvoice:local"

        import pathlib
        import shutil

        # Bind mounts are resolved by the Docker daemon on the HOST. A
        # container-local tempfile.TemporaryDirectory() does not exist there,
        # so the recipe container would receive an empty /input (#92). Stage
        # job data under the storage root, which is mounted into this worker
        # at the same absolute path the daemon binds from.
        storage_root = str(self.settings.get("storage_root") or "/var/lib/audiobook").rstrip("/")
        job_root = pathlib.Path(storage_root) / "tmp" / job_id
        input_dir = job_root / "input"
        output_dir = job_root / "output"
        # #196: chapter checkpoints are resume state for THIS job, so they
        # live under the job's own storage prefix — never in the staging tree
        # (deleted below on every exit) and never in the output dir (uploaded
        # as payload). A job-level retry reuses the job_id, so the next
        # attempt finds them and the recipe skips completed chapters.
        storage_prefix = (
            job.get("output_prefix")
            or self.settings.get("output_prefix")
            or f"file://{storage_root}/audio/{job_id}/"
        )
        checkpoint_dir, checkpoint_s3_prefix = checkpoint_location(storage_prefix, storage_root)
        input_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        try:

            package_url = job.get("package_url") or job.get("input_url") or ""
            if not package_url:
                raise RuntimeError("convert job missing package_url and input_url")
            self.check_cancelled(job_id)
            if checkpoint_s3_prefix:
                self._restore_checkpoints(job, checkpoint_s3_prefix, checkpoint_dir)
            if package_url.startswith("s3://"):
                self._download_s3_package(job, package_url, input_dir)
            else:
                download_dir(package_url, input_dir)
            self.check_cancelled(job_id)

            env = {
                "RECIPE_VERSION": recipe.get("version", ""),
                "PERFORMANCE_STYLE": job.get("performance_style", "neutral"),
                "COVER_ART": "/input/cover.jpg",
                "CHECKPOINT_DIR": "/checkpoint",
            }
            env.update(llm_env(llm_settings_from_mapping(self.settings)))

            # Persistent model cache: mount <storage_root>/models into the
            # recipe container at /models and point HF_HOME there, so engine
            # weights download once instead of per job (#88). An unwritable
            # storage root degrades to a container-local HF cache (per-job
            # download) instead of failing the job.
            models_dir: pathlib.Path | None = pathlib.Path(storage_root) / "models"
            try:
                models_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning(
                    "Model cache dir %s unavailable (%s); recipe will use a container-local cache",
                    models_dir, exc,
                )
                models_dir = None
            if models_dir:
                env["HF_HOME"] = "/models/huggingface"

            code = self.runner.run(
                image, str(input_dir), str(output_dir), env,
                models_dir=str(models_dir) if models_dir else None,
                cancel_check=self._cancel_check(job_id),
                checkpoint_dir=str(checkpoint_dir),
            )
            self.check_cancelled(job_id)
            if code != 0:
                raise RuntimeError(f"Recipe container exited {code}")

            # Packaging gate (#185): the container the recipe shipped is
            # read back here, before upload and before /complete — a file
            # whose stik/chapters/brand do not match the docs fails the
            # job instead of reaching the coordinator as a success.
            packaging_errors = validate_audiobook_output(str(output_dir))
            if packaging_errors:
                raise RuntimeError(
                    "packaging validation failed: " + "; ".join(packaging_errors)
                )

            root = storage_root
            bucket = (
                package_url[len("s3://"):].partition("/")[0]
                if package_url.startswith("s3://")
                else self.settings.get("s3_bucket", "")
            )
            if package_url.startswith("s3://"):
                output_url = self._upload_s3_output(job, bucket, output_dir)
            else:
                output_prefix = self.settings.get("output_prefix") or f"file://{root}/audio/{job_id}/"
                output_url = upload_dir(output_dir, output_prefix)
            self.check_cancelled(job_id)
        except JobCancelled:
            # A cancelled job is never retried, so its resume state is dead;
            # do not leave checkpoint residue behind for a job that ships
            # nothing.
            shutil.rmtree(checkpoint_dir, ignore_errors=True)
            raise
        finally:
            # #196: resume state must outlive the staging tree. Persist this
            # attempt's chapter checkpoints to the job's storage prefix
            # before the staging dir is deleted, so the next attempt (this
            # node or another) resumes instead of re-synthesizing. Best
            # effort: a persist failure must never mask the job's own error.
            try:
                self._persist_checkpoints(job, checkpoint_s3_prefix, checkpoint_dir)
            except Exception as exc:  # noqa: BLE001 - cleanup is best effort
                logger.warning("Checkpoint persist failed for %s: %s", job_id, exc)
            # Job staging cleanup; a crash leaves inert data under
            # <storage_root>/tmp/, never a broken bind path.
            shutil.rmtree(job_root, ignore_errors=True)

        self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/complete",
            headers=self._headers(),
            json={"output_url": output_url, "claim_token": job.get("_claim_token")},
        )
        # #196: the job is complete, so its resume state is spent. The local
        # copy is removed here; the s3:// copy is pruned coordinator-side
        # when it records the completion (workers hold no delete rights).
        shutil.rmtree(checkpoint_dir, ignore_errors=True)

        return {"job_id": job_id, "output_url": output_url}

    def run(self, max_jobs: int | None = None) -> None:
        self.register()
        jobs_processed = 0
        while max_jobs is None or jobs_processed < max_jobs:
            try:
                job = self.claim_job(timeout=10)
            except Exception:
                time.sleep(5)
                continue
            if job is None:
                self.heartbeat()
                continue
            jobs_processed += 1
            try:
                job_id = job["job_id"]
                # #125 item 5: no broad node job read. The claim response
                # (claim_job) carries the authoritative job row, and a job
                # that is no longer claimable never reaches here: claim_job
                # acks the popped copy and returns None on a 409.
                self.heartbeat(job_id)
                self.process_job(job)
                self.ack_job(job)
            except JobCancelled as exc:
                # Cancelled job: drop the claim, do not post /fail — the
                # coordinator already flipped the row to cancelled (#102).
                logger.info("Job %s cancelled; stopping the worker on this job", exc.job_id)
                self.nack_job(job, "cancelled")
            except Exception as exc:
                logger.error("Job %s failed: %s", job.get("job_id"), exc)
                try:
                    self.http.post(
                        f"{self.coordinator_url}/jobs/{job['job_id']}/fail",
                        headers=self._headers(),
                        json={"error": str(exc), "claim_token": job.get("_claim_token")},
                    )
                except Exception:
                    pass
                self.nack_job(job, str(exc))
        self.http.delete(f"{self.coordinator_url}/workers/{self.worker_id}", headers=self._headers())


def _expand_env(value):
    import re

    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}")

    def repl(match):
        var = match.group(1)
        default = match.group(3)
        return os.environ.get(var, default if default is not None else "")

    if isinstance(value, str):
        return pattern.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


def main() -> None:
    import yaml

    path = os.environ.get("TTS_WORKER_CONFIG", "config/worker-tts.yaml")
    with open(path) as f:
        raw = _expand_env(yaml.safe_load(f))
    settings = flatten_worker_settings(raw)
    worker = TTSWorker(settings)
    worker.run()


if __name__ == "__main__":
    main()
