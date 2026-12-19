# Worker Common

Shared support for the prep and TTS workers: settings loading (`settings.py`), the OpenAI-compatible LLM client (`llm_client.py`), and storage helpers and backends (`storage.py`, `storage_backend.py`).

Storage backends and credentials are supplied by the installation and environment configuration; no secrets belong in this repository.

## Verify

Run `python3 -m pytest worker/common/tests/` after changes here, then smoke-test the affected worker with its smallest fixture.
