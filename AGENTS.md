# Project instructions

These instructions apply to every agent working in `audiobook-pipeline-rev2`.
OpenCode loads this file automatically. Other tools should read it too.

## Workflow

- Never edit the shared primary checkout. Create a worktree on a branch from
  `origin/main`: `git worktree add .worktrees/<topic> -b <topic> origin/main`.
- Commit on the branch, push the branch, and open a PR against `main`. Never
  push directly to `main`.
- Do not merge PRs or close issues without Ty's approval. Use `Closes #N` only
  when Ty approved that close path.
- Only Ty edits `.github/`, `.hermes/`, `deploy/`, and `CODEOWNERS`. Agents may
  propose changes there, not apply them.
- Follow `docs/explanation/PRINCIPLES.md`. Read `README.md` and the relevant architecture
  docs when unfamiliar with the area.

## Environments

- The default dev/test environment alias is `5060`.
- Environment topology lives in `deploy/environments/<alias>.yaml`.
  The manifest is the source of truth for machines and role bindings.
- Human-readable facts and snapshots live in
  `deploy/environments/<alias>.md`.
- When a task touches an environment, before running commands, read the
  manifest and card for the alias the user named, or `5060` when no alias was
  named. If either file is missing, stop and tell the user instead of guessing.
- An alias with no card yet is a resource to be provisioned, not a usable
  designation: do not send subagents to it. Arrange for that host's local
  agent to inventory the host and build its sandbox pool following
  `docs/how-to/sandbox-pool.md`, prove one lease cycle, and record the
  measured values in `deploy/environments/<alias>.md`. Only then may the
  alias be named in briefs as a usable test resource.
- Machines in a manifest are SSH/tailnet aliases. Roles are capabilities bound
  to machines. One machine may hold multiple roles. Moving a role to another
  machine is a manifest edit; agent instructions do not change.
- Manifests hold role bindings and config references only, never secrets.
  Multi-host environments must use shared S3/MinIO storage; local `file://`
  storage is invalid across hosts.
- The card is a snapshot. Verify live state before changing it.
- Production is a separate environment and credential. Use it only with
  explicit human approval.

## Deployment

- Use `.opencode/skills/audiobook-deploy/SKILL.md` for build, deploy, and
  verification steps. Other agent systems can read the same file.
- Deploy only through repository-owned automation:
  `python3 -m cli env plan`, `env apply`, `env deploy`, `env status`, and
  `env smoke`. Do not invent install or update scripts, and do not run raw
  `ssh`, `docker`, `systemctl`, `rsync`, or target-host `git worktree` commands
  yourself.
- If repository automation lacks a capability you need, stop deployment and
  propose a repository change with tests. Do not work around it by hand.
- Deploy the exact committed revision from a clean checkout pushed to `origin`.
  The automation transfers code by git and leaves operator config and env files
  untouched.
- Deploy updates every role in the environment to one commit and runs only
  lightweight smoke checks. Do not run the full test suite as part of a deploy
  unless the user asks; testing belongs to the fix workflow or a separate
  request.
- If deployment automation fails, stop immediately. Do not retry with raw
  commands or another workaround. File a GitHub issue in this repository with
  the environment, host, role, commit, command, expected result, actual result,
  sanitized output, and resulting per-host revisions. Never include secrets.
  Record product bugs, automation failures, and environment-card drift as
  separate issues.

## Tests

- Never run tests, builds, or smoke checks on the machine hosting your agent,
  and never in that machine's local Docker.
- Run verification in a disposable sandbox VM from the Incus pool on the
  test-environment host (default alias in ## Environments above; pool, image,
  profile, and network are recorded in that host's card,
  `deploy/environments/<alias>.md`):
  fetch your pushed commit into the VM, run the relevant tests and the
  smallest smoke for the affected installation, copy the output back, then
  destroy the VM.
- Coordinator tests use a real Postgres and Redis and `clean_db` truncates or
  flushes them. Inside the VM, point them only at that VM's isolated loopback
  services, never at a live deployment. A suite that skips because its
  services are unreachable is a failed run, not a pass.
- The canonical test environment is reserved for node-runtime, install, and
  cross-host proof. Production is never a test environment.
- If the sandbox pool or any automation you need is unavailable, stop and
  file a GitHub issue instead of building a local substitute.
- Report the branch, commit SHA, exact test commands and results, smoke tier
  and output, confirmation that the VM was destroyed, and every issue you
  filed.

## Secrets

- Never print `/etc/audiobook/*.env`, worker credentials, or other secrets into
  a cloud-model conversation. Read secrets server-side or switch to a local
  model. Do not copy secrets into the repo or an environment card.
