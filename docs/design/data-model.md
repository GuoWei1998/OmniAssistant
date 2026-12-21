# 数据模型与迁移

## 存储和状态归属

| 数据 | 权威写入方 | 存储 |
| --- | --- | --- |
| 用户、项目、Web Session、Run、审批、公开事件 | Java Backend | PostgreSQL |
| 有效模型历史、摘要和恢复标记 | Python SessionWrite | Session 对象及追加 Journal |
| Run 当前步数和累计模型用量 | QueryEngine / QueryLoop | RunContext，结束时形成 RunResult |
| RunView | StateStore reducer | 可重建的进程内状态 |
| 重复投递回执 | Python Worker | 私有卷 Receipt |
| 不可变输入和成功结果文件 | Backend / Worker | snapshots 和 artifacts 卷 |
| 刷新令牌、事件缓存和控制通知 | Auth / Realtime / Worker | Redis |

Web 数据库 Session 与 Python Session 通过会话 ID 对应。Web 使用 UUID 字符串，Worker 归一化后保存日志。CLI 使用本地生成的会话 ID。Python Session.user_id 默认为 local，真实 Web 用户归属由 Backend 验证。

## 表关系

```mermaid
erDiagram
    users ||--o{ workspaces : owns
    users ||--o{ sessions : owns
    users ||--o{ runs : owns
    workspaces ||--o{ workspace_snapshots : stores
    workspaces ||--o{ sessions : groups
    model_configs ||--o{ sessions : selects
    sessions ||--o{ runs : contains
    workspace_snapshots o|--o{ sessions : current
    workspace_snapshots o|--o{ runs : input_or_result
    runs ||--o{ tool_approvals : requests
    runs ||--o{ run_events : records
    runs ||--o{ outbox : dispatches
    users o|--o{ tool_approvals : decides
```

数据库共有九张业务表。另有 Flyway 自动维护的迁移历史表。以下字段按 [V1–V6 迁移](../../backend/src/main/resources/db/migration/) 整理，SQL 是约束与默认值的核对依据。表中“必填”表示 SQL NOT NULL，主键也必填。

### users

Web 账号、权限与额度。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| username | VARCHAR(64) NOT NULL UNIQUE | 登录名，唯一 |
| email | VARCHAR(128) UNIQUE | 可选邮箱，唯一 |
| password_hash | VARCHAR(128) NOT NULL | 密码摘要 |
| role | VARCHAR(16) NOT NULL DEFAULT 'USER' | USER / ADMIN |
| status | VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' | 状态值由应用控制 |
| daily_token_limit | BIGINT | 日用量上限，空值表示不限制 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |
| updated_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 更新时间 |
| token_version | BIGINT NOT NULL DEFAULT 0 | 账号令牌失效版本，V3 加入 |
| auto_approve | BOOLEAN NOT NULL DEFAULT FALSE | 账号级自动审批设置，V6 加入 |

### workspaces

项目及个人默认文件归属。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| user_id | VARCHAR(36) NOT NULL REFERENCES users(id) | 所属用户 |
| name | VARCHAR(128) NOT NULL | 项目名 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |
| archived | BOOLEAN NOT NULL DEFAULT FALSE | 项目归档标记，V2 加入 |
| is_personal | BOOLEAN NOT NULL DEFAULT FALSE | 个人默认 workspace 标记，V4 加入 |

### workspace_snapshots

不可变文件清单。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| workspace_id | VARCHAR(36) NOT NULL REFERENCES workspaces(id) | 所属项目或个人 workspace |
| manifest | JSONB NOT NULL | 路径、大小和完整指纹清单 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |

### model_configs

可选模型与运行配置。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| model_id | VARCHAR(64) PRIMARY KEY | 模型标识 |
| display_name | VARCHAR(128) NOT NULL | 界面名称 |
| context_window | INTEGER NOT NULL | 模型窗口 |
| default_limit | INTEGER NOT NULL DEFAULT 200000 | 默认输入上下文配置 |
| input_price_per_m | NUMERIC(10, 4) NOT NULL DEFAULT 0 | 每百万输入 token 单价 |
| output_price_per_m | NUMERIC(10, 4) NOT NULL DEFAULT 0 | 每百万输出 token 单价 |
| enabled | BOOLEAN NOT NULL DEFAULT TRUE | 是否可选 |

### sessions

