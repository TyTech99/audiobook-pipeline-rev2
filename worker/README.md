# Worker

The Worker installation runs on a node and executes jobs delegated by the Coordinator. Prep work returns a book package; convert work returns audiobooks and their telemetry/helper files.

## Start here

- [`prep/`](prep/README.md) — PDF/EPUB to book package.
- [`tts/`](tts/README.md) — book package to audio, using the voice recipes in [`../recipe/`](../recipe/README.md).
- [`common/`](common/README.md) — shared worker settings, storage helpers, and the LLM client.

## Read first

- Prep: [`../docs/reference/book-package.md`](../docs/reference/book-package.md) and [`../docs/reference/page-ledger.md`](../docs/reference/page-ledger.md).
- Convert: [`../docs/reference/narrator-script.md`](../docs/reference/narrator-script.md), [`../docs/reference/voice-recipe.md`](../docs/reference/voice-recipe.md), and [`../docs/reference/audiobook-package.md`](../docs/reference/audiobook-package.md).
- Only for node-lifecycle or worker-launch tasks: [`../supervisor/`](../supervisor/README.md), [`../docs/explanation/commissioning.md`](../docs/explanation/commissioning.md), and ADR-005.

## Verify

Run the touched component's tests under `prep/tests/`, `tts/tests/`, or `common/tests/`, then smoke-test with the smallest fixture book: a valid package out of prep, or playable audio out of convert.
