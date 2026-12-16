-- Memory Service governance schema (M1 + M3 projection jobs).
-- Single writer only; applied with PRAGMA journal_mode=WAL, synchronous=FULL,
-- foreign_keys=ON.  All tables are additive/forward-compatible.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS scopes (
    tenant_id     TEXT NOT NULL,
    scope_id      TEXT NOT NULL,
    scope_type    TEXT NOT NULL CHECK (scope_type IN ('global', 'project', 'personal')),
    display_name  TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (tenant_id, scope_id)
);

CREATE TABLE IF NOT EXISTS memories (
    memory_id          TEXT PRIMARY KEY,
    tenant_id          TEXT NOT NULL,
    scope_id           TEXT NOT NULL,
    key                TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    current_revision   INTEGER,
    current_category   TEXT,
    projection_status  TEXT NOT NULL DEFAULT 'active'
                       CHECK (projection_status IN ('active', 'conflict', 'revoked', 'deleted', 'empty')),
    projection_version INTEGER NOT NULL DEFAULT 1,
    deleted_at         TEXT,
    FOREIGN KEY (tenant_id, scope_id) REFERENCES scopes (tenant_id, scope_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_memories_identity ON memories (tenant_id, scope_id, key);

CREATE TABLE IF NOT EXISTS revisions (
    memory_id    TEXT NOT NULL,
    revision     INTEGER NOT NULL,
    text         TEXT NOT NULL,
    category     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'revoked', 'deleted')),
    visibility   TEXT NOT NULL CHECK (visibility IN ('public', 'private')),
    valid_from   TEXT NOT NULL,
    valid_to     TEXT,
    recorded_at  TEXT NOT NULL,
    event_time   TEXT,
    supersedes   INTEGER,
    content_hash TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    created_by   TEXT NOT NULL,
    legacy_metadata_json TEXT,
    PRIMARY KEY (memory_id, revision),
    FOREIGN KEY (memory_id) REFERENCES memories (memory_id),
    UNIQUE (memory_id, supersedes)
);

-- A source belongs to one revision; a revision may carry several sources, and
-- the same logical source id may back several revisions (hence the composite key).
CREATE TABLE IF NOT EXISTS sources (
    source_id       TEXT NOT NULL,
    memory_id       TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    source_type     TEXT NOT NULL,
    origin_event_id TEXT,
    locator         TEXT,
    content_hash    TEXT,
    captured_at     TEXT,
    trust           TEXT,
    sensitivity     TEXT,
    PRIMARY KEY (memory_id, revision, source_id),
    FOREIGN KEY (memory_id, revision) REFERENCES revisions (memory_id, revision)
);

CREATE TABLE IF NOT EXISTS claims (
    claim_id   TEXT PRIMARY KEY,
    memory_id  TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    subject    TEXT,
    predicate  TEXT,
    value_text TEXT,
    value_json TEXT,
    category   TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0 CHECK (confidence >= 0.0 AND confidence <= 1.0),
    extractor  TEXT NOT NULL DEFAULT 'manual',
    FOREIGN KEY (memory_id, revision) REFERENCES revisions (memory_id, revision)
);

CREATE TABLE IF NOT EXISTS conflicts (
    conflict_id     TEXT PRIMARY KEY,
    tenant_id       TEXT NOT NULL,
    scope_id        TEXT NOT NULL,
    key             TEXT NOT NULL,
    detected_at     TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('open', 'resolved', 'dismissed')),
    resolution      TEXT,
    winner_revision INTEGER,
    resolved_at     TEXT,
    resolved_by     TEXT
);
CREATE INDEX IF NOT EXISTS ix_conflicts_key ON conflicts (tenant_id, scope_id, key, status);

CREATE TABLE IF NOT EXISTS conflict_claims (
    conflict_id TEXT NOT NULL,
    memory_id   TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    claim_id    TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT 'candidate',
    UNIQUE (conflict_id, memory_id, revision, claim_id),
    FOREIGN KEY (conflict_id) REFERENCES conflicts (conflict_id),
    FOREIGN KEY (memory_id, revision) REFERENCES revisions (memory_id, revision)
);

CREATE TABLE IF NOT EXISTS outbox (
    event_id         TEXT PRIMARY KEY,
    event_type       TEXT NOT NULL,
    aggregate_type   TEXT NOT NULL,
    aggregate_id     TEXT NOT NULL,
    aggregate_version INTEGER NOT NULL,
    payload_json     TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    available_at     TEXT NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    locked_by        TEXT,
    locked_at        TEXT,
    done_at          TEXT
);
CREATE INDEX IF NOT EXISTS ix_outbox_pending ON outbox (done_at, available_at);

CREATE TABLE IF NOT EXISTS delivery (
    event_id   TEXT NOT NULL,
    consumer   TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('pending', 'done', 'failed', 'dead_letter')),
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (event_id, consumer),
    FOREIGN KEY (event_id) REFERENCES outbox (event_id)
);

CREATE TABLE IF NOT EXISTS projection_map (
    memory_id          TEXT NOT NULL,
    revision           INTEGER NOT NULL,
    engine             TEXT NOT NULL,
    target_id          TEXT NOT NULL DEFAULT 'hindsight-primary',
    bank               TEXT,
    document_id        TEXT,
    status             TEXT NOT NULL CHECK (status IN ('pending', 'indexed', 'deleted', 'failed', 'skipped')),
    projection_version INTEGER NOT NULL,
    indexed_at         TEXT,
    last_error         TEXT,
    PRIMARY KEY (memory_id, revision, engine, target_id),
    FOREIGN KEY (memory_id, revision) REFERENCES revisions (memory_id, revision)
);
CREATE INDEX IF NOT EXISTS ix_projection_status ON projection_map (status);
CREATE INDEX IF NOT EXISTS ix_projection_target ON projection_map (target_id, status);

