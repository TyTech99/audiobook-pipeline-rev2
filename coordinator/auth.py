from dataclasses import dataclass

from fastapi import Depends, Request
from psycopg import Connection

from coordinator.errors import ApiError
from coordinator.services.rules import hash_key

# #106: two preseeded principals. The operator key holds every scope; the
# preshared agent key holds only the three agent scopes below. Node keys stay
# on the worker control plane and carry no API scopes.
JOBS_WRITE = "jobs:write"
JOBS_READ = "jobs:read"
ARTIFACTS_READ = "artifacts:read"
ADMIN_ALL = "admin:all"
# #107: pinning and constraint bypass are operator-only. Agent keys never get
# this scope — a customer pin is a targeted-DoS primitive and a bypass burns
# GPU outside configured hours.
PIN_JOBS = "jobs:pin"

ALL_SCOPES = frozenset({JOBS_WRITE, JOBS_READ, ARTIFACTS_READ, ADMIN_ALL, PIN_JOBS})
AGENT_SCOPES = frozenset({JOBS_WRITE, JOBS_READ, ARTIFACTS_READ})
NODE_SCOPES = frozenset()


@dataclass
class Principal:
    name: str
    key_class: str
    node_id: str | None = None
    scopes: frozenset[str] = NODE_SCOPES


def get_conn(request: Request):
    with request.app.state.pool.connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    return token.strip()


def get_principal(request: Request, conn: Connection = Depends(get_conn)) -> Principal:
    token = _bearer(request)
    digest = hash_key(token)
    operator_hashes = request.app.state.operator_hashes
    for operator_hash in operator_hashes:
        if _digest_match(digest, operator_hash):
            return Principal(name="operator", key_class="operator", scopes=ALL_SCOPES)
    for agent_hash in getattr(request.app.state, "agent_hashes", ()):
        if _digest_match(digest, agent_hash):
            return Principal(name="agent", key_class="agent", scopes=AGENT_SCOPES)
    row = conn.execute(
        """
        SELECT node_id
        FROM nodes
        WHERE key_hash = %s
           OR (previous_key_hash = %s AND previous_key_expires_at > now())
        """,
        (digest, digest),
    ).fetchone()
    if row is None:
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    return Principal(
        name=f"node:{row['node_id']}",
        key_class="node",
        node_id=row["node_id"],
        scopes=NODE_SCOPES,
    )


def _digest_match(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(left, right)


def require_scope(scope: str):
    """FastAPI dependency: the resolved principal must carry ``scope``."""

    def _require(principal: Principal = Depends(get_principal)) -> Principal:
        if scope not in principal.scopes:
            # Keep the pre-#106 status for a key that lacks the capability:
            # callers saw 401 on these routes before scopes were introduced.
            raise ApiError(401, "unauthorized", f"missing scope: {scope}")
        return principal

    return _require


def require_operator(principal: Principal = Depends(get_principal)) -> Principal:
    if ADMIN_ALL not in principal.scopes:
        raise ApiError(401, "unauthorized", "operator key required")
    return principal


def require_node_path(node_id: str, principal: Principal = Depends(get_principal)) -> Principal:
    if principal.key_class != "node":
        raise ApiError(401, "unauthorized", "node key required")
    if principal.node_id != node_id:
        raise ApiError(403, "forbidden", "node key does not match this node")
    return principal
