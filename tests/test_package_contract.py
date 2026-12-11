"""Tests for the book-package contract (issue #126, deliverables 1-4 and 7).

Pure-logic tests: no database, no Redis, no network. The coordinator-side
admission-gate tests (HTTP surface, queue behaviour) live in
coordinator/tests/test_admission.py.

Contract sources:
- docs/data-models/book-package.md (manifest shape, Validation section)
- issue #126 body (deliverables 1-4, acceptance criteria)
- issue #75 (pronunciation inventory input schema v0.1: entries[].segment_ids)
"""

import hashlib
import json
from pathlib import Path

import pytest

from package_contract import (
    ARTIFACT_LOGICAL_NAMES,
    MANIFEST_VERSION,
    QUALITY_PROFILES,
    SUPPORTED_MANIFEST_VERSIONS,
    Violation,
    build_manifest,
    cross_reference_errors,
    pronunciation_errors,
    validate_package_dir,
    validate_package_files,
)


def _sha(content) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _codes(violations):
    return {v.code for v in violations}


# ---------------------------------------------------------------------------
# Fixtures: minimal valid artifacts
# ---------------------------------------------------------------------------

def make_script(page_ref="page 1", chapter_ref="pages 1-1"):
    return {
        "book_id": "job-1",
        "job_id": "job-1",
        "title": "Test Book",
        "author": "Test Author",
        "source_format": "pdf",
        "source_file": "test.pdf",
        "language": "en",
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter One",
                "section": "ch1",
                "source_ref": chapter_ref,
                "segments": [
                    {
                        "id": "seg-001",
                        "text": "This is the chapter header.",
                        "source_ref": page_ref,
                        "section": "ch1",
                        "content_type": "header",
                    },
                    {
                        "id": "seg-002",
                        "text": "This is body text from page one.",
                        "source_ref": page_ref,
                        "section": "ch1",
                        "content_type": "author",
                    },
                ],
            }
        ],
        "frontmatter": {},
        "opening_credits": [
            {
                "id": "seg-000",
                "text": "This is Test Book, written by Test Author.",
                "source_ref": "credits",
                "section": "opening-credits",
                "content_type": "credits",
            }
        ],
        "closing_credits": [
            {
                "id": "seg-999",
                "text": "This is the end of Test Book, written by Test Author.",
                "source_ref": "credits",
                "section": "closing-credits",
                "content_type": "credits",
            }
        ],
        "metadata": {
            "total_segments": 4,
            "total_chapters": 1,
            "total_pages": 1,
            "narrated_pages": 1,
            "estimated_word_count": 20,
            "estimated_duration_minutes": 1,
            "created_at": "2026-12-06T00:00:00Z",
        },
    }


def make_ledger(fmt="pdf", total_pages=1, kept_actions=None):
    """A ledger whose every page/item is kept by default."""
    if kept_actions is None:
        kept_actions = ["kept"] * total_pages
    if fmt == "pdf":
        entries = [
            {"page": i + 1, "action": act, "reason": "body text", "section": "ch1"}
            for i, act in enumerate(kept_actions)
        ]
        return {
            "source_format": "pdf",
            "source_file": "test.pdf",
            "total_pages": total_pages,
            "pages": entries,
            "structure": [{"section": "ch1", "pages": list(range(1, total_pages + 1))}],
            "created_at": "2026-12-06T00:00:00Z",
            "summary": {
                "total": total_pages,
                "kept": kept_actions.count("kept"),
                "skipped": kept_actions.count("skipped"),
                "skipped_breakdown": {},
            },
        }
    entries = [
        {
            "item": f"OEBPS/ch{i + 1:03d}.xhtml",
            "action": act,
            "reason": "body text",
            "section": "ch1",
        }
        for i, act in enumerate(kept_actions)
    ]
    return {
        "source_format": "epub",
        "source_file": "test.epub",
        "total_items": total_pages,
        "items": entries,
        "structure": [{"section": "ch1", "items": [e["item"] for e in entries]}],
        "created_at": "2026-12-06T00:00:00Z",
        "summary": {
            "total": total_pages,
            "kept": kept_actions.count("kept"),
            "skipped": kept_actions.count("skipped"),
            "skipped_breakdown": {},
        },
    }


