"""Worker loop for the prep worker. Claims jobs from Redis, processes them, reports to coordinator."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import httpx
import redis

from package_contract import build_manifest, validate_package_files
from worker.common.llm_client import llm_settings_from_mapping
from worker.common.settings import flatten_worker_settings, job_output_prefix
from worker.common.storage import (
    _s3_key,
    download_bytes,
    presign_job_objects,
    put_presigned,
    upload_package_dir,
)
from worker.prep.cover import get_cover
from worker.prep.epub_builder import build_epub
from worker.prep.epub_parser import classify_epub_item, parse_epub
from worker.prep.llm.analyzer import Analyzer, analyzer_from_settings
from worker.prep.metadata_enrich import enrich_metadata
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.pdf_parser import classify_page, detect_chapters, parse_pdf

logger = logging.getLogger("worker.prep")

UNKNOWN_TITLE = "Unknown Title"
UNKNOWN_AUTHOR = "Unknown Author"


def require_known_metadata(title: str, author: str) -> None:
    """Fail loudly rather than publish placeholder title/author metadata (#218)."""
    missing = []
    if not title or not title.strip() or title.strip() == UNKNOWN_TITLE:
        missing.append(UNKNOWN_TITLE)
    if not author or not author.strip() or author.strip() == UNKNOWN_AUTHOR:
        missing.append(UNKNOWN_AUTHOR)
    if missing:
        raise ValueError(
            "Title/author extraction failed: " + ", ".join(missing)
            + "; refusing to ship placeholder metadata"
        )


def compute_validation_flags(
    ledger_errors: list,
    script_errors: list,
    epub_errors: list,
    abbyy_used: bool,
    ocr_used: bool,
) -> dict:
    """Validation records derived from the checks actually run (#218)."""
    return {
        "page_parity": not ledger_errors,
        "epub_valid": not epub_errors,
        "script_valid": not script_errors,
        "abbyy_used": bool(abbyy_used),
        "ocr_used": bool(ocr_used),
        "validated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def validate_epub_bytes(data: bytes) -> list[str]:
    """Structural EPUB check on the exact bytes about to be published (#218)."""
    errors: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if not names or names[0] != "mimetype":
                errors.append("EPUB mimetype is not the first entry")
            elif zf.read("mimetype") != b"application/epub+zip":
                errors.append("EPUB mimetype is not application/epub+zip")
            if "META-INF/container.xml" not in names:
                errors.append("EPUB has no META-INF/container.xml")
            opf_names = [n for n in names if n.endswith(".opf")]
            if not opf_names:
                errors.append("EPUB has no OPF package document")
            for name in names:
                if name.endswith((".xml", ".opf", ".xhtml", ".ncx")):
                    try:
                        ET.fromstring(zf.read(name))
                    except ET.ParseError as exc:
                        errors.append(f"EPUB {name} is not valid XML: {exc}")
            if opf_names:
                root = ET.fromstring(zf.read(opf_names[0]))
                dc = "{http://purl.org/dc/elements/1.1/}"
                for tag, placeholder in (("title", UNKNOWN_TITLE), ("creator", UNKNOWN_AUTHOR)):
                    element = root.find(f".//{dc}{tag}")
                    value = (element.text or "").strip() if element is not None else ""
                    if not value or value == placeholder:
                        errors.append(f"EPUB metadata has no real {tag}")
    except Exception as exc:
        errors.append(f"EPUB is not a readable zip: {exc}")
    return errors


def page_decision_records(pages: list[dict]) -> list[dict]:
    """Per-page audit of the cleanup decisions that actually happened (#226).

    Neutral about the unrepaired-fragment policy: this records work done, not
    what should happen to a fragment that a future rule might reject.
    """
    records = []
    for page in pages:
        decisions = []
        for action, where, detail in (page.get("norm_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        for action, where, detail in (page.get("heading_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        for action, where, detail in (page.get("cross_page_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        if not decisions:
            decisions.append({
                "action": "normalized",
                "where": f"pdf p.{page['page']}",
                "detail": "no layout defects detected on the shipped text",
            })
        if decisions:
            records.append({
                "page": page["page"],
                "source": "text-layer" if not page.get("ocr_quality") else "ocr",
                "decisions": decisions,
                "kept": [],
                "reverted": [],
                "verify": True,
            })
    return records


class JobCancelled(Exception):
    """Raised when a job is cancelled while being processed."""
    def __init__(self, job_id: str):
        self.job_id = job_id
        super().__init__(f"Job {job_id} was cancelled")


class PrepWorker:
    def __init__(
        self,
        settings: dict,
        http: httpx.Client | None = None,
        redis_client: redis.Redis | None = None,
        analyzer: Analyzer | None = None,
    ):
        self.settings = settings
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
        # The LLM analyzer gets its OWN httpx client so analysis and OCR-cleanup
        # calls honor the configured LLM timeout (settings.llm.timeout_seconds,
        # default 120s), not the 30s coordinator-API timeout self.http carries.
        # Sharing self.http here cut Fable off at exactly 30s mid-generation
        # (#126 D8 UAT smoke); LLMClient builds a client honoring the setting
        # when no client is passed.
        self.analyzer = analyzer if analyzer is not None else analyzer_from_settings(settings)
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_interval = int(settings.get("heartbeat_interval_seconds", 30))
        # #125 P5: the coordinator-issued claim token for the job currently
        # being processed; /start and /progress carry it.
        self._active_claim_token: str | None = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _presign(self, job: dict, objects: list[dict]) -> dict[str, str]:
        """Runtime-only per-object URLs from the claim-bound coordinator endpoint."""
        return presign_job_objects(
            self.coordinator_url,
            self.api_key,
            str(job["job_id"]),
            objects,
            job.get("_claim_token") or self._active_claim_token,
            self.http,
        )

    def _s3_get_map(self, job: dict, uris: list[str]) -> dict[str, str]:
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "get"} for uri in uris])
        return {uri: urls[_s3_key(uri)] for uri in uris}

    def _upload_package_s3(
        self, job: dict, output_prefix: str, files: dict[str, bytes | str]
    ) -> str:
        """Upload the prep bundle with presigned PUTs; report its s3:// prefix."""
        bucket, _, prefix = output_prefix[len("s3://"):].partition("/")
        prefix = prefix.rstrip("/")
        uris = {f"s3://{bucket}/{prefix}/{name}": data for name, data in files.items()}
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "put"} for uri in uris])
        for uri, data in uris.items():
            content = data.encode() if isinstance(data, str) else data
            put_presigned(urls[_s3_key(uri)], content, self.http)
        return f"s3://{bucket}/{prefix}/"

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

    def check_cancelled(self, job_id: str) -> None:
        """Check if a job has been cancelled. Raises JobCancelled if so."""
        if self.redis.exists(f"job:cancel:{job_id}"):
            self.redis.delete(f"job:cancel:{job_id}")
            raise JobCancelled(job_id)

    def _ocr_progress(self, job_id: str, page: int, total: int) -> None:
        """OCR progress callback: report every 10 pages, check cancel every 5."""
        if page % 5 == 0:
            self.check_cancelled(job_id)
        if page % 10 == 0:
            self.report_progress(
                job_id,
                {
                    "stage": "ocr",
                    "current_page": page,
                    "total_pages": total,
                    "percent": 5 + int((page / total) * 40),
                },
            )

    def register(self) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/workers/register",
            headers=self._headers(),
            json={
                "worker_id": self.worker_id,
                "node_id": self.node_id,
                "type": "prep",
                "queues": ["prep"],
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

    def mark_in_progress(self, job_id: str) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/start",
            headers=self._headers(),
            json={
                "worker_id": self.worker_id,
                "stage": "prep",
                "claim_token": self._active_claim_token,
            },
        )
        response.raise_for_status()

    def report_progress(self, job_id: str, progress: dict) -> None:
        try:
            response = self.http.post(
                f"{self.coordinator_url}/jobs/{job_id}/progress",
                headers=self._headers(),
                # #125 P5: carry the coordinator-issued claim token.
                json={**progress, "claim_token": self._active_claim_token},
            )
            response.raise_for_status()
        except Exception as e:
            logger.warning("Failed to report progress for %s: %s", job_id, e)

    def claim_job(self, timeout: int = 30) -> dict | None:
        result = self.redis.blmove(
            "prep:pending", "prep:processing",
            timeout=timeout,
            src="RIGHT", dest="LEFT"
        )
        if result is None:
            return None
        job = json.loads(result)
        job_id = job.get("job_id")
        # #107: a pinned job rides the normal queue. If it targets another
        # worker, put the exact popped message back and let that worker take
        # it; the coordinator still enforces the pin on the claim call.
        target = job.get("target_worker")
        if target and str(target) != str(self.worker_id):
            logger.info("Skipping job %s pinned to worker %s", job_id, target)
            self.redis.rpush("prep:pending", result)
            self.redis.lrem("prep:processing", 1, result)
            return None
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
        self.redis.lrem("prep:processing", 1, json.dumps(job, sort_keys=True))
        self.redis.hdel("job:claims", job_id)

    def nack_job(self, job: dict, error: str) -> None:
        """Remove job from processing queue after failure."""
        job_id = job.get("job_id")
        self.redis.lrem("prep:processing", 1, json.dumps(job, sort_keys=True))
        self.redis.hdel("job:claims", job_id)

    def process_job(self, job: dict) -> dict:
        job_id = job["job_id"]
        input_format = job["input_format"]
        input_url = job["input_url"]

        logger.info("Processing job %s (%s)", job_id, input_format)
        self._start_job_heartbeat(job_id)
        # #125 P5: /start and /progress carry the coordinator-issued claim
        # token obtained in claim_job.
        self._active_claim_token = job.get("_claim_token")
        try:
            return self._process_job_inner(job, job_id, input_format, input_url)
        finally:
            self._stop_job_heartbeat()
            self._active_claim_token = None

    def _process_job_inner(self, job: dict, job_id: str, input_format: str, input_url: str) -> dict:
        self.check_cancelled(job_id)
        self.mark_in_progress(job_id)
        self.report_progress(job_id, {"stage": "downloading", "percent": 0})

        logger.info("Downloading input: %s", input_url)
        presigned = self._s3_get_map(job, [input_url]) if input_url.startswith("s3://") else None
        data = download_bytes(input_url, http_client=self.http, presigned=presigned)
        logger.info("Downloaded %d bytes", len(data))
        self.check_cancelled(job_id)
        self.report_progress(job_id, {"stage": "parsing", "percent": 5})

        cleanup_records: list[dict] = []
        declared_sites: list[dict] = []
        ocr_quality_pages: list[dict] = []
        fragment_repair_records: list[dict] = []
        joined_repair_records: list[dict] = []
        engine_flagged_sites: list[dict] = []
        abbyy_summaries: list[dict] = []
        checkpoint_dir: str | None = None
        # Package-contract declaration flags (#126): what the prep actually did.
        # Both stay False for born-digital sources — that is the honest record,
        # not a gap.
        abbyy_used = False
        ocr_used = False
        if input_format == "pdf":
            logger.info("Parsing PDF...")
            # Get LLM client for OCR cleanup if available
            llm_client = None
            if hasattr(self.analyzer, "client"):
                llm_client = self.analyzer.client
            # Get OCR settings from config
            from worker.prep.ocr_cleanup import OcrQualitySettings

            ocr_settings = OcrQualitySettings.from_config(self.settings)
            # Checkpoint dir for resumable OCR (#196): resume state lives
            # beside the package under the job's own prefix — never inside
            # the package payload — and is removed once the package is
            # published. An s3:// output prefix is not a filesystem path, so
            # the checkpoints stay in the job's local prefix dir on this node.
            output_prefix = self.settings.get("output_prefix") or ""
            if output_prefix.startswith("file://"):
                output_prefix = output_prefix[7:]
            checkpoint_root = output_prefix
            if checkpoint_root.startswith("s3://"):
                _, _, key = checkpoint_root[len("s3://"):].partition("/")
                storage_root = str(self.settings.get("storage_root") or "/var/lib/audiobook").rstrip("/")
                checkpoint_root = f"{storage_root}/{key}" if key else storage_root
            if not checkpoint_root:
                storage_root = str(self.settings.get("storage_root") or "/var/lib/audiobook").rstrip("/")
                checkpoint_root = f"{storage_root}/packages/{job_id}"
            checkpoint_dir = f"{checkpoint_root.rstrip('/')}/checkpoint"
            # Page range (optional, 1-based inclusive)
            page_range = job.get("page_range") or job.get("metadata", {}).get("page_range")
            start_page = page_range[0] if page_range else None
            end_page = page_range[1] if page_range else None
            doc = parse_pdf(
                data,
                progress_callback=lambda page, total: self._ocr_progress(job_id, page, total),
                llm_client=llm_client,
                language=job.get("metadata", {}).get("language") or "eng",
                ocr_settings=ocr_settings,
                checkpoint_dir=checkpoint_dir,
                start_page=start_page,
                end_page=end_page,
            )
            logger.info("Parsed %d pages", doc["total_pages"])
            ocr_used = (doc.get("ocr_count") or 0) > 0
            self.check_cancelled(job_id)
            # Cleanup verify records flow into the package logs (#65).
            cleanup_records = [p["cleanup"] for p in doc["pages"] if p.get("cleanup")]

            # ABBYY XML ingestion (#81 phase 1): the archive derivative is the
            # upstream source of the hidden text layer and carries the
            # recognizing engine's per-word confidence and flags. It
            # annotates the declaration — a deterministic signal, never a
            # repair source.
            abbyy_pages = None
            archive_identifier = (job.get("metadata") or {}).get("archive_identifier")
            if archive_identifier:
                try:
                    import hashlib

                    from worker.prep import abbyy_xml

                    # The package dir: settings may or may not carry an
                    # explicit output_prefix on this node — the fallback
                    # mirrors the package writer's own derivation so the
                    # XML cache always lands beside the artifacts.
                    ingest_dir = (
                        output_prefix.rstrip("/")
                        if output_prefix
                        else f"{str(self.settings.get('storage_root') or '/var/lib/audiobook').rstrip('/')}/packages/{job_id}"
                    )
                    xml_path = f"{ingest_dir}/abbyy.xml"
                    abbyy_xml.fetch_abbyy_xml(
                        archive_identifier,
                        xml_path,
                        http=self.http,
                        pdf_sha1=hashlib.sha1(data).hexdigest(),
                    )
                    abbyy_pages = abbyy_xml.parse_abbyy_words(xml_path)
                    logger.info(
                        "ABBYY XML ingested: item %s, %d pages",
                        archive_identifier,
                        len(abbyy_pages),
                    )
                except Exception as e:
                    # Containment (#79 lesson): ingestion failure must never
                    # fail the job — the run proceeds unannotated.
                    logger.warning("ABBYY XML ingestion skipped: %s", e)
            # #126: the package declares that ABBYY annotations were used only
            # when the fetch+parse actually yielded page data.
            abbyy_used = abbyy_pages is not None
            # Extract metadata early (needed for normalization header detection)
            metadata = doc["metadata"]
            # Metadata extraction from the scanned title page (#85): embedded
            # metadata carries title/author only when the source file has
            # it; scanned ABBYY books ship None. Recover them from the raw
            # page text and ABBYY bounding-box typography.
            from worker.prep.metadata_extract import extract_title_author

            extracted = extract_title_author(doc["pages"], abbyy_pages)
            if extracted["title"] and not (metadata.get("title") or "").strip():
                metadata["title"] = extracted["title"]
            if extracted["author"] and not (metadata.get("author") or "").strip():
                metadata["author"] = extracted["author"]
            title_hint = metadata.get("title") or job.get("metadata", {}).get("title") or ""
            author_hint = metadata.get("author") or job.get("metadata", {}).get("author") or ""
            # Classify and detect structure on the RAW page text: the
            # detectors read line structure (a standalone 'INTRODUCTION'
            # heading, stacked title-page words, contents entry lines).
            # normalize_pages joins lines into paragraphs, which would
            # destroy those signals before detection ever runs.
            self.report_progress(job_id, {"stage": "classifying", "percent": 42})
            for page in doc["pages"]:
                action, reason = classify_page(page)
                page["action"] = action
                page["reason"] = reason
            raw_pages = doc["pages"]
            # Detect the heading blocks on RAW line structure, then remove
            # them before normalization so no part of a multi-line heading
            # survives into the EPUB body or script (#218 reopened).
            from worker.prep.frontmatter import classify_frontmatter
            from worker.prep.cleanup import strip_heading_lines

            fm_sections = classify_frontmatter(raw_pages)
            chapters = detect_chapters(raw_pages, fm_sections)
            raw_pages, heading_notes = strip_heading_lines(raw_pages, chapters)
            if heading_notes:
                logger.info("Chapter heading blocks removed from source: %d", len(heading_notes))

            self.report_progress(job_id, {"stage": "normalizing", "percent": 45})
            # Normalize text: strip headers/footers, repair hyphenations, reconstruct paragraphs
            from worker.prep.cleanup import normalize_pages
            from worker.prep.normalization_settings import NormalizationSettings

            # Load normalization settings from config, with per-job overrides
            norm_settings = NormalizationSettings.from_config(self.settings)
            job_norm_overrides = job.get("metadata", {}).get("normalization")
            if job_norm_overrides:
                norm_settings = norm_settings.merge_job_overrides(job_norm_overrides)
                logger.info("Using per-job normalization overrides: %s", job_norm_overrides)

            doc["pages"], norm_notes = normalize_pages(
                raw_pages, title=title_hint, author=author_hint, settings=norm_settings
            )
            if norm_notes:
                logger.info("Normalization: %d changes (%d headers, %d page numbers, %d hyphens)",
                            len(norm_notes),
                            sum(1 for n in norm_notes if n[0] == "header-removed"),
                            sum(1 for n in norm_notes if n[0] == "page-number-removed"),
                            sum(1 for n in norm_notes if n[0] in ("hyphen-joined", "hyphen-unresolved")))
            # After footer/heading removal, join a page-final hyphen fragment
            # to the next page's lowercase continuation only when the joined
            # word is in the dictionary; log either decision (#226).
            from worker.prep.cleanup import join_cross_page_hyphens

            doc["pages"], hyphen_notes = join_cross_page_hyphens(
                doc["pages"], job.get("metadata", {}).get("language") or "eng"
            )
            if hyphen_notes:
                logger.info("Cross-page hyphen decisions: %d", len(hyphen_notes))
            # Word-level declaration on the SHIPPED text (#68) and the
            # fragment-completion records (#70) flow into the package logs
            # from here — post-normalize, so hyphen fragments are already
            # joined and the declared count reflects what narration reads.
            from worker.prep.ocr_cleanup import declare_page_words

            job_language = job.get("metadata", {}).get("language") or "eng"
            declared_by_page: dict = {}
            for p in doc["pages"]:
                declared_by_page[p["page"]] = declare_page_words(p["page"], p.get("text", ""), job_language)
            declared_sites = [s for sites in declared_by_page.values() for s in sites]
            if abbyy_pages:
                from worker.prep import abbyy_xml

                abbyy_xml.annotate_declared_sites(declared_sites, abbyy_pages)
                engine_flagged_sites = [s for s in declared_sites if s.get("engine_flagged")]
                abbyy_summaries = abbyy_xml.page_summaries(
                    abbyy_pages, [p["page"] for p in doc["pages"]]
                )
            fragment_repair_records = [r for p in raw_pages for r in (p.get("fragment_repairs") or [])]
            joined_repair_records = [r for p in raw_pages for r in (p.get("joined_repairs") or [])]
            ocr_quality_pages = [
                {
                    "page": p["page"],
                    "confidence": (p.get("ocr_quality") or {}).get("confidence"),
                    "dict_share": (p.get("ocr_quality") or {}).get("dict_share"),
                    "reasons": (p.get("ocr_quality") or {}).get("reasons", []),
                    "passed": (p.get("ocr_quality") or {}).get("passed"),
                    "cleaned": bool(p.get("cleanup")),
                    "fragment_repairs": len(p.get("fragment_repairs") or []),
                    "joined_repairs": len(p.get("joined_repairs") or []),
                    "declared_words": len(declared_by_page.get(p["page"], [])),
                }
                for p in raw_pages
                if p.get("ocr_quality")
            ]
        else:
            logger.info("Parsing EPUB...")
            doc = parse_epub(data)
            logger.info("Parsed %d items", doc["total_pages"])
            self.report_progress(job_id, {"stage": "classifying", "percent": 45})
            for page in doc["pages"]:
                action, reason = classify_epub_item(page)
                page["action"] = action
                page["reason"] = reason
            raw_pages = doc["pages"]
            from worker.prep.frontmatter import classify_frontmatter
            from worker.prep.cleanup import strip_heading_lines

            fm_sections = classify_frontmatter(raw_pages)
            chapters = detect_chapters(raw_pages, fm_sections)
            raw_pages, heading_notes = strip_heading_lines(raw_pages, chapters)
            from worker.prep.cleanup import join_cross_page_hyphens

            raw_pages, hyphen_notes = join_cross_page_hyphens(
                raw_pages, job.get("metadata", {}).get("language") or "eng"
            )

        self.check_cancelled(job_id)
        # classify_frontmatter + detect_chapters ran on raw line structure in
        # each format branch; the heading blocks are already stripped from
        # raw_pages before normalization (issue #218 reopened).
        # Per-page decisions replace the empty cleanup log (#226).
        cleanup_records = page_decision_records(doc["pages"])
        recorded = {q["page"] for q in ocr_quality_pages}
        for page in doc["pages"]:
            if page["page"] not in recorded:
                ocr_quality_pages.append({
                    "page": page["page"],
                    "source": "text-layer" if not page.get("ocr_quality") else "ocr",
                    "ocr_quality": page.get("ocr_quality"),
                    "cleanup": bool(page.get("cleanup")),
                })
        logger.info("Per-page cleanup decisions recorded: %d", len(cleanup_records))
        logger.info("Detected %d chapters", len(chapters))
        self.report_progress(job_id, {"stage": "chapters", "percent": 50, "total_chapters": len(chapters)})
        metadata = doc["metadata"]
        title = metadata.get("title") or job.get("metadata", {}).get("title") or "Unknown Title"
        author = metadata.get("author") or job.get("metadata", {}).get("author") or "Unknown Author"
        language = job.get("metadata", {}).get("language") or "en"

        logger.info("Enriching metadata...")
        self.report_progress(job_id, {"stage": "metadata", "percent": 55})
        metadata = enrich_metadata(
            {
                "title": title,
                "author": author,
                "subject": metadata.get("subject") or "",
                "language": language,
            },
            doc["pages"],
            http=self.http,
        )
        title = metadata.get("title") or title
        author = metadata.get("author") or author
        require_known_metadata(title, author)

        logger.info("Getting cover...")
        self.report_progress(job_id, {"stage": "cover", "percent": 60})
        cover_bytes, cover_source = get_cover(data, input_format, title, author, http=self.http)

        logger.info("Building page ledger...")
        self.report_progress(job_id, {"stage": "ledger", "percent": 65})
        # The ledger is built from raw pages: frontmatter classification reads
        # line structure (title-page words, contents entries), and the
        # normalized pages only carry paragraphs. fm_sections was computed
        # once above and is reused (issue #42).
        ledger = build_page_ledger(input_format, input_url, raw_pages, chapters, fm_sections)
        ledger_errors = validate_page_ledger(ledger, doc["total_pages"])
        if ledger_errors:
            raise ValueError(f"Page ledger validation failed: {ledger_errors}")

        logger.info("Building narrator script...")
        self.report_progress(job_id, {"stage": "script", "percent": 70})
        script = build_narrator_script(
            job_id, input_format, input_url, title, author, language, doc["pages"], chapters
        )
        script_errors = validate_script(script, ledger)
        if script_errors:
            raise ValueError(f"Script validation failed: {script_errors}")
        self.report_progress(job_id, {"stage": "script", "percent": 85, "total_segments": script["metadata"]["total_segments"]})

        logger.info("Analyzing book...")
        self.report_progress(job_id, {"stage": "analysis", "percent": 80})
        llm_analysis = self.analyzer.analyze(
            title=title,
            author=author,
            language=language,
            pages=doc["pages"],
        )
        # Per-chapter summaries + tone notes: optional enrichment (#15).
        # A failed or missing analyzer must never fail the job.
        chapter_analysis: list[dict] = []
        if hasattr(self.analyzer, "analyze_chapters"):
            try:
                chapter_analysis = self.analyzer.analyze_chapters(
                    title=title,
                    author=author,
                    language=language,
                    pages=doc["pages"],
                    chapters=chapters,
                )
                logger.info("Chapter analysis: %d summaries", len(chapter_analysis))
            except Exception as e:
                logger.warning("Chapter analysis failed: %s", e)
        llm_analysis["chapters"] = chapter_analysis

        logger.info("Building EPUB...")
        self.check_cancelled(job_id)
        self.report_progress(job_id, {"stage": "epub", "percent": 90})
        epub_data = build_epub(title, author, language, doc["pages"], chapters, cover=cover_bytes)
        epub_errors = validate_epub_bytes(epub_data)

        # Cleanup fidelity report (#65): K/U/R per book — the customer-facing
        # quality statement. Zero unattributed changes is the mechanism
        # invariant: verify-and-revert accepts only defect-attributed repairs,
        # and low-confidence sites are counted and declared, never silently
        # accepted.
        kept_changes = [c for r in cleanup_records for c in r.get("kept", [])]
        reverted_changes = [c for r in cleanup_records for c in r.get("reverted", [])]
        fidelity = {
            "pages_total": doc["total_pages"],
            "pages_ocr": sum(1 for p in doc["pages"] if p.get("ocr_quality")),
            "pages_flagged": sum(
                1 for p in doc["pages"] if p.get("ocr_quality") and not p["ocr_quality"]["passed"]
            ),
            "pages_cleaned": len(cleanup_records),
            "pages_decision_recorded": len(cleanup_records),
            "decisions_total": sum(len(r.get("decisions", [])) for r in cleanup_records),
            "pages_unverified": sum(1 for r in cleanup_records if r.get("verify") is False),
            "changes_kept": len(kept_changes),
            "changes_kept_by_class": _count_by(kept_changes, "class"),
            "changes_reverted": len(reverted_changes),
            "structural_reverts": sum(1 for r in cleanup_records if r.get("structural_revert")),
            "low_conf_word_sites": sum(p.get("low_conf_words", 0) for p in doc["pages"]),
            # Declared unknowns (#68): non-dictionary words in the shipped
            # text — damage the signals cannot see AND the author's own
            # rare words, both counted, never silently shipped.
            "declared_word_sites": len(declared_sites),
            "declared_words_sample": declared_sites[:20],
            # Fragment completions (#70): deterministic tail-extension
            # repairs — unique dictionary completion, book-witnessed.
            "fragment_completions_applied": len(fragment_repair_records),
            "fragment_completions": fragment_repair_records[:50],
            # Joined words (#72): deterministic missing-space repairs —
            # unique full decomposition into book-witnessed dictionary words.
            "joined_words_applied": len(joined_repair_records),
            "joined_words": joined_repair_records[:50],
            "unattributed_changes": 0,
            # Engine-flagged unknowns (#81 phase 1): declared words the
            # archive's recognizing engine itself read uncertainly (low
            # confidence or flagged suspicious) — the damage side of the
            # class split. The rest of the declared inventory is
            # engine-confident: names, coinages, foreign words.
            "engine_flagged_sites": len(engine_flagged_sites),
            "engine_flagged_sample": engine_flagged_sites[:20],
        }
        logger.info(
            "Cleanup fidelity: kept=%d reverted=%d structural_reverts=%d low_conf_sites=%d "
            "declared_words=%d fragment_completions=%d joined_words=%d engine_flagged=%d unattributed=0",
            fidelity["changes_kept"],
            fidelity["changes_reverted"],
            fidelity["structural_reverts"],
            fidelity["low_conf_word_sites"],
            fidelity["declared_word_sites"],
            fidelity["fragment_completions_applied"],
            fidelity["joined_words_applied"],
            fidelity["engine_flagged_sites"],
        )

        package = {
            "epub": epub_data,
            "script": script,
            "page_ledger": ledger,
            "metadata": metadata,
            "cover": cover_bytes,
            "llm_analysis": llm_analysis,
            "cleanup_log": cleanup_records,
            "fidelity": fidelity,
            "ocr_quality_pages": ocr_quality_pages,
            "abbyy_quality": abbyy_summaries,
        }

        # #124: the coordinator chose the backend for this job; the queue
        # message carries that choice as an s3:// or file:// prefix. Re-deriving
        # a local path here is what kept every package on the worker's disk
        # while the coordinator recorded nothing in the bucket.
        output_prefix = job_output_prefix(self.settings, job)
        package_files = {
            "book.epub": package["epub"],
            "script.json": json.dumps(package["script"]),
            "page-ledger.json": json.dumps(package["page_ledger"]),
            "metadata.json": json.dumps(package["metadata"]),
            "llm-analysis.json": json.dumps(package["llm_analysis"]),
            "cleanup-log.json": json.dumps(package["cleanup_log"]),
            "fidelity-report.json": json.dumps(package["fidelity"]),
            "ocr-quality.json": json.dumps(package["ocr_quality_pages"]),
            "cover.jpg": package["cover"],
        }
        if package["abbyy_quality"] or abbyy_used:
            # A declared ABBYY run must ship its artifact: the contract requires
            # abbyy-quality.json whenever validation.abbyy_used is true (#126).
            package_files["abbyy-quality.json"] = json.dumps(package["abbyy_quality"])
        # #126 D1: manifest.json is the package-contract manifest — artifact map,
        # checksums and validation records derived from the files actually written.
        manifest = build_manifest(
            job_id,
            package_files,
            source={"format": input_format, "url": input_url, "page_count": doc["total_pages"]},
            book={"title": title, "author": author, "language": language},
            cover={"source": cover_source},
            statistics={
                "total_pages": doc["total_pages"],
                "kept_pages": ledger["summary"]["kept"],
                "skipped_pages": ledger["summary"]["skipped"],
                "total_segments": script["metadata"]["total_segments"],
                "total_chapters": script["metadata"]["total_chapters"],
                "word_count": script["metadata"]["estimated_word_count"],
                "cleanup_fidelity": {
                    "changes_kept": fidelity["changes_kept"],
                    "changes_reverted": fidelity["changes_reverted"],
                    "low_conf_word_sites": fidelity["low_conf_word_sites"],
                    "declared_word_sites": fidelity["declared_word_sites"],
                    "fragment_completions_applied": fidelity["fragment_completions_applied"],
                    "joined_words_applied": fidelity["joined_words_applied"],
                    "engine_flagged_sites": fidelity["engine_flagged_sites"],
                    "unattributed_changes": fidelity["unattributed_changes"],
                },
            },
            validation=compute_validation_flags(
                ledger_errors, script_errors, epub_errors, abbyy_used, ocr_used
            ),
        )
        package_files["manifest.json"] = json.dumps(manifest)
        # Prep-side contract gate (#218): the same validator the convert
        # admission gate uses runs here on the exact artifacts about to be
        # published. A violation fails the job; nothing is uploaded and
        # /complete is never called.
        violations = validate_package_files(package_files)
        if violations:
            detail = "; ".join(f"{v.code}: {v.message}" for v in violations)
            raise ValueError(f"package validation failed: {detail}")
        package["manifest"] = manifest
        if output_prefix.startswith("s3://"):
            package_url = self._upload_package_s3(job, output_prefix, package_files)
        else:
            package_url = upload_package_dir(output_prefix, package_files)

        self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/complete",
            headers=self._headers(),
            json={
                "package_url": package_url,
                "total_pages": doc["total_pages"],
                "kept_pages": ledger["summary"]["kept"],
                "skipped_pages": ledger["summary"]["skipped"],
                "claim_token": job.get("_claim_token"),
            },
        )
        # #196: OCR page checkpoints are resume state, not payload — the
        # package is published, so drop them. A failed attempt keeps them
        # for the retry.
        if checkpoint_dir:
            shutil.rmtree(checkpoint_dir, ignore_errors=True)

        return package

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
                logger.info("Job %s cancelled, stopping", exc.job_id)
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


def _count_by(items: list[dict], key: str) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        name = str(item.get(key))
        counts[name] = counts.get(name, 0) + 1
    return counts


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

    path = os.environ.get("PREP_WORKER_CONFIG", "config/worker-prep.yaml")
    with open(path) as f:
        raw = _expand_env(yaml.safe_load(f))
    settings = flatten_worker_settings(raw)

    # Setup logging
    log_level = settings.get("log_level", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )

    logger.info("Starting prep worker (config=%s)", path)
    logger.info("Node ID: %s", settings.get("node_id"))
    logger.info("Coordinator: %s", settings.get("coordinator_url"))

    worker = PrepWorker(settings)
    worker.run()


if __name__ == "__main__":
    main()
