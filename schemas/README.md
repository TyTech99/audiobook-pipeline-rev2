# Schemas

Machine-readable contract schemas checked in with the code:

- `job.json` — job payload shape.
- `page-ledger.json` — prep page-accounting shape.
- `narrator-script.json` — narrator script shape consumed by convert.

The prose contracts live beside them in [`../docs/reference/`](../docs/reference/README.md). Deployment ships these schemas with the Coordinator image; keep schema and prose in step in the same change.
