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
- Environment facts live in `docs/operations/environments/<alias>.md`.
- When a task touches a remote host, before running commands, read the card for
  the alias the user named, or `5060` when no alias was named. If the card is
  missing, stop and tell the user instead of guessing.
- The card is a snapshot. Verify live state before changing it.
- Production is a separate environment and credential. Use it only with
  explicit human approval.

## Deployment

- Use `.opencode/skills/audiobook-deploy/SKILL.md` for build, deploy, and
  verification steps. Other agent systems can read the same file.
- Deploy the exact committed revision. The OpenCode checkout and the target
  host are separate filesystems; transfer by git, not by copying files between
  their checkouts.
- A deploy updates the target and runs only lightweight smoke checks. Do not
  run the full test suite as part of a deploy unless the user asks; testing
  belongs to the fix workflow or a separate request.
- Use the CLI update commands. Do not manually rsync into `/opt/audiobook`.

## Tests

- Coordinator tests use a real Postgres and Redis and `clean_db` truncates or
  flushes them. Always point tests at isolated test services, never at a live
  deployment.
- Run the tests relevant to the change and report the command and result.

## Secrets

- Never print `/etc/audiobook/*.env`, worker credentials, or other secrets into
  a cloud-model conversation. Read secrets server-side or switch to a local
  model. Do not copy secrets into the repo or an environment card.
