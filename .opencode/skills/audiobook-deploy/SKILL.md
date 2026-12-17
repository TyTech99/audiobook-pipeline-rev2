---
name: audiobook-deploy
description: Use when building, deploying, or verifying audiobook-pipeline-rev2 on a dev/test environment
---

# Build, deploy, and verify

Read `AGENTS.md` and the environment card for the target alias before running
commands. Default alias is `5060`; read
`docs/operations/environments/<alias>.md` when the user names another one.

## Prepare

1. Confirm the target environment and read its card.
2. Verify basic access and live state with read-only commands:
   `ssh <alias> hostname`, `ssh <alias> docker ps`, and the service status.
3. The revision to deploy must be committed on a branch and pushed to `origin`.
   Record the commit with `git rev-parse HEAD`.
4. On the target host, fetch and create a detached worktree at that exact
   commit from the shared primary checkout. Do not edit or switch branches in
   the shared primary checkout. Do not deploy uncommitted files.

```bash
ssh <alias> 'git -C <primary-checkout> fetch origin'
ssh <alias> 'git -C <primary-checkout> worktree add <primary-checkout>/.worktrees/deploy-<short-sha> --detach <full-sha>'
```

Do not run the full test suite as part of a deploy. The smoke checks below
are part of deploy; full tests belong to the `audiobook-issue` workflow or a
separate request.

## Deploy

Choose the update command from what is actually installed on the target host.
On `5060` the live install is the node supervisor. Check `/opt/audiobook` and
the environment card; a host may run coordinator, node, or both.

From the deploy worktree on the target host:

```bash
ssh <alias> 'cd <deploy-worktree> && sudo PYTHONPATH=. python3 -m cli node update --source .'
```

If a coordinator is installed there, also run:

```bash
ssh <alias> 'cd <deploy-worktree> && sudo PYTHONPATH=. python3 -m cli coordinator update --source .'
```

Use the CLI update commands. Do not manually rsync into `/opt/audiobook`; see
`deploy/README.md` for why. The CLI syncs code, rebuilds images, restarts the
service, verifies the running image, and stamps `REVISION`. It leaves operator
config and env files untouched.

## Smoke checks

1. Read the deployed revision and compare it with the deployed commit:
   `ssh <alias> 'cat /opt/audiobook/supervisor/REVISION'` (and the coordinator
   prefix if present).
2. Confirm the service and container are running and healthy:
   `ssh <alias> 'systemctl status audiobook-supervisor.service --no-pager'`,
   `ssh <alias> 'docker ps --filter name=audiobook-supervisor'`, and
   `ssh <alias> 'docker inspect audiobook-supervisor --format "{{.State.Status}}"'`.
3. If a coordinator is listening on the host, run the acceptance check with the
   operator key loaded server-side. Never print the key:

```bash
ssh <alias> 'sudo sh -c "set -a; . /etc/audiobook/coordinator.env; set +a; cd <deploy-worktree>; ./deploy/accept-dev.sh"'
```

4. Report the commit, deployed revision, and smoke check output. On failure,
   report the failing command and relevant logs. To roll back, deploy the
   previous known-good commit with the same update command.

## Guardrails

- Dev/test hosts only. Get explicit human approval before any production deploy.
- Do not run the full pytest suite during deploy unless the user asks.
- Never print `/etc/audiobook/*.env` or other secrets in the conversation.
- Do not edit `.github/`, `.hermes/`, `deploy/`, or `CODEOWNERS`.
- Do not edit installed config or env files by hand; use the CLI update or apply
  flow for code and service changes.