def make_pronunciations(segment_ids=("seg-002",)):
    return {
        "version": "0.1",
        "narrator_primary_language": "eng",
        "entries": [
            {
                "class": "proper_noun",
                "string": "Wolfsbane",
                "language_guess": "eng",
                "occurrences": len(segment_ids),
                "segment_ids": list(segment_ids),
                "pages": [1],
                "excerpt": "...wolfsbane...",
            }
        ],
    }


def make_package_files(fmt="pdf", script=None, ledger=None, pronunciations=None):
    """In-memory package files (as prep assembles them), minus manifest.json."""
    script = script if script is not None else make_script()
    ledger = ledger if ledger is not None else make_ledger(fmt=fmt)
    files = {
        "book.epub": b"PK\x03\x04fake-epub-bytes",
        "script.json": json.dumps(script),
        "page-ledger.json": json.dumps(ledger),
        "metadata.json": json.dumps({"title": "Test Book", "author": "Test Author"}),
        "llm-analysis.json": json.dumps({}),
        "cover.jpg": b"\xff\xd8\xff\xe0fake-jpeg",
    }
    if pronunciations is not None:
        files["pronunciations.json"] = json.dumps(pronunciations)
    return files


def make_manifest(files, **overrides):
    """A manifest matching docs/data-models/book-package.md + issue #126 D1."""
    manifest = {
        "package_id": "pkg-1",
        "job_id": "job-1",
        "version": MANIFEST_VERSION,
        "created_at": "2026-12-06T00:00:00Z",
        "quality_profile": "high",
        "source": {"format": "pdf", "url": "file:///src/test.pdf", "page_count": 1},
        "book": {"title": "Test Book", "author": "Test Author", "language": "en"},
        "cover": {"source": "extracted"},
        "artifacts": {
            ARTIFACT_LOGICAL_NAMES[fn]: fn
            for fn in files
            if fn in ARTIFACT_LOGICAL_NAMES
        },
        "checksums": {fn: _sha(content) for fn, content in files.items()},
        "statistics": {
            "total_pages": 1,
            "kept_pages": 1,
            "skipped_pages": 0,
            "total_segments": 4,
            "total_chapters": 1,
            "word_count": 20,
            "estimated_duration_minutes": 1,
        },
        "validation": {
            "page_parity": True,
            "epub_valid": True,
            "script_valid": True,
            "cross_references": True,
            "validated_at": "2026-12-06T00:00:00Z",
        },
    }
    manifest.update(overrides)
    return manifest


def write_package(tmp_path, files, manifest, name="package"):
    d = tmp_path / name
    d.mkdir()
    for fn, content in files.items():
        mode = "w" if isinstance(content, str) else "wb"
        (d / fn).write_text(content) if mode == "w" else (d / fn).write_bytes(content)
    (d / "manifest.json").write_text(json.dumps(manifest))
    return d


# ---------------------------------------------------------------------------
# validate_package_files / validate_package_dir — the admission gate core
# ---------------------------------------------------------------------------

