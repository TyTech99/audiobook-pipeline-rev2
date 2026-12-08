CREATE TABLE IF NOT EXISTS schema_version (
    version integer PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id text PRIMARY KEY,
    display_name text NOT NULL DEFAULT '',
    state text NOT NULL,
    key_hash text,
    previous_key_hash text,
    previous_key_expires_at timestamptz,
    allowed_queues text[] NOT NULL,
    effective_queues text[] NOT NULL DEFAULT '{}',
    hardware jsonb,
    working_hours jsonb,
    mode text NOT NULL DEFAULT 'production',
    last_heartbeat_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS nodes_key_hash_idx ON nodes (key_hash);
CREATE INDEX IF NOT EXISTS nodes_previous_key_hash_idx ON nodes (previous_key_hash);

CREATE TABLE IF NOT EXISTS probes (
    probe_id uuid PRIMARY KEY,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_type text NOT NULL,
    status text NOT NULL,
    worker_id uuid,
    detail text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workers (
    worker_id uuid PRIMARY KEY,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_type text NOT NULL,
    status text NOT NULL,
    probe boolean NOT NULL DEFAULT false,
    probe_id uuid,
    current_job text,
    last_heartbeat_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id uuid PRIMARY KEY,
    type text NOT NULL,
    status text NOT NULL,
    -- #106: the principal whose key submitted the job ("operator" or "agent").
    owner text,
    -- #107: operator-only routing pin and forward-compatible constraint bypass.
    target_worker text,
    bypass_constraints jsonb,
    input_format text,
    input_url text,
    package_url text,
    output_url text,
    metadata jsonb,
    prep jsonb,
    convert jsonb,
    progress jsonb,
    error text,
    retry_count integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS jobs_status_idx ON jobs (status);
CREATE INDEX IF NOT EXISTS jobs_created_at_idx ON jobs (created_at DESC);

-- #106: one row per uploaded source, attributed to the submitting principal.
CREATE TABLE IF NOT EXISTS uploads (
    id uuid PRIMARY KEY,
    owner text NOT NULL,
    filename text NOT NULL,
    size_bytes bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS uploads_owner_idx ON uploads (owner);

-- Existing deployments predate the owner column; CREATE TABLE IF NOT EXISTS
-- does not alter them, so add it idempotently on every schema apply.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS owner text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS target_worker text;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS bypass_constraints jsonb;
ALTER TABLE nodes ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'production';

-- #125: durable claim binding a job to the node/worker that claimed it.
-- One active claim per job; re-claiming overwrites the row, which is how a
-- reclaimed job rejects the old claimant's token.
CREATE TABLE IF NOT EXISTS job_claims (
    job_id uuid PRIMARY KEY REFERENCES jobs (job_id) ON DELETE CASCADE,
    node_id text NOT NULL REFERENCES nodes (node_id),
    worker_id uuid NOT NULL,
    worker_type text NOT NULL,
    token_hash text NOT NULL,
    attempt integer NOT NULL,
    lease_expires_at timestamptz NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    renewed_at timestamptz
);

CREATE INDEX IF NOT EXISTS job_claims_lease_idx ON job_claims (lease_expires_at);

INSERT INTO schema_version (version) VALUES (1) ON CONFLICT DO NOTHING;
INSERT INTO schema_version (version) VALUES (2) ON CONFLICT DO NOTHING;
