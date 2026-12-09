-- 1. 用户表
CREATE TABLE users (
    id              VARCHAR(36) PRIMARY KEY,
    username        VARCHAR(64) NOT NULL UNIQUE,
    email           VARCHAR(128) UNIQUE,
    password_hash   VARCHAR(128) NOT NULL,          -- BCrypt
    role            VARCHAR(16) NOT NULL DEFAULT 'USER',   -- USER | ADMIN
    status          VARCHAR(16) NOT NULL DEFAULT 'ACTIVE', -- ACTIVE | DISABLED
    daily_token_limit BIGINT,                       -- NULL 表示不限制
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. 工作区配置表（替代前端直接传任意路径，杜绝路径穿越）
CREATE TABLE workspaces (
    id              VARCHAR(36) PRIMARY KEY,
    user_id         VARCHAR(36) NOT NULL REFERENCES users(id),
    name            VARCHAR(128) NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE workspace_snapshots (
    id VARCHAR(36) PRIMARY KEY,
    workspace_id VARCHAR(36) NOT NULL REFERENCES workspaces(id),
    manifest JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. 模型配置表（管理后台可维护）
CREATE TABLE model_configs (
    model_id        VARCHAR(64) PRIMARY KEY,        -- 如 deepseek-flash
    display_name    VARCHAR(128) NOT NULL,
    context_window  INTEGER NOT NULL,
    default_limit   INTEGER NOT NULL DEFAULT 200000,
    input_price_per_m  NUMERIC(10, 4) NOT NULL DEFAULT 0,   -- 每百万 Token 单价（用于费用估算）
    output_price_per_m NUMERIC(10, 4) NOT NULL DEFAULT 0,
    enabled         BOOLEAN NOT NULL DEFAULT TRUE
);

-- 4. 会话表
CREATE TABLE sessions (
    id               VARCHAR(36) PRIMARY KEY,
    user_id          VARCHAR(36) NOT NULL REFERENCES users(id),
    workspace_id     VARCHAR(36) NOT NULL REFERENCES workspaces(id),
    title            VARCHAR(200) NOT NULL DEFAULT '新会话',
    model_id         VARCHAR(64) REFERENCES model_configs(model_id),
    status           VARCHAR(16) NOT NULL DEFAULT 'ACTIVE', -- ACTIVE | ARCHIVED
    context_snapshot JSONB,                         -- 最近一次上下文占用快照，供前端展示
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. 任务执行表
CREATE TABLE runs (
    id               VARCHAR(36) PRIMARY KEY,
    session_id       VARCHAR(36) NOT NULL REFERENCES sessions(id),
    user_id          VARCHAR(36) NOT NULL REFERENCES users(id),
    kind             VARCHAR(16) NOT NULL DEFAULT 'task',   -- task | compact
    task             TEXT NOT NULL DEFAULT '',
    status           VARCHAR(24) NOT NULL,          -- queued | running | waiting_approval | completed | failed | cancelled | limited | interrupted
    stop_reason      VARCHAR(64),
    model_id         VARCHAR(64) NOT NULL,
    request_key      VARCHAR(128) NOT NULL,
    request_hash     TEXT NOT NULL,                  -- 对规范化的请求参数取摘要
    config_snapshot  JSONB NOT NULL,                 -- 含提交时的模型配置与单价
    sandbox_id       TEXT,                            -- 在首次有副作用的工具调用前登记
    pending_result   JSONB,                          -- 终态回执等待公开事件补齐
    snapshot_id      VARCHAR(36) REFERENCES workspace_snapshots(id),
    export_paths     JSONB NOT NULL DEFAULT '[]',
    artifact_manifest JSONB,
    attempt_id       VARCHAR(36),
    lease_until      TIMESTAMPTZ,
    cancel_requested_at TIMESTAMPTZ,
    worker_id        VARCHAR(64),
    steps            INTEGER NOT NULL DEFAULT 0,
    input_tokens     INTEGER,
    output_tokens    INTEGER,
    cache_hit_tokens INTEGER,
    final_text       TEXT NOT NULL DEFAULT '',
    error_message    TEXT,
    UNIQUE (session_id, request_key),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ
);

-- 6. 工具审批审计表（页面刷新可恢复审批卡片，管理后台可审计）
CREATE TABLE tool_approvals (
    id              VARCHAR(36) PRIMARY KEY,
    run_id          VARCHAR(36) NOT NULL REFERENCES runs(id),
    call_id         VARCHAR(512) NOT NULL,
    step_no         INTEGER NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    tool_name       VARCHAR(64) NOT NULL,
    preview         TEXT NOT NULL,
    status          VARCHAR(16) NOT NULL DEFAULT 'pending', -- pending | approved | denied | timeout | cancelled
    decided_by      VARCHAR(36) REFERENCES users(id),
    decided_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, step_no, call_id)
);

CREATE UNIQUE INDEX one_active_run_per_session ON runs(session_id)
    WHERE status IN ('queued','running','waiting_approval');

CREATE TABLE outbox (
    id VARCHAR(36) PRIMARY KEY,
    run_id VARCHAR(36) NOT NULL REFERENCES runs(id),
    topic TEXT NOT NULL,
    payload JSONB NOT NULL,
    sent_at TIMESTAMPTZ
);

CREATE TABLE run_events (
    run_id VARCHAR(36) NOT NULL REFERENCES runs(id),
    seq BIGINT NOT NULL,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (run_id, seq),
    UNIQUE (run_id, source_id)
);

CREATE INDEX idx_sessions_user ON sessions(user_id, updated_at DESC);
CREATE INDEX idx_runs_session ON runs(session_id, created_at DESC);
CREATE INDEX idx_runs_user_time ON runs(user_id, created_at DESC);
CREATE INDEX idx_runs_status ON runs(status);

INSERT INTO model_configs(model_id, display_name, context_window) VALUES ('deepseek-flash','DeepSeek Flash',1000000);