对话元数据与当前文件版本。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| user_id | VARCHAR(36) NOT NULL REFERENCES users(id) | 所属用户 |
| workspace_id | VARCHAR(36) NOT NULL REFERENCES workspaces(id) | 所属项目或个人 workspace |
| title | VARCHAR(200) NOT NULL DEFAULT '新会话' | 对话标题 |
| model_id | VARCHAR(64) REFERENCES model_configs(model_id) | 模型标识 |
| status | VARCHAR(16) NOT NULL DEFAULT 'ACTIVE' | 状态值由应用控制 |
| context_snapshot | JSONB | 最近一次 Run 的上下文报告 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |
| updated_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 更新时间 |
| current_snapshot_id | VARCHAR(36) REFERENCES workspace_snapshots(id) | 会话最近成功文件版本，V5 加入 |

### runs

一次问题或压缩的执行事实。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| session_id | VARCHAR(36) NOT NULL REFERENCES sessions(id) | 所属会话 |
| user_id | VARCHAR(36) NOT NULL REFERENCES users(id) | 所属用户 |
| kind | VARCHAR(16) NOT NULL DEFAULT 'task' | task / compact |
| task | TEXT NOT NULL DEFAULT '' | 用户任务或压缩 focus |
| status | VARCHAR(24) NOT NULL | 状态值由应用控制 |
| stop_reason | VARCHAR(64) | 终止原因 |
| model_id | VARCHAR(64) NOT NULL | 模型标识 |
| request_key | VARCHAR(128) NOT NULL | 提交幂等键 |
| request_hash | TEXT NOT NULL | 规范化请求摘要 |
| config_snapshot | JSONB NOT NULL | 提交时模型配置与价格 |
| sandbox_id | TEXT | 执行沙箱标识 |
| pending_result | JSONB | 等事件补齐的结果 |
| snapshot_id | VARCHAR(36) REFERENCES workspace_snapshots(id) | 本轮固定输入快照 |
| export_paths | JSONB NOT NULL DEFAULT '[]' | 显式导出路径 |
| artifact_manifest | JSONB | 产物路径与 artifact ID 清单 |
| attempt_id | VARCHAR(36) | 执行认领身份 |
| lease_until | TIMESTAMPTZ | 执行权到期时间 |
| cancel_requested_at | TIMESTAMPTZ | 取消请求时间 |
| worker_id | VARCHAR(64) | 认领 Worker |
| steps | INTEGER NOT NULL DEFAULT 0 | 已执行步数 |
| input_tokens | INTEGER | 模型输入用量 |
| output_tokens | INTEGER | 模型输出用量 |
| cache_hit_tokens | INTEGER | 命中缓存的输入用量 |
| final_text | TEXT NOT NULL DEFAULT '' | 最终答复 |
| error_message | TEXT | 运行错误 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |
| started_at | TIMESTAMPTZ | 开始时间 |
| finished_at | TIMESTAMPTZ | 结算时间 |
| result_snapshot_id | VARCHAR(36) REFERENCES workspace_snapshots(id) | 本轮结果文件版本，V5 加入 |

### tool_approvals

工具审批与审计。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| run_id | VARCHAR(36) NOT NULL REFERENCES runs(id) | 关联 Run |
| call_id | VARCHAR(512) NOT NULL | 模型工具调用 ID |
| step_no | INTEGER NOT NULL | 审批所属 Step |
| expires_at | TIMESTAMPTZ NOT NULL | 审批期限 |
| tool_name | VARCHAR(64) NOT NULL | 工具名称 |
| preview | TEXT NOT NULL | 审批预览 |
| status | VARCHAR(16) NOT NULL DEFAULT 'pending' | 状态值由应用控制 |
| decided_by | VARCHAR(36) REFERENCES users(id) | 作出决定的用户 |
| decided_at | TIMESTAMPTZ | 决定时间 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT NOW() | 创建时间 |

### outbox

事务内待派发消息。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| id | VARCHAR(36) PRIMARY KEY | 记录主键 |
| run_id | VARCHAR(36) NOT NULL REFERENCES runs(id) | 关联 Run |
| topic | TEXT NOT NULL | 目标队列 |
| payload | JSONB NOT NULL | JSON 消息或事件数据 |
| sent_at | TIMESTAMPTZ | 确认投递时间 |

### run_events

可重放的公开执行记录。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| run_id | VARCHAR(36) NOT NULL REFERENCES runs(id) | 关联 Run |
| seq | BIGINT NOT NULL | Run 内公开事件序号 |
| source_id | TEXT NOT NULL | 事件去重标识 |
| kind | TEXT NOT NULL | task / compact |
| payload | JSONB NOT NULL | JSON 消息或事件数据 |

## 约束和索引

除主键和上表中的单字段唯一约束外，还有以下规则。