class TestValidatePackageValid:
    def test_valid_pdf_package_has_no_violations(self):
        files = make_package_files()
        assert validate_package_files({**files, "manifest.json": json.dumps(make_manifest(files))}) == []

    def test_valid_package_dir_has_no_violations(self, tmp_path):
        files = make_package_files()
        d = write_package(tmp_path, files, make_manifest(files))
        assert validate_package_dir(d) == []

    def test_valid_epub_package_has_no_violations(self):
        # EPUB ledger (items/href) with page-numbered script refs resolves
        # positionally: the EPUB parser numbers spine items 1..N in order and
        # the ledger preserves that order (page-ledger.md: "no gaps or duplicates").
        files = make_package_files(fmt="epub", ledger=make_ledger("epub", 1))
        manifest = make_manifest(files)
        manifest["source"]["format"] = "epub"
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_epub_package_with_href_refs_has_no_violations(self):
        ledger = make_ledger("epub", 1)
        script = make_script(page_ref="OEBPS/ch001.xhtml", chapter_ref="pages 1-1")
        files = make_package_files(fmt="epub", script=script, ledger=ledger)
        manifest = make_manifest(files)
        manifest["source"]["format"] = "epub"
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []


class TestValidatePackageNotFound:
    def test_missing_directory_is_package_not_found(self, tmp_path):
        violations = validate_package_dir(tmp_path / "nope")
        assert _codes(violations) == {"package_not_found"}

    def test_path_is_a_file_is_package_not_found(self, tmp_path):
        f = tmp_path / "plain.epub"
        f.write_bytes(b"PK\x03\x04")
        assert _codes(validate_package_dir(f)) == {"package_not_found"}


