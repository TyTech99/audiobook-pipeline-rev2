"""Book-package contract — the single source of truth for issue #126 (POR hc-0/hc-1).

Spec: docs/data-models/book-package.md and the issue #126 body. Pure stdlib so
the coordinator image (copies only coordinator/), the worker images (copy only
worker/), and the CLI can all import the same validation logic — one behavior,
one place.

Public API (re-exported from package_contract/__init__.py):

- ``build_manifest(job_id, files, ...)`` — assemble the manifest.json shape
  (version, quality profile, artifact map, checksums, validation records).
- ``validate_package_files(files)`` / ``validate_package_dir(dir)`` — the
  admission gate: structural, integrity, version, profile, and semantic checks.
- ``cross_reference_errors(script, ledger)`` — narrator-script segment and
  chapter references must resolve to the page ledger, and every kept page/item
  must be referenced (docs/data-models/book-package.md, Validation).
- ``pronunciation_errors(script, pronunciations)`` — pronunciation-inventory
  occurrences (issue #75 schema v0.1, ``entries[].segment_ids``) must resolve
  to narrator-script segment ids. The inventory producer stays with #75; this
  validates resolution when the artifact is present (COS scope call).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

# --------------------------------------------------------------------------
# Contract constants
# --------------------------------------------------------------------------

MANIFEST_VERSION = "1.0"
SUPPORTED_MANIFEST_VERSIONS = frozenset({MANIFEST_VERSION})

DEFAULT_QUALITY_PROFILE = "high"

# Quality profiles: which logical artifacts a package must carry (issue #126
# deliverable 2 — required/conditional/optional definitions).
#
# "required" is unconditional. "conditional" maps a logical artifact to a
# manifest field and the value that triggers the requirement: an artifact is
# required only when the prep worker declares that source/step was used.
# Packages that do not declare the flag keep the old (backward-compatible)
# behavior: the artifact is not demanded. "optional" artifacts are never
# required, but are integrity-checked (and semantically checked where the
# contract defines such a check) whenever present.
QUALITY_PROFILES: dict[str, dict] = {
    "high": {
        "required": ("epub", "script", "page_ledger", "cover", "metadata", "llm_analysis"),
        "conditional": {
            "abbyy_quality": ("validation.abbyy_used", True),
            "ocr_quality": ("validation.ocr_used", True),
            "cleanup_log": ("validation.cleanup_performed", True),
        },
        "optional": ("fidelity_report", "pronunciations"),
    },
}

# Filename -> logical artifact name (docs/data-models/book-package.md).
# Conditional/optional artifacts are listed here too; only the profile's
# "required" tuple decides what admission enforces. An images/ directory
# artifact is out of scope for this module (top-level files only).
ARTIFACT_LOGICAL_NAMES: dict[str, str] = {
    "book.epub": "epub",
    "script.json": "script",
    "page-ledger.json": "page_ledger",
    "cover.jpg": "cover",
    "metadata.json": "metadata",
    "llm-analysis.json": "llm_analysis",
    "abbyy-quality.json": "abbyy_quality",
    "cleanup-log.json": "cleanup_log",
    "fidelity-report.json": "fidelity_report",
    "ocr-quality.json": "ocr_quality",
    "pronunciations.json": "pronunciations",
}

# Violation codes (issue #126 deliverable 7 categories + acceptance).
PACKAGE_NOT_FOUND = "package_not_found"
PACKAGE_INCOMPLETE = "package_incomplete"
PACKAGE_CORRUPT = "package_corrupt"
PACKAGE_VERSION_UNSUPPORTED = "package_version_unsupported"
PACKAGE_INVALID = "package_invalid"


@dataclass(frozen=True)
class Violation:
    """One admission-gate failure: a machine code plus a human message."""

    code: str
    message: str


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(content: str | bytes) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


# --------------------------------------------------------------------------
# Manifest assembly (deliverable 1)
# --------------------------------------------------------------------------

def build_manifest(
    job_id: str,
    files: Mapping[str, str | bytes],
    *,
    source: dict | None = None,
    book: dict | None = None,
    cover: dict | None = None,
    quality_profile: str = DEFAULT_QUALITY_PROFILE,
    statistics: dict | None = None,
    validation: dict | None = None,
    package_id: str | None = None,
    created_at: str | None = None,
) -> dict:
    """Build the manifest.json dict for a package.

    ``files`` maps package filename -> content (str or bytes). The manifest
    derives the artifact map (logical name -> filename) and sha256 checksums
    from it, so the map can never drift from what is actually in the package.
    ``manifest.json`` itself is excluded from both.
    """
    files = {fn: content for fn, content in files.items() if fn != "manifest.json"}
    artifacts = {
        ARTIFACT_LOGICAL_NAMES[fn]: fn
        for fn in sorted(files)
        if fn in ARTIFACT_LOGICAL_NAMES
    }
    checksums = {fn: _sha256(content) for fn, content in sorted(files.items())}
    validation = dict(validation or {})
    validation.setdefault("validated_at", _now_iso())
    return {
        "package_id": package_id or uuid4().hex,
        "job_id": job_id,
        "version": MANIFEST_VERSION,
        "created_at": created_at or _now_iso(),
        "quality_profile": quality_profile,
        "source": dict(source or {}),
        "book": dict(book or {}),
        "cover": dict(cover or {}),
        "artifacts": artifacts,
        "checksums": checksums,
        "statistics": dict(statistics or {}),
        "validation": validation,
    }


# --------------------------------------------------------------------------
# Semantic cross-references: narrator script <-> page ledger (deliverable 3)
# --------------------------------------------------------------------------

_PAGE_REF = re.compile(r"page (\d+)")
_PAGES_REF = re.compile(r"pages (\d+)-(\d+)")


def _script_refs(script: dict) -> list[tuple[str, str]]:
    """All (source_ref, kind) pairs the narrator script carries.

    kind is "segment" or "chapter" (chapter-level refs use "pages A-B").
    """
    refs: list[tuple[str, str]] = []
    for chapter in script.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        chapter_ref = chapter.get("source_ref")
        if chapter_ref:
            refs.append((str(chapter_ref), "chapter"))
        for segment in chapter.get("segments") or []:
            if isinstance(segment, dict) and segment.get("source_ref"):
                refs.append((str(segment["source_ref"]), "segment"))
    for key in ("opening_credits", "closing_credits"):
        for segment in script.get(key) or []:
            if isinstance(segment, dict) and segment.get("source_ref"):
                refs.append((str(segment["source_ref"]), "segment"))
    return refs


def _script_segment_ids(script: dict) -> set[str]:
    ids: set[str] = set()
    for chapter in script.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        for segment in chapter.get("segments") or []:
            if isinstance(segment, dict) and segment.get("id"):
                ids.add(str(segment["id"]))
    for key in ("opening_credits", "closing_credits"):
        for segment in script.get(key) or []:
            if isinstance(segment, dict) and segment.get("id"):
                ids.add(str(segment["id"]))
    return ids


def _resolve_ref(
    ref: str,
    fmt: str,
    page_set: set[int],
    item_count: int,
    item_set: set[str],
) -> tuple[bool, set[int]]:
    """Resolve one source_ref. Returns (ok, covered_positions).

    For pdf, positions are page numbers; for epub they are 1-based spine
    item positions (the ledger preserves parser order — page-ledger.md:
    "no gaps or duplicates"). Raw hrefs resolve against the epub item set
    but contribute no positional coverage.
    """
    if ref == "credits":
        return True, set()
    match = _PAGE_REF.fullmatch(ref)
    if match:
        number = int(match.group(1))
        if fmt == "pdf":
            ok = number in page_set
            return ok, {number} if ok else set()
        ok = 1 <= number <= item_count
        return ok, {number} if ok else set()
    match = _PAGES_REF.fullmatch(ref)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        if start < 1 or start > end:
            return False, set()
        if fmt == "pdf":
            covered = set(range(start, end + 1))
            ok = covered <= page_set
            return ok, covered if ok else set()
        ok = end <= item_count
        return ok, set(range(start, end + 1)) if ok else set()
    if fmt == "epub" and ref in item_set:
        return True, set()
    return False, set()


def cross_reference_errors(script: dict, ledger: dict) -> list[str]:
    """Script segment/chapter refs must resolve to the ledger, and every kept
    page/item must be referenced by the script (book-package.md Validation)."""
    fmt = ledger.get("source_format")
    if fmt not in ("pdf", "epub"):
        return ["page ledger has no recognized source_format ('pdf' or 'epub'); cannot cross-reference the narrator script"]

    if fmt == "pdf":
        entries = ledger.get("pages") or []
        page_set = {e["page"] for e in entries if isinstance(e, dict) and "page" in e}
        kept = [e["page"] for e in entries if isinstance(e, dict) and e.get("action") == "kept"]
        item_count, item_set = 0, set()
    else:
        entries = ledger.get("items") or []
        item_set = {e["item"] for e in entries if isinstance(e, dict) and "item" in e}
        item_count = len(entries)
        kept = [
            position
            for position, e in enumerate(entries, start=1)
            if isinstance(e, dict) and e.get("action") == "kept"
        ]
        page_set = set()

    errors: list[str] = []
    referenced: set[int] = set()
    for ref, kind in _script_refs(script):
        ok, covered = _resolve_ref(ref, fmt, page_set, item_count, item_set)
        if not ok:
            if _PAGE_REF.fullmatch(ref) or _PAGES_REF.fullmatch(ref):
                errors.append(
                    f"narrator-script {kind} source_ref {ref!r} does not resolve to the page ledger"
                )
            else:
                errors.append(
                    f"narrator-script {kind} source_ref {ref!r} is not a recognized reference form"
                )
            continue
        referenced |= covered

    if fmt == "pdf":
        for page in kept:
            if page not in referenced:
                errors.append(
                    f"kept page {page} is not referenced by any narrator-script segment or chapter range"
                )
    else:
        for position in kept:
            if position not in referenced:
                item_name = entries[position - 1].get("item", "?") if position <= len(entries) else "?"
                errors.append(
                    f"kept item at position {position} ({item_name!r}) is not referenced by any narrator-script segment or chapter range"
                )
    return errors


# --------------------------------------------------------------------------
# Pronunciation resolution (deliverable 4; producer stays with issue #75)
# --------------------------------------------------------------------------

def pronunciation_errors(script: dict, pronunciations: object) -> list[str]:
    """Every pronunciation occurrence's segment_ids must resolve to a
    narrator-script segment id (issue #75 input schema v0.1)."""
    if not isinstance(pronunciations, dict):
        return ["pronunciation inventory is not a JSON object"]
    entries = pronunciations.get("entries")
    if entries is None:
        return ["pronunciation inventory has no 'entries' (expected pronunciation-input schema v0.1)"]
    if not isinstance(entries, list):
        return ["pronunciation inventory 'entries' is not a list"]

    segment_ids = _script_segment_ids(script)
    errors: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"pronunciation entries[{index}] is not an object")
            continue
        label = entry.get("string", "?")
        segment_ids_entry = entry.get("segment_ids")
        if segment_ids_entry is None:
            errors.append(f"pronunciation entry {index} ({label!r}) has no segment_ids")
            continue
        if not isinstance(segment_ids_entry, list):
            errors.append(f"pronunciation entry {index} ({label!r}) has a non-list segment_ids")
            continue
        for segment_id in segment_ids_entry:
            if segment_id not in segment_ids:
                errors.append(
                    f"pronunciation entry {index} ({label!r}) references unknown segment id {segment_id!r}"
                )
    return errors


