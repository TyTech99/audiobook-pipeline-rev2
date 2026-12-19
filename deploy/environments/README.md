# Environment cards and manifests

Each environment has two files in this directory:

- `<alias>.yaml` is the environment manifest. It is the source of truth for
  machines and role bindings.
- `<alias>.md` is the human-readable card. It records access basics, observed
  state, and guardrails. The card is a snapshot, not the topology source.

The alias is the filename stem, such as `5060`, and is the short token people
and agents use. `example.yaml` is a template, not an environment.

## Manifest

```yaml
alias: dev
machines:
  vps:
    repo: /home/ty/projects/audiobook-pipeline-rev2
  "5060":
    repo: /home/ty/projects/audiobook-pipeline-rev2
roles:
  coordinator:
    machine: vps
    state: /etc/audiobook/coordinator.yaml
  node:
    machine: "5060"
    state: /etc/audiobook/node.yaml
storage:
  backend: s3
```

Manifest rules:

- Machine keys are SSH/tailnet aliases. `repo` is the absolute checkout path on
  that machine.
- Role binding keys are supported roles (`coordinator`, `node`). Each binds a
  role to one machine and references the host state file path.
- One machine may hold multiple roles. A standalone host binds both coordinator
  and node to the same machine.
- Moving a role to another machine changes the role binding in the manifest.
  Agent instructions stay the same.
- Manifests contain no secrets. Secrets stay in host env files and are never
  committed here.
- `storage.backend` is `local` or `s3`. A manifest that uses more than one
  machine must use `s3` for shared S3/MinIO storage. A `file://` endpoint is
  invalid across hosts.

Validate and inspect a manifest with:

```bash
python3 -m cli env plan --env <alias>
```

## Resolution

1. If the user names an environment alias, use `<alias>.yaml` and `<alias>.md`.
2. Otherwise use the default alias in `AGENTS.md`, currently `5060`.
3. If either file is missing, stop and ask the user. Do not guess host or role
   details.

## Card contents

Keep each card short and factual. Include:

- alias and role
- host name and address
- SSH alias, user, and key name, plus the non-secret SSH config stanza
- operating system, Python, and Docker versions
- repository checkout paths and the worktree rule
- deployed paths, services, and state files
- code transfer method when the agent host is separate from the target
- guardrails, such as test data isolation and production boundaries

Do not put private keys, passwords, tokens, or env-file contents in a card.
Machine-local SSH configuration and keys stay on each machine.

## Adding an environment

Add `<alias>.yaml` and `<alias>.md` here. The shared skills and `audiobookctl`
read them by alias, so no skill change is needed for a new environment. Update
the default in `AGENTS.md` only if the default changes.
