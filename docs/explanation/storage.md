# Storage architecture — the S3 provisioning contract

This is the architecture/provisioning reference for pipeline storage (#177
requirement 6). The installer-facing step-by-step is `deploy/setup.md`; it
points here instead of restating this contract.

Every claim below is grounded in the code at commit `f7d45be` (origin/main,
2026-12-10), with the queue-message prefix paragraph updated by the first
#124 implementation slice and the contradiction ledger refreshed against
origin/main at `b38fd70` (2026-12-19). Where the code diverges from the
desired contract, the divergence is flagged inline and collected in
[Known defects and contradictions](#known-defects-and-contradictions-with-177).

## The S3 seam: what the product consumes, what it never creates

The pipeline consumes an **external, provisioned S3-compatible object store**.
The product talks to it; the product never stands it up. This is the same
relationship as the LLM endpoint: an existing dependency the installing human
supplies connection details for.

What the product consumes:

1. A **coordinator-side** storage module that mints presigned URLs and lists
   objects — `coordinator/services/storage.py`. The module docstring states
   the rule: "The coordinator holds the runtime service credential in env
   (never persisted, never returned) and uses it at claim time to mint
   short-lived, per-object presigned URLs. Workers receive runtime-only URLs
   scoped to the job's assigned prefixes; the coordinator never proxies blob
   traffic" (`coordinator/services/storage.py:3-6`). Presigned URLs there are
   signed with SigV4 explicitly (`config=Config(signature_version="s3v4")` in
   `_client`): botocore's default S3 signer in `us-east-1` presigns with the
   legacy V2 query style, which S3-compatible stores reject with
   `403 SignatureDoesNotMatch`.
2. A **worker-side** storage seam addressed by `s3://bucket/key` URIs —
   `worker/common/storage_backend.py`. The `StorageBackend` ABC defines
   get/put/list/delete (`worker/common/storage_backend.py:32-52`);
   `S3Backend` talks to "any S3-compatible object store" via boto3
   (`worker/common/storage_backend.py:1-11, 55-113`). `LocalBackend` exists
   only as a test fake: "No local-file fallback in production code. The local
   backend is a test fake only" (`worker/common/storage_backend.py:116-121`).
3. **Presigned transfer helpers** on the worker side —
   `worker/common/storage.py`. Workers ask the coordinator for per-object URLs
   and move bytes directly; "Workers never see the service credential and
   never hold long-lived S3 keys (#124 P2 ruling)"
   (`worker/common/storage.py:36-39`). `download_bytes` refuses an `s3://`
   URI without a coordinator-issued presigned URL
   (`worker/common/storage.py:64-77`).

What the product never creates:

1. No product code creates a bucket. The only bucket creation in the repo is
   the dev-compose `minio-init` service (`deploy/docker-compose.dev.yml:36-48`),
   which is dev-stack scaffolding that #177 requirement 2 requires removed
   from the product stack. It is still present at this commit — see
   [contradiction 1](#contradictions-with-177-beyond-the-two-known-defects).
2. Workers hold no static S3 credentials. Worker settings read only
   `S3_ENDPOINT` and `S3_BUCKET` from env; "Empty when unset; scoped
   credentials arrive at claim time (P2), not from static config"
   (`worker/common/settings.py:71-75`).
3. The coordinator never proxies blob traffic — it only signs and lists
   (`coordinator/services/storage.py:5-6`,
   `coordinator/routers/storage.py:4-5`).

## The three job-scoped output prefixes

Storage is scoped per job under three prefix trees in one bucket
(`coordinator/services/storage.py:29-39`):

```python
_PREFIXES = {
    "prep": ("submissions", "packages"),
    "convert": ("packages", "audio"),
}
```

`allowed_prefixes()` turns those into `"{prefix}/{job_id}/"` per job
(`coordinator/services/storage.py:35-39`), so the three job-scoped prefixes
are:

| Prefix | Written by | Read by |
| --- | --- | --- |
| `submissions/{job_id}/` | prep jobs (uploads) | prep jobs |
| `packages/{job_id}/` | prep jobs (the book package) | convert jobs (the input package) |
| `audio/{job_id}/` | convert jobs (the rendered audiobook) | downloaders |

The coordinator enforces containment on both ends:

1. **Presign time**: a write is allowed only inside the job's own output
   prefix, and a read only inside that prefix or the input the coordinator
   gave the job (`submitted_input_scope()` in
   `coordinator/services/storage.py`). Prep's input is the one submitted
   object named by `input_url`; convert's is the already-admitted
   `packages/{prep_job_id}/` tree. Both sit outside the job's own
   `{tree}/{job_id}/` prefixes — the submitter cannot know the job id before
   the coordinator mints it — so the old prefix-only rule 403'd the worker's
   first GET. Everything else is still 403 `forbidden`; a submitted
   `input_url` whose bucket is not the configured bucket is refused with both
   bucket names in the message instead of being signed against the wrong one.
2. **Completion time**: an artifact URL must live under the job's own prefix —
   prep publishes `packages/{job_id}/`, convert publishes `audio/{job_id}/`;
   anything else is rejected `artifact_path_outside_prefix`
   (`coordinator/services/jobs.py:63-80`, rule applied at
   `coordinator/services/jobs.py:76-79`).

Note the queue-message side (updated by the first #124 implementation slice):
every queue message builds its `output_prefix` through one builder,
`storage.output_prefix(settings, job_type, job_id)`
(`coordinator/services/storage.py`), called from submit
(`coordinator/services/jobs.py`, `submit_job`), the retry path
(`fail_job`) and the reaper's rebuilt message
(`coordinator/services/reaper.py`, `_message_from_row`). With an endpoint and
bucket configured the prefix is `s3://{bucket}/{packages|audio}/{job_id}/`;
otherwise it stays the local `file://{STORAGE_ROOT}/...` fallback. The tree
comes from the same table `allowed_prefixes()` uses, so the queue message
cannot drift from the presign and completion containment rules. A job row
that already carries an `s3://` URL keeps resolving through the same
prefixes (`coordinator/services/jobs.py:54, 70-80`).

The consumer side: workers take that `output_prefix` from the queue message
through `worker.common.settings.job_output_prefix()` — the coordinator's
choice of backend, not a path re-derived from the worker's own config. The
prep worker publishes its bundle with presigned PUTs under an `s3://` prefix
and reports the `s3://` package URL at completion; the convert worker then
downloads that package by prefix. Admission materialises an `s3://` package
into a temporary directory with the service credential and runs the existing
package contract, because the coordinator no longer shares a disk with the
worker that produced the bundle.


## Resume checkpoints under the job prefix (#196)

Chapter checkpoints — the recipe's mastered-chapter WAVs, and prep's per-page
OCR records — are resume state, not payload. They live under the job's own
storage prefix at `{tree}/{job_id}/checkpoint/`, beside the artifact tree they
belong to (`audio/{job_id}/checkpoint/` for convert, `packages/{job_id}/`-side
for the prep worker's local page records), and are pruned once the job
succeeds:

- The convert worker mounts the job's checkpoint directory into the recipe
  container at `/checkpoint` (`CHECKPOINT_DIR`), so the recipe never writes
  checkpoints into the staging output tree the worker deletes on every exit
  (`worker/tts/worker.py`). Completed attempts are mirrored to the job's
  `s3://.../checkpoint/` prefix with the coordinator's presigned PUTs, and a
  retry restores them before the recipe starts — a job-level retry resumes
  completed chapters instead of re-synthesizing them.
- Workers hold no delete rights, so the s3:// checkpoint copy is pruned by the
  coordinator when it records a successful convert completion
  (`coordinator/services/jobs.py`, `_prune_checkpoints`, via
  `storage.delete_prefix`). A failed attempt keeps its checkpoints for the
  retry; the worker removes the local copy on success and on cancellation.

## The presigned URL flow

Flow (all citations at this commit):

1. A worker claims a job through the coordinator
   (`worker/prep/worker.py:234-252`), which issues a claim token carried on
   every subsequent call (`worker/prep/worker.py:250-252`).
2. The worker needs an object (input download or output upload) and calls
   `POST /api/v1/jobs/{job_id}/presign` with a node key, the objects list,
   and the claim token (`worker/common/storage.py:28-48`,
   `coordinator/routers/storage.py:26-41`).
3. The endpoint is **node-only** (`coordinator/routers/storage.py:20-23`) and
   **claim-bound**: `job_service._require_claim` rejects the request unless
   the caller holds the current claim for that job
   (`coordinator/routers/storage.py:34`).
4. The coordinator validates each requested object: method is `get` or `put`
   (`coordinator/services/storage.py:79-80`), the key is inside the job's
   allowed prefixes (`coordinator/services/storage.py:81-82`), and the
   requested expiry is inside bounds (`coordinator/services/storage.py:85-86`).
5. It mints the URL with boto3 `generate_presigned_url` — `get_object`,
   `put_object`, or `upload_part` for multipart parts
   (`coordinator/services/storage.py:108-118`) — and returns
   `{key, method, url, expires_in}` per object (`coordinator/services/storage.py:119`).
6. The worker fetches or stores bytes directly against the presigned URL
   (`worker/common/storage.py:51-60`), never touching the service credential.

**Expiry window.** Bounds are `MIN_EXPIRES_IN = 60` and `MAX_EXPIRES_IN =
3600` seconds (`coordinator/services/storage.py:25-26`); a request outside
`[60, 3600]` is rejected `400 invalid_expires_in`
(`coordinator/services/storage.py:85-86`). When the caller omits `expires_in`
the default is `settings.claim_lease_seconds` (`coordinator/services/storage.py:83-84`),
which defaults to 120 seconds (`coordinator/config.py:45`, settable via
`job.claim_lease_seconds` in the config YAML, `coordinator/config.py:114`).
COS's stated 60–3600s window is confirmed by the code.

**Multipart.** Single-part PUT under 100 MB
(`MULTIPART_THRESHOLD_BYTES = 100 * 1024 * 1024`,
`coordinator/services/storage.py:24`); above it the worker requests on-demand
part URLs — `part_number` requires `upload_id`, parts are numbered from 1
(`coordinator/services/storage.py:8-10, 92-102`). Listing stays
coordinator-side (`coordinator/services/storage.py:192-211`): workers never
list a bucket; the coordinator returns object metadata so the API can
enumerate job artifacts (`coordinator/services/jobs.py:119-146`).

## The local-disk fallback rule

The contract (#177 requirement 3): local disk is a fallback **only if the
installing human explicitly agrees**; when chosen, runs are local `file://`;
S3 remains the documented primary.

What the code does today:

1. There is **no opt-in switch**. Local mode is selected implicitly: when no
   endpoint/bucket pair is configured the builder falls back to
   `file://{STORAGE_ROOT}/{tree}/{job_id}/` (`STORAGE_ROOT` defaults to
   `/var/lib/audiobook`), and a half-configured association (endpoint or
   bucket, not both) raises `503 storage_disabled` rather than falling back
   (`storage.output_prefix()` in `coordinator/services/storage.py`). Nothing
   in the code asks an installer to agree to local mode, and nothing refuses
   to run without S3.
2. The worker side has no production local backend: `LocalBackend` is a
   test-only fake (`worker/common/storage_backend.py:116-121`), and
   `download_bytes` serves `file://` and absolute paths only when a URL
   actually arrives as one (`worker/common/storage.py:78-86`).
3. The root README states the contract correctly since #250: local file
   storage is valid only when the Coordinator and workers share one
   host/filesystem, and multi-host environments require externally
   provisioned S3. `deploy/README.md` carried the same "No S3 required"
   sentence until this pass removed it. The code-side remainder — the
   install CLI collecting only `s3_endpoint` — is unchanged and flagged in
   [contradiction 3](#contradictions-with-177-beyond-the-two-known-defects).

So the explicit opt-in rule is **not implemented**: the code runs local by
default and never asks. Documenting reality: today an installer gets local
`file://` runs with no S3 configured and no prompt; the contract requires the
opposite (S3 primary, local only on explicit agreement).

## What happens when S3 is unconfigured (fail-loud reality)

The desired contract (#177 requirements 1, 9): setup requires the S3
connection details as a prerequisite with no silent "local" default; both
coordinator and worker probe S3 at the right moment and stop/report loudly.

What the code does today, step by step:

1. **Config expansion is silent.** Unset `${VAR}` expands to the empty
   string (`coordinator/config.py:14-16`), so a missing `S3_ENDPOINT` yields
   `s3_endpoint=""` with no error at load time.
2. **The coordinator starts anyway.** The lifespan probes Postgres and Redis
   only (`coordinator/main.py:25-70`); there is **no S3 probe at startup**.
3. **`/health` reports a flag, not a probe.** `s3_status = "configured" if
   settings.s3_endpoint else "disabled"`
   (`coordinator/routers/health.py:21`) — a truthiness check on the config
   string, never a network call. An unreachable or bad-credentials endpoint
   still reads `"configured"`. This diverges from #177 requirement 9, which
   wants `/health` to report the result of a real probe.
4. **Failure surfaces at presign time, as 503.** `presign_objects` raises
   `503 storage_disabled` when endpoint or bucket is empty
   (`coordinator/services/storage.py:64-65`) or when credentials are empty
   (`coordinator/services/storage.py:66-67`). Listing does the same
   (`coordinator/services/storage.py:198-199`). The install succeeds while
   storage is unusable; the first worker that needs a presigned URL is the
   first to find out.
5. **Workers do not probe S3 before claiming.** `claim_job` pops from Redis
   and calls the coordinator claim endpoint with no storage check
   (`worker/prep/worker.py:215-252`; TTS worker likewise,
   `worker/tts/worker.py:320-341`). A worker with no S3 reaches the claim,
   takes the job, and fails later at download/upload time — not at claim
   time. This diverges from #177 requirement 9 ("A worker probes S3 before
   it claims a job and fails the claim loudly").

Summary of the divergence: today the pipeline is **fail-silent at setup and
fail-late at presign**, where the contract wants fail-loud at setup
(startup probe + honest `/health`), fail-loud at claim (worker probe), and no
implicit local fallback.

## Known defects and contradictions with #177

### Defect (a): env-name mismatch between compose and config

`deploy/docker-compose.dev.yml:61-62` passes the coordinator container:

```yaml
S3_ACCESS_KEY_ID: ${MINIO_ROOT_USER:-audiobook}
S3_SECRET_ACCESS_KEY: ${MINIO_ROOT_PASSWORD}
```

but `config/coordinator.yaml:26-27` expands different variable names:

```yaml
access_key: "${S3_ACCESS_KEY}"
secret_key: "${S3_SECRET_KEY}"
```

The names never meet: under the dev compose path the coordinator sees empty
access/secret keys, and `presign_objects` raises `503 storage_disabled`
("S3 credentials are not configured", `coordinator/services/storage.py:66-67`)
even though the compose file supplied credentials under different names.
Consequence: **credentials are silently absent unless the installer uses the
code's names** (`S3_ACCESS_KEY` / `S3_SECRET_KEY`). Both sides verified at
commit `f7d45be`.

### Defect (b): hardcoded bucket and region in config/coordinator.yaml

`config/coordinator.yaml:23-28`:

```yaml
s3:
  endpoint: "${S3_ENDPOINT}"
  bucket: "audiobook-pipeline"
  access_key: "${S3_ACCESS_KEY}"
  secret_key: "${S3_SECRET_KEY}"
  region: "us-east-1"
```

The bucket (`:25`) and region (`:28`) are literals — only endpoint and
credentials are env-expandable. An installer who provisions a different
bucket name or a non-`us-east-1` region cannot configure it without editing
the YAML (and the CLI never collects bucket/region/credentials at all:
`render_coordinator_env` writes only `S3_ENDPOINT`,
`cli/_flows/config.py:35-45`). Verified at commit `f7d45be`.

### Contradictions with #177 beyond the two known defects

1. **MinIO still in the product stack.** #177 requirement 2: "Remove `minio`
   and `minio-init` from the product stack; the product never creates the
   backend." At this commit both services are still in
   `deploy/docker-compose.dev.yml:24-48`, and the coordinator's
   `S3_ENDPOINT` defaults to `http://minio:9000` with bucket default
   `audiobook-pipeline` (`deploy/docker-compose.dev.yml:59-60`) — a silent
   default that means "local MinIO", the exact pattern #177 requirement 1
   forbids. Docs reinforce it: "MinIO is fine for the dev stand"
   (`docs/explanation/commissioning.md:106`), "one real prep job using a
   local MinIO bucket" (`docs/explanation/commissioning.md:218`).
2. **No startup probe, no real `/health` probe, no worker claim probe.**
   #177 requirement 9 wants all three; the code has none — see
   [What happens when S3 is unconfigured](#what-happens-when-s3-is-unconfigured-fail-loud-reality)
   above (`coordinator/main.py:25-70`, `coordinator/routers/health.py:21`,
   `worker/prep/worker.py:215-252`).
3. **"No S3 required" local-mode framing — docs side resolved.** #177 makes
   S3 the primary and local disk an explicit opt-in. `README.md` was
   corrected in #250 to state single-host local storage or externally
   provisioned multi-host S3, and this pass removes the matching "No S3
   required" sentence from `deploy/README.md`. The code-side remainder
   stands: the install CLI collects only `s3_endpoint`
   (`deploy/examples/coordinator.example.yaml:30-32`,
   `cli/_flows/config.py:44`) — no bucket, credentials, or region anywhere in
   `cli/`.
4. **Queue messages are always `file://` — resolved.** #177 requirement 4
   wants `s3://` output when S3 is configured. The first #124 implementation
   slice routes all five queue-message sites through
   `storage.output_prefix()`, so a queue message now carries
   `s3://{bucket}/{tree}/{job_id}/` when endpoint and bucket are configured.
   The worker side consumes it: both workers take the message's
   `output_prefix` first through
   `worker.common.settings.job_output_prefix()`
   (`worker/prep/worker.py:802`, `worker/tts/worker.py:478-479`), asserted by
   `worker/common/tests/test_settings.py:27-35`. The #124 P3 consumer work is
   done; the settings-only fallback remains as the designed local-mode path.
5. **No download checksum verification.** #177 requirement 5 asks for
   checksum verification on artifact fetch. No checksum/ETag verification
   exists in the storage or artifact paths at this commit (grep for
   checksum/etag/sha256/md5 across `coordinator/services/storage.py`,
   `coordinator/routers/jobs.py`, `worker/common/storage.py`,
   `worker/common/storage_backend.py` returns nothing).
6. **Docs tell workers to hold static S3 keys — docs side resolved.** #253
   rewrote the commissioning credentials table to "Coordinator env only",
   dropped the S3 lines from the node.env sample, and replaced
   `deploy/setup.md`'s worker-node section with "Worker nodes — no S3
   configuration". What remains is code, not docs:
   `flatten_worker_settings` still reads `S3_ENDPOINT`/`S3_BUCKET` and the
   supervisor still injects four `S3_*` values that no worker code path
   consumes — tracked for deletion in #252. The CLI's `render_node_env`
   writes no S3 variables at all (`cli/_flows/config.py:155-180`).
7. **Storage layout doc shows extra prefix trees.**
   `docs/explanation/overview.md:204-236` depicts `inputs/{job_id}/` and
   `logs/{job_id}/` trees alongside `packages/` and `audio/`; the presign
   containment rule only allows `submissions/`, `packages/`, `audio/`
   (`coordinator/services/storage.py:29-32`) — an `inputs/` or `logs/` key
   would be rejected 403 at presign time.