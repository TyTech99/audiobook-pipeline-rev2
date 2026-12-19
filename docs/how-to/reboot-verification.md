# Reboot verification

Use this only to prove that an install or unit change survives a real host reboot. This is a gated, operator-approved drill, not a routine deploy step.

## Approval gate

1. Get explicit operator approval for the reboot window and the exact hosts involved.
2. Deploy the committed revision through the repo-owned automation in [`../../deploy/README.md`](../../deploy/README.md). Do not improvise host changes.
3. Confirm the relevant units are enabled before rebooting: `systemctl is-enabled audiobook-coordinator` and `systemctl is-enabled audiobook-supervisor` must report `enabled`.

## Pre-reboot snapshot

Record, without secrets, each host's unit state (`systemctl is-active`), container list and restart policies (`docker ps`, `docker inspect ... RestartPolicy`), and the node row or node API state showing `commissioned` with a fresh heartbeat.

## Reboot

Reboot one host at a time, node host first when both a node and coordinator are involved, and verify it returns before touching the next host. Wait for SSH to come back; do not parallelize the reboot.

## Post-reboot verification

1. Coordinator host: the coordinator unit is active, its journal shows the compose-up step completed after Docker started with no ordering errors, and the coordinator, Postgres, and Redis containers are up.
2. Node host: the supervisor unit is enabled and active, and its journal shows the full cold-boot pre-start chain completing before the supervisor starts. A skipped or failed chain step is a failed drill; fix the step through repo automation, never by skipping it.
3. Within about a minute of supervisor start, the node is `commissioned` again and `last_heartbeat_at` is advancing.
4. If a queue has depth, JIT workers appear with restart policy `unless-stopped`.

Attach the sanitized evidence — journal excerpts, restart-policy output, and node state — to the tracking issue. Never include `/etc/audiobook/*.env` contents or other secrets.

## Failure handling

If a unit is still not enabled after apply, regenerate it through the CLI apply flow and inspect the generator output. If the supervisor fails after reboot, use the journal to name the failing pre-start step and fix that step in the automation. If heartbeats do not resume, check the node environment server-side and the Coordinator reachability; do not print credential values into the issue or conversation.
