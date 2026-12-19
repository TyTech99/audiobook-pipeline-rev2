# Cross-area tests

End-to-end and cross-component checks that do not belong to a single component's test suite:

- `test_e2e.py` — Coordinator, Redis, and workers through the node claim flow; submits a prep job and asserts `prep_complete` with a valid page ledger. Requires reachable Postgres (`DATABASE_URL`) and Redis.
- `test_package_contract.py` — the book-package contract in [`../package_contract/`](../package_contract/README.md).
- `test_mastering_chain_acx.py` — every recipe's mastering chain declares loudness inside the ACX window.

Component suites live with their code (`coordinator/tests/`, `worker/*/tests/`, `recipe/*/tests/`, `cli/tests/`, `supervisor/tests/`).
