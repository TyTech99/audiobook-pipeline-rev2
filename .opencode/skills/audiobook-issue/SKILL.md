---
name: audiobook-issue
description: Use when fixing issues, bugs, features, or tests in audiobook-pipeline-rev2
---

# Fix an issue in audiobook-pipeline-rev2

Read `AGENTS.md` before starting.

## Window

- Work in a git worktree on a new branch from `origin/main`:
  `git fetch origin && git worktree add .worktrees/<topic> -b <topic> origin/main`.
- Do not edit the shared primary checkout. Do not push to `main`.
- Do not merge a PR or close an issue. Use `Closes #N` only when Ty approved it.

## Understand and change

1. Read the issue and the relevant tests and code.
2. Follow `docs/explanation/PRINCIPLES.md` and the architecture doc for the area.
3. Make the smallest change that fixes the issue. Keep behavior in one place.
4. Add or update tests for the changed behavior.

## Open an issue

Every new GitHub issue body must begin exactly with `The scenario is:`,
followed by a sentence that names the actor explicitly as a human, an AI
agent, or a system component and states their goal. Then give `Friction:`
and `Recommendation:` sections. For example, an opening might read: "The
scenario is: an AI coding subagent fixing a coordinator bug wants to prove
the change inside a sandbox VM."

## Test

Verification never runs on the machine hosting your agent and never in its
local Docker. It runs in a disposable sandbox VM leased from the pool on
the test-environment host (the alias named in your brief, or the default
alias in `AGENTS.md` ## Environments — currently `5060`). How the pool was
built is in `docs/how-to/sandbox-pool.md`; the concrete pool values — host
alias, project, golden image alias, profile, bridge, and SSH user — are in
the sandbox section of that host's card,
`deploy/environments/<alias>.md`. Read that card section first and use its
values. If the pool, golden image, or project is missing, stop and file a
GitHub issue instead of testing anywhere else.

Lease lifecycle:

1. Name your lease from the task and your pushed commit, for example
   `ab-<task-slug>-<short-sha>`. If that name already exists on the host it
   belongs to another agent: pick a new suffix, and never reuse, stop, or
   delete another agent's VM.
2. On the agent machine, generate a fresh ephemeral keypair for this lease
   only. The private key stays on the agent machine and is deleted at
   cleanup; only the public key goes to the host.
3. Through the transport the card records — the configured Incus remote
   driven directly from this machine under the restricted TLS identity,
   or the sudo-operator path on the host — initialize your VM from the
   golden image with `--project sandbox --profile sandbox` (values from
   the card), put its network device on the sandbox bridge, set
   `cloud-init.user-data` carrying your public key under
   `ssh_authorized_keys` for the card's SSH user before first start, and
   start it. SSH to the host is the guest jump path only;
   it is never the hypervisor transport under the TLS identity. If the
   project refuses the launch because its instance cap is reached, stop
   and file an issue; do not fall back to any local environment.
4. Reach the guest only through the host, for example
   `ssh -J <host-alias> <ssh-user>@<guest-ip>`, taking the guest address
   from the host's instance listing. Stock cloud images have no Incus
   agent, so SSH is the access path, not `incus exec`. Confirm you are in
   the right guest (hostname, sandbox-subnet address, regenerated SSH host
   keys present) before doing anything else.
5. Get your exact pushed commit into the guest without editing there:
   transfer a git bundle of the pushed branch through the host jump, or
   clone/fetch with the per-lease read-only method the card records. Then
   verify `git rev-parse HEAD` inside the guest equals the pushed SHA. A
   mismatch means stop; you are looking at the wrong code.
6. Inside the guest, start isolated loopback Postgres and Redis bound to
   loopback only, export `DATABASE_URL` and `REDIS_PASSWORD` for that guest
   only, and run the relevant tests, for example
   `python3 -m pytest coordinator/tests -q`, and the whole suite before
   hand-back with `python3 -m pytest tests/ supervisor/tests cli/tests
   coordinator/tests worker/prep/tests worker/tts/tests recipe/ -q`. Then
   run the smallest smoke for the affected installation. A suite that
   skips because its services are unreachable is a failed run, not a pass.
7. Copy the outputs back through the host jump as evidence, then destroy
   your VM on the host (`incus delete --force`) and confirm it no longer
   appears in the host's instance list. Deleting also revokes your
   ephemeral key; remove the local private key too. Cleanup happens even
   when tests fail. If the host becomes unreachable before cleanup,
   report the exact VM name as leaked in your hand-back and in an issue
   instead of silently leaving it running.

## Finish

- Commit on the branch, push it, and open a PR against `main`.
- Report the branch, commit SHA, test commands and results, smoke tier and
  output, the sandbox VM name with confirmation it was destroyed, and every
  issue you filed.
- If the task asks to deploy, load the `audiobook-deploy` skill after the
  commit is pushed.
