---
name: audiobook-deploy
description: Use when building, deploying, or verifying audiobook-pipeline-rev2 on a dev/test environment
---

# Build, deploy, and verify

Read `AGENTS.md`. Deploy only through the repository-owned `audiobookctl` env
commands. Do not run raw `ssh`, `docker`, `systemctl`, `rsync`, or target-host
`git worktree` commands, and do not write install or update scripts by hand.

## Prepare

1. Use the environment alias the user named. Default to `5060`.
2. Read `docs/operations/environments/<alias>.yaml` and `<alias>.md`. If either
   file is missing, stop and tell the user. Do not guess host or role topology.
3. Confirm the source checkout is clean and the commit is committed and pushed
   to `origin`. Do not deploy uncommitted files.
4. Review the resolved topology and planned commands:

   ```bash
   python3 -m cli env plan --env <alias>
   ```

## Deploy

Run the repository-owned deploy flow from the repo checkout:

```bash
python3 -m cli env deploy --env <alias> --source .
```

The flow resolves the commit, prepares an exact-commit checkout on each target
machine by git, runs the existing coordinator and node update flows in role
order, and runs lightweight smoke checks. Smoke checks cover the deployed
revision, service state, running container, and the coordinator acceptance
check when present. Do not run the full pytest suite during deploy unless the
user asks.

Use `env apply` for role config/install apply, `env status` for read-only
revision and service status, and `env smoke` for standalone smoke checks. To
roll back, deploy the previous known-good commit with
`python3 -m cli env deploy --env <alias> --source . --commit <sha>`.

Report the environment, target commit, per-host revisions, and smoke results.
Call out mixed revisions explicitly.

## Failure

Stop deployment on the first nonzero exit or failed smoke check. Do not retry
with raw commands, another SSH path, or a hand-written workaround.

Open a GitHub issue in this repository using the failure details from the CLI
output (`--json` includes a `failure` object) and `env status` when useful.
Include:

- environment alias
- host
- role
- commit
- command
- expected result
- actual result
- sanitized output
- resulting per-host revisions

Never include secrets or `/etc/audiobook/*.env` contents. Keep product bugs,
deployment automation failures, and environment-card drift as separate issues.
Wait for the fix to land through a repository PR.

## Guardrails

- A deploy that needed improvisation outside these commands is a failed
  deploy, even if the system ends up running. File it as an issue against the
  automation instead of treating the running system as success.
- Dev/test environments only. Get explicit human approval before any production
  deploy.
- Do not run the full pytest suite during deploy unless the user asks.
- Never print `/etc/audiobook/*.env` or other secrets in the conversation.
- Do not edit `.github/`, `.hermes/`, `deploy/`, or `CODEOWNERS`.
- Do not edit installed config or env files by hand; use the CLI apply flow.
