"""Regenerate docs/reference/openapi.json from the live FastAPI app (#126, D6).

Run from the repo root with the dev venv:

    .venv/bin/python docs/reference/generate_openapi.py

The OpenAPI document is settings-independent (the app factory injects no
metadata into FastAPI()), so placeholder settings are fine — nothing connects
at app-build time. The coordinator test suite asserts that
docs/reference/openapi.json matches the live app
(coordinator/tests/test_api_reference.py); re-run this script after any route
or model change and commit the artifact.
"""

import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from coordinator.config import Settings  # noqa: E402
from coordinator.main import create_app  # noqa: E402


def _settings() -> Settings:
    return Settings(
        coordinator_id="reference-generation",
        operator_api_keys=["reference-generation"],
        postgres_dsn="postgresql://localhost/unused",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password=os.environ.get("REDIS_PASSWORD", ""),
        redis_db=0,
        s3_endpoint="",
    )


def main() -> None:
    doc = create_app(_settings()).openapi()
    out = REPO_ROOT / "docs" / "api" / "openapi.json"
    out.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"wrote {out} ({len(doc.get('paths', {}))} paths)")


if __name__ == "__main__":
    main()