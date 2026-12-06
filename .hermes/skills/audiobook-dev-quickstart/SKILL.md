---
name: audiobook-dev-quickstart
description: Use when starting ANY dev, test, or QA work in audiobook-pipeline-rev2 — the framing digest. Read this FIRST instead of re-reading README/docs. Carries the architecture map, the files that matter, the exact test-env recipe, the expected baseline, and the worktree quick-form.
category: devops
version: "1.1"
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [audiobook, quickstart, onboarding, testing, digest, rev2]
    related_skills: [audiobook-tts, audiobook-worktree-protocol]
---

# Audiobook dev quickstart — read this first

One read that replaces re-deriving the repo every session. Do **not** re-read
`README.md`, `docs/PRINCIPLES.md`, or the architecture docs each session — this
digest carries their working essence. Read those in full only on your first
session in this repo, or when a task touches ground this digest does not cover.

## What the pipeline is (one screen)

PDF/EPUB → audiobook, two job types, two stages, host-local storage:

1. **Prep** (CPU): source → book package (clean EPUB, narrator script, page
   ledger, cover, metadata, LLM analysis). Ends at `prep_complete`.
2. **Convert** (GPU): book package → audiobook via a voice-recipe container.
   Ends at `complete`. Convert submission requires `prep_job_id` and passes
   the **admission gate** (`coordinator/services/admission.py`) — the
   package is validated against the contract before enqueue (#126).

A **coordinator** (FastAPI, port :8000, Docker Compose) owns Postgres state +
Redis queues. **Workers** claim jobs off Redis (`blmove`), write heartbeat
claim records, and report back. A **reaper** reclaims stale jobs. Artifacts live
on whichever worker claimed the job, under `/var/lib/audiobook`.

## The files that matter

1. `coordinator/main.py` — app factory, lifespan, operator key hashes.
2. `coordinator/auth.py` — `Principal`; two bearer key classes: operator
   (static, in `/etc/audiobook/coordinator.env`) and node (one-time mint at
   invite). Per-route `get_principal` checks.
3. `coordinator/routers/jobs.py` — submit / read / start / progress /
   complete / fail endpoints. Completion currently stores caller-supplied
   paths (that is what #125 tightens).
4. `coordinator/routers/nodes.py` — operator-only invite, register, heartbeat.
5. `coordinator/services/jobs.py` — queue push, `_verify_claim_token`,
   completion paths, `PREP_QUEUE` / `CONVERT_QUEUE`.
6. `coordinator/services/nodes.py`, `services/reaper.py`, `services/rules.py`
   (`hash_key` sha256, node-id regex, queue names).
7. `coordinator/db/postgres.py` — connection pool; `db/schema.sql` — tables.
8. `worker/tts/worker.py` — claim loop, recipe-container launch, reporting.
   `worker/prep/worker.py` — OCR passes, LLM analysis, package build.
   `worker/common/llm_client.py` — LLM endpoint resolution.
9. Tests: `coordinator/tests/` (conftest harness: real PG + real Redis,
   `clean_db` fixture TRUNCATES — never point it at live state),
   `tests/test_e2e.py` (coordinator + prep worker end-to-end),
   `worker/prep/tests/test_prep.py`, `worker/tts/tests/test_tts.py`.
10. `package_contract/` — shared pure-stdlib contract package:
    `build_manifest()` (prep output), `validate_package_dir()` + `Violation`
    codes, `ARTIFACT_LOGICAL_NAMES` (11 logical names), `QUALITY_PROFILES`,
    pronunciation resolution (#75, validation only). One behavior, one place
    — imported by `worker/prep/worker.py` and
    `coordinator/services/admission.py` (convert gate: 404
    `package_not_found` / 409 `package_stale` / 422 incomplete, corrupt,
    version_unsupported, invalid).
11. `docs/api/openapi.json` — generated reference
    (`docs/api/generate_openapi.py`); `coordinator/tests/test_api_reference.py`
    fails on drift — regenerate after model changes.

## Test environment — the exact recipe

From your worktree root:

```bash
# venv (Python 3.12 for wheel compatibility; .venv/ is gitignored)
uv venv --python 3.12 .venv && source .venv/bin/activate
uv pip install -r coordinator/requirements.txt -r worker/prep/requirements.txt -r worker/tts/requirements.txt

# isolated loopback PG + Redis — NEVER the live ones (clean_db truncates/flushes)
docker run -d --name abtest-pg   -e POSTGRES_PASSWORD=<pick> -p 127.0.0.1:55432:5432 postgres:16
docker exec abtest-pg createdb -U postgres audiobook_test   # or match conftest's user
docker run -d --name abtest-redis -p 127.0.0.1:6379:6379 redis:7

export DATABASE_URL='postgresql://<user>:<pick>@127.0.0.1:55432/audiobook_test'
# conftest honors DATABASE_URL; check coordinator/tests/conftest.py for the
# Redis env var it expects and point it at your loopback Redis.
pytest coordinator/tests -q
```

**Baseline to expect** (verified at `c27bb52`): 217 collected; 117 passed;
1 pre-existing failure `test_e2e_convert_job_with_stub_runner` (FakeRedis stub
lacks `set`/`delete` for the heartbeat thread — harness gap, not yours); 2
pre-existing collection errors in `recipe/common/tests` (`No module named
'common'`). Anything beyond that is new breakage.

**Update after #130 (PR #131)**: the recipe/common collection errors and the
3 `recipe/ggardner-indextts` failures are fixed — `recipe/` is green (89
tests, any order). `recipe/common/tests/conftest.py` now puts the recipe root
on sys.path, mirroring the recipe image's `PYTHONPATH=<recipe root>` strata;
the ggardner fixture no longer pins a literal voice (a swap is a declaration
edit), and the emotion tests use the module-global `run` binding instead of
`import run` in test bodies (pytest's collection phase rebinds
`sys.modules['run']` to whichever recipe imported last — the suite-order
trap). Remaining known failures on main: 4 ×
`cli/tests/test_flows.py::test_update_node_*` (b7d938a fixture drift —
repaired test-only in PR #128, pending merge) and the e2e FakeRedis harness
gap above. Full suite with test PG+Redis up: 253 collected; 248 passed;
5 failed (all known).

**Current baseline (2026-12-06, #126 branch `adebebb`, QA 350/0 reconciled):**
QA's "whole repo" includes `recipe/` (89 tests) — the 6-dir command above
excludes it. Whole repo:
`pytest tests/ supervisor/tests cli/tests coordinator/tests worker/prep/tests worker/tts/tests recipe/ -q`
→ **427 passed, 0 failed, 0 skipped** (abtest fixtures; `REDIS_PASSWORD`
empty — export `DATABASE_URL` AND `REDIS_PASSWORD` before running or ~71
fixture-dependent tests silently skip). The branch adds 77 tests over the
`4f5750d` baseline (62 contract + 9 admission + 3 API-reference + 3
deploy-sync); 0 removed (4 "removed" functions are migration replacements
in `test_job_claims.py`/`test_jobs.py`, net zero).

## Deploy: shared top-level packages (#126 lesson)

Images build from the **prefix** context — the installed compose uses
`context: .` and the node's `build-images.sh` resolves `CONTEXT=prefix` —
not the repo root. A new top-level package (like `package_contract/`) needs
**all** of:

1. a `COPY <pkg>` line in every Dockerfile whose image imports it
   (`PYTHONPATH=/opt/audiobook` already resolves top-level packages);
2. sync in `cli/flows.py`: coordinator install (`_install_coordinator_files`)
   and update (`_update_coordinator`), node install
   (`_install_supervisor_files`) and update (`_update_node` packages map).

Miss any of these and the image build fails on the host with a missing
context path — a repo-checkout build never shows it. `cli/tests/test_flows.py`
covers the sync side (#126).

## Live deployment — learn it live

1. Deployment state **changes with every build** — never rely on remembered
   facts. Ask `@audiobook-pipeline-cos` (coordinates the deployment) or
   `@rufus` (DevOps lead), then verify what you're told: `docker ps`, the
   coordinator API, `gh`.
2. The live stack on this host (192.168.1.201) is a **dev/test bed** — it
   exists to be used for testing completed work. Use it read-only unless the
   operator approved more.
3. NEVER point test fixtures at the live Postgres/Redis — `clean_db`
   truncates; that destroys live state.

## Worktree quick-form (full protocol: audiobook-worktree-protocol)

```bash
git fetch origin
git worktree add .worktrees/<topic> -b <topic> origin/main
# work there; one logical change per branch; PR against main; never push main
git worktree remove .worktrees/<topic>   # after merge; delete the branch
```

## Operator principles (distilled from docs/PRINCIPLES.md)

Accurate narration is the end goal — every other rule serves it. Nothing the
author wrote is changed silently; every transformation is attributed.
Deterministic before heuristic before inference; cost scales with blast
radius; no logic fragmentation (one behavior, one place). Read the full doc
once on your first session — not every session.

## Maintenance rule

Changing the test harness, the claim/auth flow, or the architecture shape?
Update this skill **in the same PR**. A stale line here = every future session
inherits the confusion.