class TestValidatePackageIncomplete:
    def test_missing_manifest_is_package_incomplete(self, tmp_path):
        files = make_package_files()
        d = tmp_path / "package"
        d.mkdir()
        for fn, content in files.items():
            (d / fn).write_text(content) if isinstance(content, str) else (d / fn).write_bytes(content)
        assert _codes(validate_package_dir(d)) == {"package_incomplete"}

    @pytest.mark.parametrize(
        "logical,fn",
        [
            ("epub", "book.epub"),
            ("script", "script.json"),
            ("page_ledger", "page-ledger.json"),
            ("cover", "cover.jpg"),
            ("metadata", "metadata.json"),
            ("llm_analysis", "llm-analysis.json"),
        ],
    )
    def test_missing_required_artifact_file_is_package_incomplete(self, tmp_path, logical, fn):
        files = make_package_files()
        if fn not in files:
            pytest.skip(f"{fn} not in base fixture")
        manifest = make_manifest(files)
        del files[fn]
        # manifest still lists the artifact and its checksum: the FILE is gone
        assert "package_incomplete" in _codes(validate_package_files({**files, "manifest.json": json.dumps(manifest)}))

    def test_required_artifact_absent_from_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["artifacts"]["script"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_checksums_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["checksums"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_artifacts_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["artifacts"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


class TestValidatePackageCorrupt:
    def test_broken_manifest_json_is_package_corrupt(self, tmp_path):
        files = make_package_files()
        d = write_package(tmp_path, files, make_manifest(files), name="pkg-broken")
        (d / "manifest.json").write_text("{not json")
        assert _codes(validate_package_dir(d)) == {"package_corrupt"}

    def test_checksum_mismatch_is_package_corrupt(self):
        files = make_package_files()
        manifest = make_manifest(files)
        manifest["checksums"]["script.json"] = "0" * 64
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_unchecksummed_artifact_is_package_corrupt(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["checksums"]["book.epub"]
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_script_json_is_package_corrupt(self):
        files = make_package_files()
        files["script.json"] = "{not json"
        manifest = make_manifest(files)
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_optional_json_artifact_is_package_corrupt(self):
        files = make_package_files()
        files["cleanup-log.json"] = json.dumps([{"page": 1}])
        manifest = make_manifest(files)
        files["cleanup-log.json"] = "[broken"
        manifest = make_manifest(files)  # checksum recomputed over the broken content
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


class TestValidatePackageVersion:
    @pytest.mark.parametrize("version", ["0.9", "2.0", "1", "v1.0"])
    def test_unsupported_version_is_package_version_unsupported(self, version):
        files = make_package_files()
        manifest = make_manifest(files, version=version)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert _codes(violations) == {"package_version_unsupported"}

    def test_missing_version_is_package_version_unsupported(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["version"]
        assert "package_version_unsupported" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_supported_versions_constant_matches_manifest_version(self):
        assert MANIFEST_VERSION in SUPPORTED_MANIFEST_VERSIONS


class TestValidatePackageProfile:
    def test_unknown_quality_profile_is_package_invalid(self):
        files = make_package_files()
        manifest = make_manifest(files, quality_profile="turbo")
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_quality_profile_is_package_invalid(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["quality_profile"]
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_high_profile_requires_the_six_core_artifacts(self):
        assert set(QUALITY_PROFILES["high"]["required"]) == {
            "epub",
            "script",
            "page_ledger",
            "cover",
            "metadata",
            "llm_analysis",
        }


class TestValidatePackageCrossReferences:
    def test_unresolvable_page_ref_is_package_invalid(self):
        script = make_script(page_ref="page 99")
        files = make_package_files(script=script)
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_kept_page_not_referenced_is_package_invalid(self):
        # ledger keeps 2 pages, script only references page 1
        ledger = make_ledger("pdf", 2)
        files = make_package_files(ledger=ledger)
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_skipped_page_need_not_be_referenced(self):
        ledger = make_ledger("pdf", 2, kept_actions=["kept", "skipped"])
        files = make_package_files(ledger=ledger)
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_chapter_range_covers_kept_pages(self):
        ledger = make_ledger("pdf", 3)
        script = make_script(page_ref="page 1", chapter_ref="pages 1-3")
        files = make_package_files(script=script, ledger=ledger)
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_epub_out_of_range_page_ref_is_package_invalid(self):
        ledger = make_ledger("epub", 2)
        script = make_script(page_ref="page 5")
        files = make_package_files(fmt="epub", script=script, ledger=ledger)
        manifest = make_manifest(files)
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


class TestValidatePackagePronunciations:
    def test_package_with_resolved_pronunciations_has_no_violations(self):
        files = make_package_files(pronunciations=make_pronunciations(("seg-002",)))
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_unresolved_pronunciation_segment_is_package_invalid(self):
        files = make_package_files(pronunciations=make_pronunciations(("seg-404",)))
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_pronunciations_missing_entries_is_package_invalid(self):
        files = make_package_files(pronunciations={"version": "0.1"})
        manifest = make_manifest(files)
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_pronunciations_json_is_package_corrupt(self):
        files = make_package_files()
        files["pronunciations.json"] = "{not json"
        manifest = make_manifest(files)
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


# ---------------------------------------------------------------------------
# cross_reference_errors — unit level (deliverable 3, AC5)
# ---------------------------------------------------------------------------

class TestCrossReferenceErrors:
    def test_pdf_refs_resolve(self):
        assert cross_reference_errors(make_script(), make_ledger("pdf", 1)) == []

    def test_credits_refs_always_resolve(self):
        script = make_script()
        script["opening_credits"][0]["source_ref"] = "credits"
        assert cross_reference_errors(script, make_ledger("pdf", 1)) == []

    def test_unresolved_pdf_page_ref(self):
        errors = cross_reference_errors(make_script(page_ref="page 42"), make_ledger("pdf", 1))
        assert errors and "page 42" in errors[0]

    def test_malformed_ref_is_an_error(self):
        errors = cross_reference_errors(make_script(page_ref="page abc"), make_ledger("pdf", 1))
        assert errors

    def test_reversed_chapter_range_is_an_error(self):
        errors = cross_reference_errors(make_script(chapter_ref="pages 9-2"), make_ledger("pdf", 9))
        assert errors

    def test_epub_positional_resolution(self):
        # "page N" refs against an epub ledger resolve to spine item N.
        # (1-item ledger: coverage of items 2..3 is a separate rule, tested below.)
        assert cross_reference_errors(make_script(), make_ledger("epub", 1)) == []

    def test_epub_href_resolution(self):
        ledger = make_ledger("epub", 1)
        script = make_script(page_ref="OEBPS/ch001.xhtml")
        assert cross_reference_errors(script, ledger) == []

    def test_ledger_without_source_format_is_an_error(self):
        ledger = make_ledger("pdf", 1)
        del ledger["source_format"]
        assert cross_reference_errors(make_script(), ledger)

    def test_kept_page_uncovered_is_an_error(self):
        errors = cross_reference_errors(make_script(), make_ledger("pdf", 2))
        assert any("2" in e for e in errors)

    def test_epub_kept_item_uncovered_is_an_error(self):
        ledger = make_ledger("epub", 2)
        errors = cross_reference_errors(make_script(), ledger)
        assert errors


# ---------------------------------------------------------------------------
# pronunciation_errors — unit level (deliverable 4, AC6; producer stays #75)
# ---------------------------------------------------------------------------

class TestPronunciationErrors:
    def test_resolved_segment_ids(self):
        assert pronunciation_errors(make_script(), make_pronunciations(("seg-002",))) == []

    def test_unknown_segment_id(self):
        errors = pronunciation_errors(make_script(), make_pronunciations(("seg-404",)))
        assert errors and "seg-404" in errors[0]

    def test_credits_segments_resolve(self):
        assert pronunciation_errors(make_script(), make_pronunciations(("seg-000",))) == []

    def test_missing_entries_key(self):
        errors = pronunciation_errors(make_script(), {"version": "0.1"})
        assert errors

    def test_not_a_dict(self):
        assert pronunciation_errors(make_script(), ["nope"])

    def test_empty_entries_is_fine(self):
        assert pronunciation_errors(make_script(), {"version": "0.1", "entries": []}) == []


# ---------------------------------------------------------------------------
# build_manifest — the single source for the manifest shape (deliverable 1)
# ---------------------------------------------------------------------------

class TestBuildManifest:
    def test_manifest_shape_and_version(self):
        files = make_package_files()
        manifest = build_manifest(
            "job-1",
            files,
            source={"format": "pdf", "url": "file:///src/test.pdf", "page_count": 1},
            book={"title": "Test Book", "author": "Test Author", "language": "en"},
            statistics={"total_pages": 1},
            validation={"page_parity": True, "epub_valid": True, "script_valid": True, "cross_references": True},
            created_at="2026-12-06T00:00:00Z",
            package_id="pkg-1",
        )
        assert manifest["version"] == MANIFEST_VERSION
        assert manifest["job_id"] == "job-1"
        assert manifest["package_id"] == "pkg-1"
        assert manifest["created_at"] == "2026-12-06T00:00:00Z"
        assert manifest["quality_profile"] == "high"
        assert manifest["validation"]["validated_at"]

    def test_artifacts_map_uses_logical_names(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        assert manifest["artifacts"]["script"] == "script.json"
        assert manifest["artifacts"]["page_ledger"] == "page-ledger.json"
        assert manifest["artifacts"]["epub"] == "book.epub"

    def test_checksums_cover_str_and_bytes_files(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        assert manifest["checksums"]["script.json"] == _sha(files["script.json"])
        assert manifest["checksums"]["cover.jpg"] == _sha(files["cover.jpg"])

    def test_manifest_json_itself_is_excluded(self):
        files = {**make_package_files(), "manifest.json": "{}"}
        manifest = build_manifest("job-1", files)
        assert "manifest.json" not in manifest["checksums"]
        assert "manifest.json" not in manifest["artifacts"].values()

    def test_high_profile_required_artifacts_present_when_all_files_exist(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        required = set(QUALITY_PROFILES["high"]["required"])
        assert required <= set(manifest["artifacts"])

    def test_built_manifest_passes_validation(self):
        files = make_package_files()
        manifest = build_manifest(
            "job-1",
            files,
            validation={"page_parity": True, "epub_valid": True, "script_valid": True, "cross_references": True},
        )
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_unknown_files_get_no_artifact_entry_but_are_checksummed(self):
        files = {**make_package_files(), "images/cover-small.jpg": b"\xff\xd8x"}
        manifest = build_manifest("job-1", files)
        assert "images/cover-small.jpg" not in manifest["artifacts"].values()
        # nested paths are not top-level package files; checksums stay flat over given keys
        assert manifest["checksums"]["images/cover-small.jpg"] == _sha(b"\xff\xd8x")


def _add_artifact(files, manifest, logical, filename, content):
    files = {**files, filename: content}
    manifest = json.loads(json.dumps(manifest))
    manifest["artifacts"][logical] = filename
    manifest["checksums"][filename] = _sha(content)
    return files, manifest


def _check(files, manifest):
    return validate_package_files({**files, "manifest.json": json.dumps(manifest)})


class TestQualityProfileArtifactClasses:
    def test_high_profile_defines_all_three_classes(self):
        profile = QUALITY_PROFILES["high"]
        assert set(profile["required"]) == {
            "epub", "script", "page_ledger", "cover", "metadata", "llm_analysis",
        }
        assert set(profile["conditional"]) == {"abbyy_quality", "ocr_quality"}
        assert set(profile["optional"]) == {"fidelity_report", "pronunciations"}

    def test_undeclared_conditions_do_not_require_conditional_artifacts(self):
        files = make_package_files()
        manifest = make_manifest(files, validation={"validated_at": "2026-12-06T00:00:00Z"})
        assert _check(files, manifest) == []
        # An explicit False is also not a trigger (backward compatibility).
        manifest = make_manifest(files, validation={"abbyy_used": False, "ocr_used": False})
        assert _check(files, manifest) == []

    @pytest.mark.parametrize(
        ("flag", "logical", "filename"),
        [
            ("abbyy_used", "abbyy_quality", "abbyy-quality.json"),
            ("ocr_used", "ocr_quality", "ocr-quality.json"),
        ],
    )
    def test_declared_condition_requires_its_artifact(self, flag, logical, filename):
        files = make_package_files()
        manifest = make_manifest(files, validation={flag: True})
        violations = _check(files, manifest)
        assert "package_incomplete" in _codes(violations)
        assert any(logical in v.message for v in violations)

        files, manifest = _add_artifact(files, manifest, logical, filename, "{}")
        assert _check(files, manifest) == []

    def test_cleanup_log_is_never_conditionally_required(self):
        # cleanup_performed was dropped from the conditional class (#126):
        # normalize_pages runs on every PDF, so the flag carried no information.
        # A package that never declares it, and an old package that still does,
        # both stay admissible without cleanup-log.json.
        files = make_package_files()
        assert _check(files, make_manifest(files)) == []
        stale = make_manifest(files, validation={"cleanup_performed": True})
        violations = _check(files, stale)
        assert "package_incomplete" not in _codes(violations)
        assert not any("cleanup_log" in v.message for v in violations)

    def test_optional_artifacts_are_never_required(self):
        files = make_package_files()
        manifest = make_manifest(files)
        assert _check(files, manifest) == []

    def test_optional_artifact_is_integrity_checked_when_present(self):
        files = make_package_files()
        manifest = make_manifest(files)
        files, manifest = _add_artifact(
            files, manifest, "fidelity_report", "fidelity-report.json", "{}"
        )
        assert _check(files, manifest) == []
        manifest["checksums"]["fidelity-report.json"] = "bad-checksum"
        assert "package_corrupt" in _codes(_check(files, manifest))

    def test_optional_pronunciations_are_semantically_checked_when_present(self):
        files = make_package_files()
        manifest = make_manifest(files)
        files, manifest = _add_artifact(
            files, manifest, "pronunciations", "pronunciations.json",
            json.dumps(make_pronunciations(("no-such-segment",))),
        )
        assert "package_invalid" in _codes(_check(files, manifest))