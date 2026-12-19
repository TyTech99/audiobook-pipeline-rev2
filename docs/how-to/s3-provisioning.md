# S3 provisioning runbook (agent-facing)

How an operator hands an agent "go get me S3 storage at AWS" (or MinIO, R2,
B2) and gets back a correct, least-privilege result. This is the
provisioning runbook #177 asks for; the architecture contract it feeds is
[`docs/explanation/storage.md`](../explanation/storage.md), and the installer-facing setup
steps are [`deploy/setup.md`](../../deploy/setup.md).

Grounded in code at commit `f7d45be`. The runbook's job is to produce exactly
the five artifacts the pipeline consumes and nothing more.

## What the pipeline needs (recap)

The pipeline consumes one pre-existing bucket through three job-scoped prefix
trees (`coordinator/services/storage.py:29-39`):

```
s3://<bucket>/submissions/{job_id}/
s3://<bucket>/packages/{job_id}/
s3://<bucket>/audio/{job_id}/
```

It talks S3 via boto3 with an explicit endpoint URL, region, and one static
access key / secret key pair held by the coordinator only
(`coordinator/services/storage.py:42-49`;
`worker/common/storage_backend.py:72-78`). Workers hold no keys — they get
per-object presigned URLs at claim time
(`worker/common/storage.py:36-39`). The pipeline never creates buckets
(#177: the product must not stand up the backend).

## Provider paths

All four providers below speak the S3 API the pipeline's boto3 client uses
(`boto3.client("s3", endpoint_url=..., region_name=..., ...)`). Differences
that matter to provisioning:

| Provider | S3-API compatible | Endpoint style | Notes for the pipeline |
| --- | --- | --- | --- |
| AWS S3 | Yes (native) | Virtual-hosted (`<bucket>.s3.<region>.amazonaws.com`) | Set the real bucket region; the config literal `us-east-1` (`config/coordinator.yaml:28`) is wrong for any other region. |
| MinIO | Yes (self-hosted S3-compatible) | Path-style typical (`http://<host>:9000/<bucket>`) | Reference implementation in the code comments (`worker/common/storage_backend.py:5`). Must be provisioned by the operator — the product stack's bundled `minio`/`minio-init` services are slated for removal (#177 requirement 2) and are a known contradiction while present (`deploy/docker-compose.dev.yml:24-48`). |
| Cloudflare R2 | Yes (S3-compatible API) | Provider-issued endpoint (`https://<account_id>.r2.cloudflarestorage.com`) | R2 has no region concept in the S3 sense; supply the provider's endpoint and a region value the client accepts. No egress fees — good for artifact download. |
| Backblaze B2 | Yes (S3-compatible API) | Provider-issued endpoint (`https://s3.<region>.backblazeb2.com`) | B2 buckets are region-scoped at creation; use the B2 S3-compatible endpoint, not the native B2 API. |

**Endpoint-style caution (path-style vs virtual-hosted).** The code configures
the boto3 client with `endpoint_url`, `region_name`, and the key pair only —
it sets **no** addressing-style option anywhere
(`coordinator/services/storage.py:42-49`,
`worker/common/storage_backend.py:72-78`; grep for addressing/path-style in
`coordinator/` and `worker/` returns nothing). boto3's default behavior then
applies: virtual-hosted style for DNS-compatible bucket names on AWS, and
provider defaults for custom endpoints. Two consequences for the agent:

1. On MinIO and other self-hosted stores, confirm the store resolves
   `<bucket>.<endpoint>` (wildcard DNS / virtual-hosted) or that the client
   falls back to path-style; a bucket name with underscores or uppercase will
   force path-style and can break virtual-hosted-only setups.
2. When handing an agent a provider, state the endpoint URL verbatim — the
   pipeline passes it straight through as `endpoint_url` and never rewrites
   it.

## Bucket naming and region practice

1. **One bucket per installation**, named for the fleet, not the job. The
   pipeline's own docs assume `audiobook-pipeline`
   (`docs/explanation/commissioning.md:106`); that literal is hardcoded in
   `config/coordinator.yaml:25` and can only be changed by editing the
   installed YAML (known defect (b) in
   [`storage.md`](../explanation/storage.md#defect-b-hardcoded-bucket-and-region-in-configcoordinatoryaml)).
   If you keep the default name, no YAML edit is needed.
2. **Bucket names are DNS-compatible**: lowercase letters, numbers, dots,
   hyphens; 3–63 characters; no underscores; must not look like an IP
   address. This is both an S3 rule and what keeps virtual-hosted addressing
   working.
3. **Region**: pick the region closest to the workers (artifacts move
   worker→bucket→worker). Record it. If it is not `us-east-1`, the installed
   `config/coordinator.yaml:28` literal must be edited; workers carry no
   region configuration (`worker/common/settings.py:75-76` reads no
   region env var).
4. **Versioning and lifecycle are the operator's choice**, not the pipeline's.
   The pipeline writes and deletes objects
   (`worker/common/storage_backend.py:80-93`) but never reads history; if the
   operator enables versioning, old versions accumulate without the pipeline
   cleaning them. A lifecycle rule expiring non-current versions is a
   reasonable default; the pipeline does not require it.
5. **Public access: block it.** Everything the pipeline moves goes through
   coordinator-minted presigned URLs
   (`coordinator/services/storage.py:114-118`); no object needs to be public.

## Least-privilege IAM policy (AWS S3)

Scope the access key to the one bucket and the three prefix trees. Replace
`YOUR-BUCKET` with the bucket name. This is the policy to attach to the key
the coordinator holds:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadWriteJobObjects",
      "Effect": "Allow",
      "Action": [
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
        "s3:AbortMultipartUpload",
        "s3:ListMultipartUploadParts"
      ],
      "Resource": [
        "arn:aws:s3:::YOUR-BUCKET/submissions/*",
        "arn:aws:s3:::YOUR-BUCKET/packages/*",
        "arn:aws:s3:::YOUR-BUCKET/audio/*"
      ]
    },
    {
      "Sid": "ListJobPrefixes",
      "Effect": "Allow",
      "Action": [
        "s3:ListBucket",
        "s3:GetBucketLocation"
      ],
      "Resource": "arn:aws:s3:::YOUR-BUCKET",
      "Condition": {
        "StringLike": {
          "s3:prefix": [
            "submissions/",
            "submissions/*",
            "packages/",
            "packages/*",
            "audio/",
            "audio/*"
          ]
        }
      }
    }
  ]
}
```

Why each piece:

1. `s3:GetObject` / `s3:PutObject` on the three prefix trees — the worker's
   presigned GET/PUT operations (`coordinator/services/storage.py:108-113`).
2. `s3:DeleteObject` — the backend's delete operation
   (`worker/common/storage_backend.py:90-93`).
3. Multipart actions — the coordinator mints part URLs above the 100 MB
   threshold (`coordinator/services/storage.py:8-10, 24, 92-102`);
   `AbortMultipartUpload` and `ListMultipartUploadParts` cover cleanup and
   part listing.
4. `s3:ListBucket` constrained by `s3:prefix` — the coordinator lists objects
   under a job's prefix for artifact enumeration
   (`coordinator/services/storage.py:192-211`,
   `coordinator/services/jobs.py:128-146`). The `Condition` keeps listing
   inside the three trees.
5. `s3:GetBucketLocation` — boto3 region discovery when the client first
   touches the bucket.

**Do not** grant `s3:*`, `s3:CreateBucket`, `s3:DeleteBucket`, or
account-level actions. The pipeline never creates or deletes buckets
(#177: the product must not stand up the backend), and a broad policy makes a
leaked coordinator key a fleet-wide storage key.

For MinIO/R2/B2, express the same scoping with the provider's policy
language: one bucket, three prefix trees, get/put/delete/list + multipart,
no bucket creation or deletion.

## The five values and where each goes

| Artifact | Coordinator host | Worker node |
| --- | --- | --- |
| Endpoint URL | `S3_ENDPOINT` in `/etc/audiobook/coordinator.env` | Delivered per job by the coordinator (presigned URLs; queue-message `output_prefix`) |
| Bucket name | `config/coordinator.yaml` `s3.bucket` (literal — edit YAML if not `audiobook-pipeline`) | Delivered per job by the coordinator (presigned URLs; queue-message `output_prefix`) |
| Access key | `S3_ACCESS_KEY` in `/etc/audiobook/coordinator.env` | — (workers hold no keys) |
| Secret key | `S3_SECRET_KEY` in `/etc/audiobook/coordinator.env` | — (workers hold no keys) |
| Region | `config/coordinator.yaml` `s3.region` (literal — edit YAML if not `us-east-1`) | — (no region env var is read) |

Workers hold no S3 configuration at all: there is nothing to write on a
worker node, and legacy `S3_*` lines in an existing `node.env` can be
deleted (#252).

Full detail, including the two hard gaps (bucket/region are YAML literals;
the install CLI collects only the endpoint), is in
[`deploy/setup.md`](../../deploy/setup.md).

## Validation checklist (prove connectivity before a job runs)

Run these after provisioning and before the first job. The pipeline itself
does **not** probe S3 at startup or at claim time today (#177 requirement 9
is not implemented — see
[`storage.md`](../explanation/storage.md#what-happens-when-s3-is-unconfigured-fail-loud-reality)),
so these manual checks are the only proof the dependency works:

1. **Endpoint reachable from both hosts.** From the coordinator host and
   from each worker node:

   ```bash
   curl -sS -o /dev/null -w "%{http_code}\n" <ENDPOINT>
   ```

   Any HTTP response (even 403) proves reachability; a timeout or DNS failure
   does not.

2. **Credentials valid.** With the coordinator's key pair:

   ```bash
   aws --endpoint-url <ENDPOINT> s3 ls s3://<BUCKET>/
   ```

   An empty listing with exit 0 proves auth + bucket access. `AccessDenied`
   means the policy or key is wrong.

3. **Write into each prefix tree.** The presign path only allows the three
   trees, so prove each is writable:

   ```bash
   aws --endpoint-url <ENDPOINT> s3 cp /etc/hostname s3://<BUCKET>/submissions/probe.txt
   aws --endpoint-url <ENDPOINT> s3 cp /etc/hostname s3://<BUCKET>/packages/probe.txt
   aws --endpoint-url <ENDPOINT> s3 cp /etc/hostname s3://<BUCKET>/audio/probe.txt
   aws --endpoint-url <ENDPOINT> s3 rm s3://<BUCKET>/submissions/probe.txt
   aws --endpoint-url <ENDPOINT> s3 rm s3://<BUCKET>/packages/probe.txt
   aws --endpoint-url <ENDPOINT> s3 rm s3://<BUCKET>/audio/probe.txt
   ```

4. **Presign works end-to-end.** With the coordinator running and the env in
   place, mint a URL through the real endpoint and fetch it:

   ```bash
   # node key required; claim a probe job first, then:
   curl -sS -X POST <COORDINATOR_URL>/jobs/<JOB_ID>/presign \
     -H "Authorization: Bearer <NODE_API_KEY>" \
     -H "Content-Type: application/json" \
     -d '{"objects": [{"key": "packages/<JOB_ID>/probe.txt", "method": "put"}], "claim_token": "***"}'
   ```

   A 200 with a URL proves config expansion, credentials, and prefix
   containment all work together. A `503 storage_disabled` means an env
   value is missing or empty
   (`coordinator/services/storage.py:64-67`) — check the env names against
   defect (a) in [`storage.md`](../explanation/storage.md#defect-a-env-name-mismatch-between-compose-and-config).

5. **`/health` sanity.** `GET /health` reports `"s3": "configured"` when
   `S3_ENDPOINT` is set (`coordinator/routers/health.py:21`). Treat this as a
   config flag only — it is **not** a connectivity proof (the code never
   probes); steps 1–4 above are the proof.

6. **No worker-side S3 configuration.** There is nothing to write or check
   in `node.env`. Step 4's presign round-trip is the proof that storage
   instruction reached the worker; any legacy `S3_*` lines in a node env
   can be deleted (#252).

## Anti-patterns

1. **Bucket-per-job.** The pipeline scopes jobs by **key prefix** inside one
   bucket (`coordinator/services/storage.py:29-39`), and the coordinator
   rejects any key outside the configured bucket
   (`coordinator/services/storage.py:201-202`). A per-job bucket layout is
   unusable without code changes.
2. **Broad `s3:*` policies.** A leaked coordinator key becomes a
   fleet-wide storage key, and the policy stops enforcing the three-tree
   containment the code assumes. Scope to the bucket + three trees.
3. **Committing credentials.** Keys belong in `/etc/audiobook/*.env` mode
   `0600` on the hosts, never in the repo, the state file, or a commit. The
   state file (`deploy/examples/coordinator.example.yaml`) carries `s3_endpoint`
   only and never keys.
4. **Path-style confusion.** Setting an endpoint but assuming virtual-hosted
   addressing works on a store without wildcard DNS (or vice versa) produces
   `NoSuchBucket`/`AuthorizationHeaderMalformed` errors that look like
   credential failures. The code sets no addressing style
   (`coordinator/services/storage.py:42-49`); verify the store's addressing
   behavior during validation step 2.
5. **Wrong region.** A region that does not match the bucket yields
   `PermanentRedirect`/`AuthorizationHeaderMalformed` on AWS. The config
   literal is `us-east-1` (`config/coordinator.yaml:28`) and the worker
   backend default is `us-east-1` (`worker/common/storage_backend.py:67`);
   anything else needs the YAML edit and a worker-side check.
6. **Letting the product create the bucket.** Asking the pipeline (or its
   compose stack) to stand up MinIO inlines the backend the #177 contract
   says stays external. Provision the store out of band; the bundled
   `minio`/`minio-init` services are a known defect to be removed, not a
   pattern to copy.
7. **Static S3 configuration on workers.** Any `S3_*` value in `node.env` —
   endpoint, bucket, or keys — is dead configuration that no worker code
   path consumes (`worker/common/storage.py:36-39`,
   `worker/common/settings.py:75-76`); workers run on the coordinator's
   queue-message `output_prefix` and claim-time presigned URLs only
   (#124 P2 ruling, #252). Nothing S3-shaped belongs on a worker node.