# --------------------------------------------------------------------------
# Admission gate (deliverables 5 and 7)
# --------------------------------------------------------------------------

def _condition_holds(manifest: dict, rule: tuple[str, object]) -> bool:
    """True when a conditional artifact's declaring field equals its trigger.

    Missing or malformed declarations never trigger a requirement, which
    keeps pre-D2 packages admissible without changing their manifest.
    """
    field, expected = rule
    value: object = manifest
    for part in field.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return False
        value = value[part]
    return value == expected


def validate_package_files(files: Mapping[str, str | bytes]) -> list[Violation]:
    """Validate an in-memory package (filename -> content). Empty list = admitted."""
    violations: list[Violation] = []

    if "manifest.json" not in files:
        return [Violation(PACKAGE_INCOMPLETE, "package has no manifest.json")]
    try:
        manifest = json.loads(files["manifest.json"])
    except (ValueError, UnicodeDecodeError, TypeError) as exc:
        return [Violation(PACKAGE_CORRUPT, f"manifest.json is not valid JSON: {exc}")]
    if not isinstance(manifest, dict):
        return [Violation(PACKAGE_CORRUPT, "manifest.json is not a JSON object")]

    version = manifest.get("version")
    if version not in SUPPORTED_MANIFEST_VERSIONS:
        return [
            Violation(
                PACKAGE_VERSION_UNSUPPORTED,
                f"package manifest version {version!r} is not supported "
                f"(supported: {sorted(SUPPORTED_MANIFEST_VERSIONS)})",
            )
        ]

    profile = manifest.get("quality_profile")
    if profile not in QUALITY_PROFILES:
        violations.append(
            Violation(PACKAGE_INVALID, f"package quality_profile {profile!r} is not a known profile")
        )

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        violations.append(Violation(PACKAGE_INCOMPLETE, "manifest has no artifacts map"))
        artifacts = {}
    else:
        if profile in QUALITY_PROFILES:
            definition = QUALITY_PROFILES[profile]
            required = list(definition["required"])
            for logical, rule in definition.get("conditional", {}).items():
                if _condition_holds(manifest, rule):
                    required.append(logical)
            # "optional" artifacts are intentionally not added: they are
            # integrity-checked by the loops below only when present.
            for logical in required:
                filename = artifacts.get(logical)
                if filename is None:
                    violations.append(
                        Violation(
                            PACKAGE_INCOMPLETE,
                            f"quality profile {profile!r} requires artifact {logical!r}, which the package does not list",
                        )
                    )
                elif filename not in files:
                    violations.append(
                        Violation(
                            PACKAGE_INCOMPLETE,
                            f"required artifact {logical!r} ({filename}) is not present in the package",
                        )
                    )
        for logical, filename in artifacts.items():
            if not isinstance(filename, str):
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"artifact {logical!r} has a non-string filename")
                )
            elif filename not in files:
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"artifact {logical!r} ({filename}) is not present in the package")
                )

    checksums = manifest.get("checksums")
    if not isinstance(checksums, dict):
        violations.append(Violation(PACKAGE_INCOMPLETE, "manifest has no checksums map"))
        checksums = {}
    else:
        for filename, expected in checksums.items():
            if filename not in files:
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"checksum recorded for missing file {filename!r}")
                )
            elif _sha256(files[filename]) != expected:
                violations.append(
                    Violation(PACKAGE_CORRUPT, f"checksum mismatch for {filename!r}: content does not match the manifest")
                )
        for logical, filename in artifacts.items():
            if isinstance(filename, str) and filename in files and filename not in checksums:
                violations.append(
                    Violation(PACKAGE_CORRUPT, f"artifact {filename!r} has no recorded checksum")
                )

    parsed: dict[str, object] = {}
    for filename, content in files.items():
        if filename.endswith(".json"):
            try:
                parsed[filename] = json.loads(content)
            except (ValueError, UnicodeDecodeError, TypeError) as exc:
                violations.append(Violation(PACKAGE_CORRUPT, f"{filename} is not valid JSON: {exc}"))

    script = parsed.get("script.json")
    ledger = parsed.get("page-ledger.json")
    if isinstance(script, dict) and isinstance(ledger, dict):
        for message in cross_reference_errors(script, ledger):
            violations.append(Violation(PACKAGE_INVALID, message))

    pronunciations = parsed.get("pronunciations.json")
    if pronunciations is not None and isinstance(script, dict):
        for message in pronunciation_errors(script, pronunciations):
            violations.append(Violation(PACKAGE_INVALID, message))

    return violations


def validate_package_dir(package_dir) -> list[Violation]:
    """Validate an on-disk package directory (transport-agnostic: the caller
    resolves accessibility; this module only reads what is there)."""
    path = Path(package_dir)
    if not path.is_dir():
        return [Violation(PACKAGE_NOT_FOUND, f"package directory not found: {path}")]
    files: dict[str, bytes] = {}
    for entry in sorted(path.iterdir()):
        if entry.is_file():
            files[entry.name] = entry.read_bytes()
    return validate_package_files(files)