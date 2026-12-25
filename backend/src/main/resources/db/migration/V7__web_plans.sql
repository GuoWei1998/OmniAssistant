ALTER TABLE runs ADD COLUMN mode VARCHAR(16) NOT NULL DEFAULT 'execute' CHECK (mode IN ('execute','plan'));
ALTER TABLE runs ADD COLUMN confirmed_plan JSONB;
ALTER TABLE runs ADD COLUMN input_base_snapshot_id VARCHAR(36) REFERENCES workspace_snapshots(id);

-- Public projection and user decisions. Runtime read evidence stays in the private Journal.
CREATE TABLE session_plans (
    session_id VARCHAR(36) NOT NULL REFERENCES sessions(id),
    plan_id VARCHAR(128) NOT NULL,
    version INTEGER NOT NULL CHECK (version>0),
    source_run_id VARCHAR(36) NOT NULL REFERENCES runs(id),
    text TEXT NOT NULL,
    status VARCHAR(16) NOT NULL CHECK (status IN ('pending','approved','rejected','invalidated')),
    reason TEXT,
    execution_run_id VARCHAR(36) REFERENCES runs(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id,plan_id,version)
);
CREATE INDEX idx_session_plans_latest ON session_plans(session_id,created_at DESC,version DESC);
CREATE UNIQUE INDEX session_plan_execution ON session_plans(execution_run_id) WHERE execution_run_id IS NOT NULL;
