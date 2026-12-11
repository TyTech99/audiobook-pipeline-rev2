# TTS Path Requirements Trace (the pre-delivery mechanism)

Rule (operator, 2026-11-22, after two partial-implementation rounds): no
sample ships without this trace completed against the docs — every
documented requirement for the TTS/render path mapped to its implementing
line, gaps named, unruled divergences flagged for decision. Verify gaps in
the OUTPUT (atoms, audio, reports), not in code greps: ffmpeg satisfies
some requirements natively and a code search reports absence falsely.

Docs source: `docs/data-models/voice-recipe.md` (field tables),
`docs/tasks/recipe-schema.md`, `docs/data-models/narrator-script.md`.

| Requirement (docs) | Implementing line / verifier | State |
|---|---|---|
| `tts.sample_rate` (engine native) | run.py TTS_SAMPLE_RATE=24000, mastered to 44.1k | ✅ |
| `tts.bitrate` / `format` | recipe.yaml 192k mp3 | ✅ |
| `tts.chunk_size` 300 | run.py MAX_CHARS_PER_TTS + chunk_text | ✅ |
| `tts.overlap_ms` crossfade between chunks | run.py crossfade_join + declared_overlap_ms | ✅ 2026-11-22 (audible seams fixed) |
| `tts.synthesis_mode` (this recipe's declaration) | run.py synthesis_mode() — zero_shot, canonical prompt shape | ✅ 2026-11-22 |
| `mastering.target_rms_db` ACX -23..-18 | mastering-chain.yaml loudnorm I=-18, read by run.py mastering_filter, measured in qc | ✅ (both YAMLs were -16; fixed #181) |
| `mastering.max_peak_db` / `max_noise_floor_db` | acx_verdict measured | ✅ |
| `mastering.room_tone_ms` head/tail | run.py _room_tone_filter (1000/3000) | ✅ 2026-11-22 |
| `packaging` m4b aac 96k, stik=2, ftyp M4B | build_m4b_from_wav + common/pkg.finalize_m4b — stik written as a real `moov/udta/meta/ilst` entry, then all three claims read back from the built file (#185) | ✅ 2026-12-10 (the old `_patch_stik` appended a top-level box after `mdat`; players ignored it) |
| `packaging.chapters.style: both` (quicktime + nero) | ffmpeg writes the QuickTime text track and the `chpl` atom; `finalize_m4b` writes `chpl` only when the muxer did not, and validates marker count/timestamps against the segment list (#185) | ✅ 2026-12-10 (the old chpl splice was off by 4 and could only run on an ffmpeg that wrote no chpl) |
| `packaging.chapters.read_header` (docs example true) | packaging.yaml read_header: false — **unruled divergence, operator decision** | ⚠️ flagged |
| `packaging.metadata.template` (jinja2) | hardcoded metadata.json (same fields) — **structural divergence** | ⚠️ flagged |
| `packaging.cover_art.required: true` | recipe.yaml required: false — samples carry covers; **unruled divergence** | ⚠️ flagged |
| `qc.reference_hash` | run.py sha256 of the voice reference in qc-report | ✅ 2026-11-22 |
| `qc.acx_compliant` | MEASURED (loudnorm + astats) since #113 | ✅ |
| `qc.test_sentence` / `qc.max_distortion` | not implemented — **undefined operationalization, operator decision** | ⚠️ flagged |
| Chunk state passing / chapters as reset points (recipe-schema.md) | recipe/common/annotation.py + annotate_chapter | ✅ (#112) |
| Metadata-only cues, reject-and-retry, declared tags only | recipe/common/annotation.py | ✅ (#112, #114) |
| GPU or fail | worker device request + recipe cuda gate | ✅ (#101, #103) |
| Tone handoff across chunks (design baseline 2026-11-22; docs imply via "state dependency"/"audio state" overview.md:70-73) | run.py prime_tail_slice + chapter chains; declared tts.priming / priming_tail_ms; MEASURED counters (canonical/tail/full/re-anchor) in qc-report | ✅ (#115) |
| Chunks serial within a chapter, chapters parallel (overview.md:70-73, voice-recipe.md:308) | run.py synthesize_chains — the pool's unit of work is the chapter chain | ✅ (#115; restores the docs model by construction) |

Flagged rows are decision items for the operator; none block a sample.
