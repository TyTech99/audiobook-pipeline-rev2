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
- Follow `docs/PRINCIPLES.md`. Read `README.md` and the relevant architecture
  docs when unfamiliar with the area.

## Environments

- The default dev/test environment alias is `5060`.
- Environment topology lives in `docs/operations/environments/<alias>.yaml`.
  The manifest is the source of truth for machines and role bindings.
- Human-readable facts and snapshots live in
  `docs/operations/environments/<alias>.md`.
- When a task touches an environment, before running commands, read the
  manifest and card for the alias the user named, or `5060` when no alias was
  named. If either file is missing, stop and tell the user instead of guessing.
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

- Coordinator tests use a real Postgres and Redis and `clean_db` truncates or
  flushes them. Always point tests at isolated test services, never at a live
  deployment.
- Run the tests relevant to the change and report the command and result.

## Secrets

- Never print `/etc/audiobook/*.env`, worker credentials, or other secrets into
  a cloud-model conversation. Read secrets server-side or switch to a local
  model. Do not copy secrets into the repo or an environment card.
