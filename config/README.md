# Config templates

YAML templates seeded into host configuration locations at install time. They contain placeholders only — real values and secrets live in host env files, never in this repository.

- `coordinator.yaml` — Coordinator service, Redis, and storage settings.
- `supervisor.yaml` — node identity and Coordinator connection settings.
- `worker-prep.yaml` — prep worker identity and queue settings.
- `worker-tts.yaml` — TTS worker identity and queue settings.

See the install and update flow in [`../deploy/README.md`](../deploy/README.md) and the environment manifests in [`../deploy/environments/`](../deploy/environments/README.md).
