# Reboot drill for #146 — PENDING APPROVAL

Status: **not executed**. The drill reboots live hosts; it runs only on the
operator's explicit go-ahead. This document is the exact procedure plus the
read-only baseline gathered on 2026-12-08 while preparing it.

## What the branch already proves (tests, no hosts touched)

| #146 requirement | Proof |
|---|---|
| Generated units are enableable | `cli/tests/test_flows.py` — coordinator + node units carry `[Install]` / `WantedBy=multi-user.target` and `After=/Requires=docker.service` |
| Install actually enables at boot | `cli/tests/test_realhost_units.py` — `RealHost.install_unit` = write → `daemon-reload` → `enable --now` (idempotent when already enabled) |
| Compose services survive daemon restarts | `cli/tests/test_flows.py` — installed compose carries `restart: unless-stopped` for redis/postgres/coordinator |
| JIT workers survive crashes/reboots | `supervisor/tests/test_docker_probe_runner.py` — `start_worker` sets `restart_policy: {"Name": "unless-stopped"}` |

## What remains unproven until the drill

1. **Cold-boot ExecStartPre** — the node unit's pre-chain (record-hardware →
   supervisor image build → build-images → `docker rm -f`) completing after a
   real power cycle.
2. **Post-reboot register/heartbeat** — the supervisor container coming back
   and the node re-registering (`supervisor/loop.py` calls
   `client.register()` at loop start, then heartbeats every 30 s by default).

## Read-only baseline (2026-12-08, pre-drill)

Coordinator host (192.168.1.201):

- `audiobook-coordinator.service`: **enabled + active** (unit hand-written
  2026-12-03, already carries `[Install]`).
- Containers `coordinator-coordinator-1`, `coordinator-postgres-1`,
  `coordinator-redis-1`: restart policy **unless-stopped**; live compose file
  carries the three `restart: unless-stopped` lines.
- Node `ubu-5060`: state **commissioned**, `last_heartbeat_at` fresh
  (seconds old at check time).

Node host `ubu-5060` (192.168.1.202):

- `audiobook-supervisor.service`: **`static`** — the unit file (2026-12-03,
  pre-fix generator) has **no `[Install]` section**, so it cannot be enabled
  and will **not** come back after a reboot. This is the live instance of
  the QA gap; the branch's generator fixes it.
- `audiobook-supervisor` container: Up, restart policy `no` (see observation
  below).

## Drill procedure

### Phase 0 — approval (gate)

1. Operator explicitly approves the reboot window. Nothing below runs
   without it.

### Phase 1 — deploy the fix to the hosts (host change, inside the approval)

2. Coordinator host: `audiobookctl coordinator apply --state <state.yaml> --force`
   (rewrites the unit from the fixed generator; `install_unit` does
   `daemon-reload` + `enable --now`).
3. Node host: `audiobookctl node apply --state <state.yaml> --force`.
   Brief supervisor downtime during the restart; in-flight jobs are reaped
   and requeued by the coordinator.
4. Verify enablement before rebooting anything:
   - coordinator: `systemctl is-enabled audiobook-coordinator` → `enabled`
   - node: `systemctl is-enabled audiobook-supervisor` → `enabled`
     (today it reports `static`; this flipping to `enabled` is the first
     observable proof of the fix)

### Phase 2 — pre-reboot snapshot (read-only)

5. Record on both hosts: `systemctl is-active <unit>`, `docker ps`,
   `docker inspect <c> --format '{{.HostConfig.RestartPolicy.Name}}'` for
   each container, and the node row
   (`select node_id, state, last_heartbeat_at from nodes;` via
   `docker exec coordinator-postgres-1 psql ...`, or
   `GET /api/v1/nodes` with the operator key).

### Phase 3 — reboot (the gated step)

6. Reboot the **node host first**, verify, then the coordinator host —
   sequential keeps the blast radius small. `sudo reboot`, wait for SSH.

### Phase 4 — post-reboot verification (read-only)

7. Coordinator host:
   - `systemctl is-active audiobook-coordinator` → `active (exited)`
     (Type=oneshot + RemainAfterExit).
   - `journalctl -u audiobook-coordinator -b --no-pager | head -40` →
     compose-up ran after docker.service, no ordering errors.
   - `docker ps` → coordinator/postgres/redis Up.
8. Node host:
   - `systemctl is-enabled audiobook-supervisor` → `enabled`;
     `is-active` → `active`.
   - `journalctl -u audiobook-supervisor -b --no-pager` → the **full
     ExecStartPre chain completed** (record-hardware.sh output, supervisor
     image build, build-images.sh, `docker rm -f`), then ExecStart's
     `docker run`. This is proof #1 above.
9. Within ~60 s of the supervisor starting:
   - `GET /api/v1/nodes` (operator key) → `ubu-5060` state `commissioned`.
   - `last_heartbeat_at` advancing (interval 30 s default). This is proof
     #2 above.
10. If a queue has depth: JIT workers appear in `docker ps` with
    `docker inspect <worker> --format '{{.HostConfig.RestartPolicy.Name}}'`
    → `unless-stopped`.
11. Attach evidence (journalctl excerpts, inspect output, node JSON) to
    issue #146. Issue-board writes follow the issue SOP (ty approval).

### Failure handling

- Unit still not enabled after Phase 1 → host kept the old unit file;
  re-run `apply --force` and check generator output.
- Supervisor failed after reboot → `journalctl -u audiobook-supervisor -b`
  names the failing ExecStartPre step; fix that step, never skip the chain.
- Heartbeat not resuming → check `/etc/audiobook/node.env`
  (coordinator URL / API key); curl the register endpoint manually.

### Rollback

No destructive steps: unit files are regenerated by `apply`, and the reboot
is the only disruptive action — the stack is designed to come back on its
own, which is exactly what the drill proves.

## Observation (out of scope, follow-up candidate)

The supervisor container runs with docker restart policy `no` and the node
unit has no `Restart=` directive, so a supervisor **crash** (as opposed to a
reboot) leaves the unit down until manual intervention. #146 is about reboot
tolerance, so this is untouched here; worth a separate issue.