CREATE TABLE IF NOT EXISTS idempotency (
    tenant_id       TEXT NOT NULL,
    key             TEXT NOT NULL,
    operation       TEXT NOT NULL,
    request_hash    TEXT NOT NULL,
    state           TEXT NOT NULL CHECK (state IN ('in_progress', 'committed', 'failed')),
    response_status INTEGER,
    response_json   TEXT,
    resource_type   TEXT,
    resource_id     TEXT,
    revision        INTEGER,
    request_id      TEXT,
    attempts        INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    completed_at    TEXT,
    PRIMARY KEY (tenant_id, key)
);

CREATE TABLE IF NOT EXISTS audit (
    audit_id        TEXT PRIMARY KEY,
    actor           TEXT NOT NULL,
    action          TEXT NOT NULL,
    resource_type   TEXT NOT NULL,
    resource_id     TEXT NOT NULL,
    revision        INTEGER,
    request_id      TEXT,
    idempotency_key TEXT,
    before_hash     TEXT,
    after_hash      TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_resource ON audit (resource_type, resource_id);

CREATE TABLE IF NOT EXISTS deletions (
    memory_id  TEXT PRIMARY KEY,
    tenant_id  TEXT NOT NULL,
    scope_id   TEXT NOT NULL,
    key        TEXT NOT NULL,
    deleted_at TEXT NOT NULL,
    reason     TEXT,
    request_id TEXT
);

-- M3: engine targets, generations and durable projection jobs.  Only the
-- Memory Service process writes these tables; Workers claim and report jobs
-- through the internal HTTP protocol (M0.7).
CREATE TABLE IF NOT EXISTS engine_targets (
    target_id  TEXT PRIMARY KEY,
    engine     TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',
    release_id TEXT,
    role       TEXT NOT NULL DEFAULT 'primary',
    storage_id TEXT,
    endpoint_id TEXT,
    data_policy_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS projection_jobs (
    job_id             TEXT PRIMARY KEY,
    event_id           TEXT NOT NULL,
    source_event_id    TEXT,
    target_id          TEXT NOT NULL,
    generation         INTEGER NOT NULL,
    operation          TEXT NOT NULL CHECK (operation IN ('index_revision', 'delete_document')),
    memory_id          TEXT NOT NULL,
    revision           INTEGER,
    projection_version INTEGER NOT NULL,
    bank               TEXT NOT NULL,
    document_id        TEXT,
    text               TEXT NOT NULL DEFAULT '',
    metadata_json      TEXT NOT NULL DEFAULT '{}',
    status             TEXT NOT NULL CHECK (status IN ('pending', 'in_flight', 'indexed', 'deleted', 'failed', 'dead_letter', 'cancelled')),
    attempt            INTEGER NOT NULL DEFAULT 0,
    max_attempts       INTEGER NOT NULL DEFAULT 10,
    worker_id          TEXT,
    lease_id           TEXT,
    lease_until        REAL,
    available_at       REAL NOT NULL,
    last_error         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    done_at            TEXT
);
CREATE INDEX IF NOT EXISTS ix_projection_jobs_claim
    ON projection_jobs (target_id, generation, status, available_at);
CREATE INDEX IF NOT EXISTS ix_projection_jobs_memory
    ON projection_jobs (memory_id, revision, status);
CREATE INDEX IF NOT EXISTS ix_projection_jobs_event
    ON projection_jobs (event_id, target_id);

CREATE TABLE IF NOT EXISTS worker_heartbeats (
    worker_id         TEXT NOT NULL,
    target_id         TEXT NOT NULL,
    generation        INTEGER NOT NULL,
    in_flight         INTEGER NOT NULL DEFAULT 0,
    oldest_job_age_ms REAL NOT NULL DEFAULT 0,
    last_seen         REAL NOT NULL,
    PRIMARY KEY (worker_id, target_id)
);


-- M4: version manifests, independent engine targets/routes, watermarks,
-- persistent upgrade runs and a short-lived upgrade/publish lease.  These are
-- local governance tables only; no release manifest may contain credentials,
-- real filesystem paths or memory text.
CREATE TABLE IF NOT EXISTS release_manifests (
    release_id        TEXT PRIMARY KEY,
    engine            TEXT NOT NULL,
    upstream_version  TEXT NOT NULL,
    upstream_commit   TEXT NOT NULL,
    artifact_sha256   TEXT NOT NULL,
    manifest_json     TEXT NOT NULL,
    manifest_sha256   TEXT NOT NULL,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS engine_routing (
    route_key        TEXT PRIMARY KEY,
    tenant_id        TEXT,
    scope_id         TEXT,
    active_target_id TEXT NOT NULL,
    epoch            INTEGER NOT NULL DEFAULT 0,
    release_id       TEXT,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS target_watermarks (
    target_id          TEXT PRIMARY KEY,
    baseline_seq       INTEGER NOT NULL DEFAULT 0,
    baseline_complete  INTEGER NOT NULL DEFAULT 1,
    rebuild_generation INTEGER,
    head_seq           INTEGER NOT NULL DEFAULT 0,
    applied_seq        INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upgrade_runs (
    upgrade_id          TEXT PRIMARY KEY,
    release_id          TEXT NOT NULL,
    baseline_target_id  TEXT NOT NULL,
    candidate_target_id TEXT NOT NULL,
    state               TEXT NOT NULL,
    detail_json         TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS upgrade_leases (
    lock_name  TEXT PRIMARY KEY,
    holder     TEXT NOT NULL,
    lease_id   TEXT NOT NULL,
    expires_at REAL NOT NULL,
    updated_at TEXT NOT NULL
);
