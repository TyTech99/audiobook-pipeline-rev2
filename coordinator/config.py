from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda match: os.environ.get(match.group(1), ""), value)
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item) for key, item in value.items()}
    return value


@dataclass
class Settings:
    coordinator_id: str
    operator_api_keys: list[str]
    postgres_dsn: str
    redis_host: str
    redis_port: int
    redis_password: str
    redis_db: int
    s3_endpoint: str
    s3_bucket: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    heartbeat_timeout_seconds: int = 120
    probe_timeout_seconds: int = 90
    drain_grace_seconds: int = 3600
    # #125: how long a claim lease stays valid without renewal.
    claim_lease_seconds: int = 120
    raw: dict = field(default_factory=dict)
    # #106: preshared agent key(s), kept separate from the operator keys.
    agent_api_keys: list[str] = field(default_factory=list)
    # #106 upload hardening: request-size cap and source-format allowlist.
    # Dev/test defaults; both are operator-configurable in config/*.yaml.
    max_upload_bytes: int = 50 * 1024 * 1024
    upload_allowed_formats: tuple[str, ...] = (".pdf", ".epub")

    def redis_url(self) -> str:
        password = self.redis_password
        auth = f":{password}@" if password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/{self.redis_db}"


def load_settings(path: str | Path) -> Settings:
    data = expand_env(yaml.safe_load(Path(path).read_text()))
    server = data.get("server") or {}
    redis_cfg = data.get("redis") or {}
    postgres = data.get("postgres") or {}
    s3 = data.get("s3") or {}
    auth = data.get("auth") or {}
    worker = data.get("worker") or {}
    job_cfg = data.get("job") or {}
    upload_cfg = data.get("upload") or {}
    keys = [key for key in auth.get("operator_api_keys") or [] if key]
    if not keys:
        raise SystemExit("coordinator config has no operator API key")
    coordinator_id = (data.get("coordinator_id") or "").strip()
    if not coordinator_id:
        raise SystemExit("coordinator config has no coordinator_id")
    user = postgres.get("user") or ""
    password = postgres.get("password") or ""
    host = postgres.get("host") or "127.0.0.1"
    port = int(postgres.get("port") or 5432)
    database = postgres.get("database") or "audiobook"
    auth_part = f"{user}:{password}@" if user else ""
    dsn = f"postgresql://{auth_part}{host}:{port}/{database}"
    max_upload_bytes = int(upload_cfg.get("max_upload_bytes") or 50 * 1024 * 1024)
    formats = (
        upload_cfg.get("allowed_formats")
        or upload_cfg.get("upload_allowed_formats")
        or [".pdf", ".epub"]
    )
    allowed_formats = []
    for fmt in formats:
        value = str(fmt).strip().lower()
        if not value.startswith("."):
            value = "." + value
        allowed_formats.append(value)
    return Settings(
        coordinator_id=coordinator_id,
        operator_api_keys=keys,
        agent_api_keys=[key for key in (auth.get("agent_api_keys") or []) if key],
        postgres_dsn=dsn,
        redis_host=str(redis_cfg.get("host") or "127.0.0.1"),
        redis_port=int(redis_cfg.get("port") or 6379),
        redis_password=str(redis_cfg.get("password") or ""),
        redis_db=int(redis_cfg.get("db") or 0),
        s3_endpoint=str(s3.get("endpoint") or ""),
        s3_bucket=str(s3.get("bucket") or ""),
        s3_access_key=str(s3.get("access_key") or ""),
        s3_secret_key=str(s3.get("secret_key") or ""),
        s3_region=str(s3.get("region") or "us-east-1"),
        host=str(server.get("host") or "0.0.0.0"),
        port=int(server.get("port") or 8000),
        log_level=str((data.get("logging") or {}).get("level") or "INFO"),
        heartbeat_timeout_seconds=int(worker.get("heartbeat_timeout_seconds") or 120),
        probe_timeout_seconds=int(worker.get("probe_timeout_seconds") or 90),
        claim_lease_seconds=int(job_cfg.get("claim_lease_seconds") or 120),
        max_upload_bytes=max_upload_bytes,
        upload_allowed_formats=tuple(allowed_formats),
        raw=data,
    )