| 定义 | 约束意图 |
| --- | --- |
| runs UNIQUE(session_id, request_key) | 同一会话请求键去重 |
| one_active_run_per_session 部分唯一索引 | queued/running/waiting_approval 每会话至多一条 |
| tool_approvals UNIQUE(run_id, step_no, call_id) | 同批工具审批去重 |
| run_events PRIMARY KEY(run_id, seq) | 一个 Run 的公开事件连续定位 |
| run_events UNIQUE(run_id, source_id) | 重复 Worker 或后端事件去重 |
| workspaces_personal_owner 部分唯一索引 | 每个用户一个未归档个人 workspace |
| idx_sessions_user | 用户会话按更新时间查询 |
| idx_runs_session、idx_runs_user_time、idx_runs_status | 会话历史、用户用量和活动状态查询 |

sessions.model_id 有外键。runs.model_id 保存字符串及配置快照，SQL 未定义对 model_configs 的外键。runs.user_id 与 sessions.user_id 的一致性由提交服务维护。删除未使用 ON DELETE CASCADE，归档是当前主要业务操作。

## 一次编辑改哪些记录

上传 sample.txt 生成 workspace_snapshots，磁盘写 snapshots/<id>/sample.txt。首次提交写 sessions、runs、outbox 和 user.message 事件。claim 修改 runs 的 attempt、租约和开始时间。

写入审批在 tool_approvals 新增记录，Run 暂变 waiting_approval。批准记录 decided_by/decided_at，Run 恢复 running。Worker 公开事件持续写 run_events。

成功导出后，Worker 将文件放到 artifacts/<run_id>/sample.txt。Backend 生成新的 workspace_snapshots，将 runs.result_snapshot_id 和 sessions.current_snapshot_id 指向该版本，并记录终态和上下文报告。下一轮从这个快照读文件，旧 Run 的下载内容仍独立保存。

## 文件记录

| 路径 | 内容与生命周期 |
| --- | --- |
| CLI 工作区 .omniassistant/sessions/<session_id>.jsonl | 模型有效历史的追加转换 |
| CLI 工作区 .omniassistant/runs/<run_id>/events.jsonl | 私有模型与工具执行 Trace |
| CLI 工作区 .omniassistant/runs/<run_id>/exports/ | 沙箱显式导出文件 |
| Worker /data/private/sessions/<session_id>.jsonl | Web 对话的 Python Journal |
| Worker /data/private/runs/<run_id>/ | events.jsonl、owner.lock、sandbox.json、receipt.json 和临时导出 |
| /data/snapshots/<snapshot_id>/ | 不可变文件内容，Backend 与 Worker 共享 |
| /data/artifacts/<run_id>/ | 每轮可下载的产物内容 |

Journal schema_version=1，type 可为 started、messages、prune、compact、finished。started 固定模型并追加问题；messages 追加完整模型/工具批次；prune 记录替换项；compact 记录被替换前缀长度和摘要；finished 记录最后用量。摘要原文和旧输出仍可在之前的日志记录里恢复。

Receipt 为 {"schema_version":1,"attempt_id":"...","result":{...}}，先写临时文件、fsync、原子替换并同步目录。它承担结果重发。sandbox.json 保存已知沙箱标识，失联时用于清理。owner.lock 和会话 flock 分别限制同 Run 及同 Session 的并发写入。

## Redis

| Key / Channel | 用途与时效 |
| --- | --- |
| auth:attempts:<用户名> | 登录限速，一分钟 |
| auth:refresh:<随机刷新令牌> | 用户 ID 与 token_version，7 天，刷新时消费 |
| run:events:<run_id> | Redis Stream 事件缓存，24 小时 |
| run:ctrl:<run_id> | 审批和取消控制通知，丢失后仍可查询 Backend |
| workers:online | 心跳时间的有序集合，按最近 30 秒统计在线 Worker |

Redis 缓存恢复以 PostgreSQL 为准，刷新令牌丢失需要重新登录。

## 迁移与回退

Flyway 启动时按 V1–V6 顺序升级数据库。V2 加项目归档，V3 加 token_version 和额外禁用模型，V4 加个人 workspace，V5 加会话/结果快照并从历史成功输入补初值，V6 加自动审批。V5 初值来自历史输入快照，升级后应核对实际产物与会话文件。

旧 Python 数据由 [migrate_runtime.py](../../deploy/migrate_runtime.py)离线转换。停止任务入口并排空活动执行后，把包含 sessions/ 与 runs/ 的根目录复制到新目标；源目录保留。脚本给旧 Journal/Receipt 加版本 1，校验转换，并保留不完整日志尾以供常规恢复。

目标目录必须全新且在源目录外。确认备份、权限、挂载路径和升级结果后，再启动匹配版本。回退需同时恢复代码、数据库及文件卷对应快照，并核对切换后实际发生的副作用。

当前没有自动数据库降级脚本或全局文件回收策略。新数据迁移方案必须另行评审，不能只回退代码。
