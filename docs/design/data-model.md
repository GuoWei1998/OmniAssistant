# 数据模型与迁移

## 存储和状态归属

| 数据 | 权威写入方 | 存储 |
| --- | --- | --- |
| 用户、项目、Web Session、Run、审批、公开事件 | Java Backend | PostgreSQL |
| 计划版本、读取依赖、确认状态及执行 Run 关联 | PlanService，经 SessionWrite 单写提交 | Session.plans 视图及同一 Journal 的 plan 记录；CLI／Runtime 使用；Worker 保留历史日志兼容 |
| 历史 Web 计划投影及决定 | Backend | PostgreSQL session_plans；不含私有读取证据 |
| 有效模型历史、摘要和恢复标记 | Python SessionWrite | Session 对象及追加 Journal |
| Run 当前步数和累计模型用量 | QueryEngine / QueryLoop | RunContext，结束时形成 RunResult |
| RunView | StateStore reducer | 可重建的进程内状态 |
| 重复投递回执 | Python Worker | 私有卷 Receipt |
| 输入及成功结算后的文件快照 | Backend 写入，Worker 读取 | snapshots 文件存储卷 |
| 每次任务导出的可下载文件 | Worker 写入，Backend 读取并提供下载 | artifacts 文件存储卷 |
| 刷新令牌、事件缓存和控制通知 | Auth / Realtime / Worker | Redis |

Web 数据库 Session 与 Python Session 通过会话 ID 对应。Web 使用 UUID 字符串，Worker 归一化后保存日志。CLI 使用本地生成的会话 ID。CLI 的 Python Session.user_id 默认为 local；Web Worker 从认领结果注入真实用户 ID，Web 资源访问仍由 Backend 验证。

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
    sessions ||--o{ session_plans : plans
    runs ||--o{ session_plans : generates_or_executes
    workspace_snapshots o|--o{ sessions : current
    workspace_snapshots o|--o{ runs : input_or_result
    runs ||--o{ tool_approvals : requests
    runs ||--o{ run_events : records
    runs ||--o{ outbox : dispatches
    users o|--o{ tool_approvals : decides
```

数据库共有十张业务表。另有 Flyway 自动维护的迁移历史表。以下字段按 [V1–V7 迁移](../../backend/src/main/resources/db/migration/) 整理，SQL 是约束与默认值的核对依据。表中“必填”表示 SQL NOT NULL，主键也必填。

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
| mode | VARCHAR(16) NOT NULL DEFAULT 'execute'，CHECK | plan / execute，V7 加入 |
| confirmed_plan | JSONB | 确认执行的 plan_id 与 version，V7 加入 |
| input_base_snapshot_id | VARCHAR(36) REFERENCES workspace_snapshots(id) | 提交时会话成功版本，用于计划有效性检查，可为空；V7 加入 |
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

### session_plans

历史 Web 计划投影及决定。关闭 Web Plan 后保留该表和历史记录，供查询与旧结果结算；新任务不生成计划，也不提供确认和拒绝接口。CLI 的计划与执行依据保存在自身 Journal 中。

| 字段 | SQL 定义 | 含义 |
| --- | --- | --- |
| session_id | VARCHAR(36) NOT NULL REFERENCES sessions(id) | 所属会话，与计划 ID 和版本组成主键 |
| plan_id | VARCHAR(128) NOT NULL | 计划 ID |
| version | INTEGER NOT NULL CHECK (> 0) | 版本号 |
| source_run_id | VARCHAR(36) NOT NULL REFERENCES runs(id) | 生成该版本的 Plan Run |
| text | TEXT NOT NULL | 用户审阅的正文 |
| status | VARCHAR(16) NOT NULL，CHECK | pending / approved / rejected / invalidated |
| reason | TEXT | 拒绝或失效原因 |
| execution_run_id | VARCHAR(36) REFERENCES runs(id) | 已绑定的执行任务，失败或取消后仍保留 |
| created_at | TIMESTAMPTZ NOT NULL DEFAULT now() | 版本投影创建时间 |

旧记录中的 source_run_id 和 execution_run_id 保留原关联。未执行或已失效的历史计划不会自动授权新任务，需新建 Web 对话继续。旧 Plan 输入不会成为会话成功文件版本。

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
| session_plans PRIMARY KEY(session_id, plan_id, version) | 同会话计划版本唯一 |
| session_plan_execution 部分唯一索引 | 一个执行任务最多绑定一个计划版本 |
| idx_session_plans_latest | 按会话读取最新计划 |
| idx_sessions_user | 用户会话按更新时间查询 |
| idx_runs_session、idx_runs_user_time、idx_runs_status | 会话历史、用户用量和活动状态查询 |

sessions.model_id 有外键。runs.model_id 保存字符串及配置快照，SQL 未定义对 model_configs 的外键。runs.user_id 与 sessions.user_id 的一致性由提交服务维护。删除未使用 ON DELETE CASCADE，归档是当前主要业务操作。

## 一次编辑改哪些记录

上传 sample.txt 生成 workspace_snapshots，磁盘写 snapshots/<id>/sample.txt。首次提交写 sessions、runs、outbox 和 user.message 事件。claim 修改 runs 的 attempt、租约和开始时间。

写入审批在 tool_approvals 新增记录，Run 暂变 waiting_approval。批准记录 decided_by/decided_at，Run 恢复 running。Worker 公开事件持续写 run_events。

成功导出后，Worker 将文件放到 artifacts/<run_id>/sample.txt。Backend 生成新的 workspace_snapshots，将 runs.result_snapshot_id 和 sessions.current_snapshot_id 指向该版本，并记录终态和上下文报告。下一轮从这个快照读文件，旧 Run 的下载内容仍独立保存。

### 文件卷是什么

Docker 卷是容器使用的持久存储空间。`snapshots` 和 `artifacts` 是部署中定义的两个卷名，在 Backend 和 Worker 容器内分别挂载为 `/data/snapshots` 与 `/data/artifacts`。同名卷让两个容器访问同一批文件，普通容器重建后文件仍保留；显式删除卷则会删除其中数据。卷并不是用户电脑上的原始文件夹。

数据库保存文件的归属、清单、指纹和版本引用，卷保存实际文件内容。快照用于固定任务输入和成功后的版本；产物用于按任务下载。它们与沙箱中的临时工作副本分别保存。

### 示例：把 sample.txt 从 original 改为 verified

以下 A、B 和 R1 是便于阅读的示例 ID，实际使用生成的 ID。假设用户批准修改，任务完成且通过后端核验。

| 阶段 | 文件在哪里、内容是什么 | 数据库记录 |
| --- | --- | --- |
| 上传 | Backend 将 `original` 保存到 `/data/snapshots/A/sample.txt` | workspace_snapshots 新增快照 A，清单记录路径、大小和指纹 |
| 提交 R1 | 固定快照 A 作为本轮输入 | runs.snapshot_id 指向 A |
| 沙箱执行 | Worker 读取 A 并上传到沙箱，Agent 将沙箱副本改为 `verified`；A 保持 `original` | runs.sandbox_id 记录执行沙箱 |
| 导出 | Worker 将 `verified` 保存到 `/data/artifacts/R1/sample.txt` | 结果结算时 runs.artifact_manifest 保存产物信息，供下载接口定位 |
| 成功结算 | Backend 根据核验后的输入和产物生成 `/data/snapshots/B/sample.txt`，内容为 `verified` | runs.result_snapshot_id 与 sessions.current_snapshot_id 指向 B |
| 下一轮提问 | 默认以 B 为输入；没有新附件覆盖时，Agent 读到 `verified` | 新 Run 的输入快照指向 B |

“不可变”表示创建快照 B，而不是把快照 A 中的 `original` 改掉。历史任务仍能定位自己的输入和下载产物。快照中未变化的文件可通过硬链接复用，不一定再复制一份物理内容。

用户电脑上的原文件仍是 `original`，需要下载产物后自行保存或替换。任务失败、取消或结果未通过核验时，不按上述成功路径推进会话文件版本。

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

Journal schema_version=1，type 可为 started、messages、prune、compact、finished、plan、mode_changed。started 固定模型并追加问题；messages 追加完整模型/工具批次；prune 记录替换项；compact 记录被替换前缀长度和摘要；finished 记录最后用量。摘要原文和旧输出仍可在之前的日志记录里恢复。

plan 记录保存一份完整 PlanVersion：计划 ID／版本、正文、生成 Run、所有者、上下文修订与摘要、指令／运行配置／权限摘要、读取依赖、状态、失效原因和执行 Run ID。Session.run_sequence 按 started 记录递增，Session.plans 按同一计划版本的最后一条记录重建。状态变化继续追加，不删除旧正文或旧版本。

交互工作流在同一会话锁内追加 approved、execution_run_id 和 execution_revision，绑定当前 Run 后继续执行；兼容确认命令仍创建新 Execute Run。该版本从此不能再次消费，即使随后崩溃。Web 的历史 session_plans 保留旧投影与决定，tool_approvals 仅记录工具审批。新版读取旧日志无需改写；旧代码不认识 plan 记录，回退需使用匹配代码和日志备份。

mode_changed 保存 ModeState（mode、phase、previous_mode），恢复为 Session.control_state；阶段切换先落盘再更新内存。execution_revision 固定执行阶段对应的会话 Run 序号，旧记录缺省按跨 Run 规则核验。新读者接受旧日志；旧代码不认识 mode_changed，回退需匹配版本及日志备份。中断恢复不会自动接续已批准执行，须重新规划。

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

Flyway 启动时按 V1–V7 顺序升级数据库。V2 加项目归档，V3 加 token_version 和额外禁用模型，V4 加个人 workspace，V5 加会话/结果快照并从历史成功输入补初值，V6 加自动审批。V7 加 Run 模式、确认引用、文件基础版本和 session_plans；历史 Run 默认 execute，不为旧任务补造计划证据。V5 初值来自历史输入快照，升级后应核对实际产物与会话文件。

升级 V7 时需使用匹配的 Backend、Worker 和前端。Backend 启动自动执行迁移；部署前备份数据库和私有日志，排空旧活动任务。此迁移只新增字段及表，不改写历史会话消息。关闭 Web Plan 不修改 V7 文件、不删表或历史数据，无需新增数据库迁移；部署前排空或停止旧活动任务，旧排队 Plan 由新版 Worker 明确拒绝。

旧 Python 数据由 [migrate_runtime.py](../../deploy/migrate_runtime.py)离线转换。停止任务入口并排空活动执行后，把包含 sessions/ 与 runs/ 的根目录复制到新目标；源目录保留。脚本给旧 Journal/Receipt 加版本 1，校验转换，并保留不完整日志尾以供常规恢复。

目标目录必须全新且在源目录外。确认备份、权限、挂载路径和升级结果后，再启动匹配版本。回退需同时恢复代码、数据库及文件卷对应快照，并核对切换后实际发生的副作用。

当前没有自动数据库降级脚本或全局文件回收策略。新数据迁移方案必须另行评审，不能只回退代码。

## 端到端示例：从网页提交到文件修改完成

假设用户已登录，在新对话上传内容为 `original` 的 `sample.txt`，然后输入：

> 把 sample.txt 改成 verified，再读取确认。

以下用 S1 表示会话、R1 表示本次任务、A 和 B 表示修改前后的快照，均为示例 ID。假设用户批准修改，执行及后端核验都成功。模型具体调用次数可能不同，下面按阶段说明数据读写。

| 存储位置 | 保存内容 |
| --- | --- |
| PostgreSQL 数据库 | 用户归属、会话、任务状态、审批、公开事件和文件版本引用 |
| 文件存储卷 | 上传快照及下载产物的实际文件内容 |
| Worker 私有日志 | 模型会话历史、执行过程、沙箱标识及完成回执 |

这里的“本地日志”是服务器上 Worker 的私有文件，不是用户浏览器所在电脑的日志。

### 1. 上传文件：保存原始版本

后端读取项目归属，确认用户有权上传，然后：

- 写文件：`/data/snapshots/A/sample.txt`，内容为 `original`。
- 写数据库：workspace_snapshots 新增快照 A，保存项目、文件路径、大小和指纹。

此时文件已上传，Agent 尚未执行任务。

### 2. 发送问题：创建会话与任务

后端读取 users、workspaces、model_configs，检查身份、项目、模型与额度；读取 runs 检查请求是否重复以及会话是否已有活动任务。普通对话使用个人默认项目，没有时先创建。

首次发送在同一事务中完成以下写入。

| 写入的表 | 内容 |
| --- | --- |
| sessions | 新建 S1，记录用户、项目、模型和标题 |
| runs | 新建 R1，保存问题、请求键、配置和输入快照 A，状态为 queued |
| outbox | 保存需要派发 R1 的记录 |
| run_events | 保存 user.message，即用户提问事件 |

S1 是持续对话，R1 是本次问题的执行。已有会话继续提问时，读取并锁定原 sessions 记录，不再创建会话。

### 3. 派发任务：交给 Worker

后端读取 outbox，把 R1 发到 RabbitMQ，确认发送后更新 outbox.sent_at。

Worker 收到任务后：

- 检查私有目录中的 receipt.json；如果已完成，就读取回执并重发原结果，不重复执行。
- 通过后端认领任务。后端读取并锁定 runs，写入执行身份、Worker、租约和开始时间，状态变为 running。
- 取得后端返回的任务、配置和文件清单，读取快照 A 的文件，核对大小及指纹。

执行期间 Worker 定期查询控制接口，后端读取取消状态并更新 runs.lease_until，保持执行权有效。

### 4. 准备会话：恢复历史并记录开始

Worker 查找 `/data/private/sessions/S1.jsonl`。新会话没有旧日志；已有会话则读取并重放，恢复有效模型历史。

本次开始时：

- 追加会话日志：保存任务开始及用户问题。
- 写执行日志：`/data/private/runs/R1/events.jsonl`，记录模型请求、响应、步骤和工具过程。

会话日志用于后续继续对话，执行日志用于追查本次任务如何执行，两者分别保存。

### 5. 读取文件：在沙箱中执行

模型要求读取 sample.txt，Runtime 创建沙箱，把快照 A 的文件上传进去。

- 写私有文件 sandbox.json：保存沙箱 ID，便于失联后清理。
- 通过后端更新 runs.sandbox_id。
- 读取沙箱中的 sample.txt，得到 `original`。
- 追加会话日志：保存模型的工具调用及对应读取结果。
- 追加执行日志：记录工具调用、结果等过程信息。

Worker 将允许公开的执行事件发送给后端，后端写入 run_events。网页通过事件连接看到执行进度。事件在事务提交后还会写入 Redis 缓存，缓存缺失时可以回读数据库。

### 6. 请求写入：保存审批

模型提出写入 `verified`，Runtime 先读取文件、生成修改预览及指纹，再请求审批。

| 数据库操作 | 内容 |
| --- | --- |
| 写 tool_approvals | 新增待审批记录，保存工具、预览和期限 |
| 更新 runs | 状态变为 waiting_approval |
| 写 run_events | 保存审批请求，供网页展示 |

用户点击批准后，后端读取任务归属和审批状态，更新 tool_approvals 的决定、决定人和时间，将任务恢复为 running，并保存审批决定事件。Worker 查询到批准后继续，Runtime 同时将审批过程写入执行日志。

开启自动审批时，后端读取账号设置并自动作出决定，审批与审计记录仍会保存。

### 7. 写入并再次读取：保存工具结果

Runtime 重新读取文件并检查指纹，确认审批期间未发生变化，然后：

- 写沙箱文件：将 sample.txt 改为 `verified`。
- 再次读取沙箱文件：确认修改结果。
- 追加会话日志：按工具批次保存模型调用及对应结果。
- 追加执行日志：保存执行过程。
- 经 Worker 向后端发布公开事件，写入 run_events。

此时快照 A 仍为 `original`，用户电脑上的原文件也没有变化。

### 8. 模型回复：保存历史并导出文件

模型返回“已修改并确认”。Runtime 将最终回复追加到会话日志，导出文件并等待沙箱清理，记录执行结果及会话结束事实。

随后 Worker：

| 文件操作 | 内容 |
| --- | --- |
| 读取导出文件，写产物卷 | 将 `verified` 保存到 `/data/artifacts/R1/sample.txt` |
| 写 receipt.json | 保存本次执行身份与完成结果，供重复投递时读取重发 |
| 读取 events.jsonl | 将尚未发布的公开事件投影发送给后端 |

Worker 最后发送任务结果及公开事件的最后编号。这里的执行完成，还需要经过后端核验才能成为最终业务状态。

### 9. 后端结算：保存成功版本

后端读取 runs、run_events 和 tool_approvals，核对执行身份、事件完整性和审批。结果先到时，暂存到 runs.pending_result，等待事件补齐。

满足条件后读取输入快照和产物，核验文件，执行以下操作。

| 写入位置 | 内容 |
| --- | --- |
| snapshots 文件卷 | 新建快照 B，sample.txt 内容为 `verified`，A 保持不变 |
| workspace_snapshots | 新增 B 的归属和文件清单 |
| runs | 保存 completed、停止原因、最终回复、用量、产物清单、结果快照 B 和结束时间，清除暂存结果 |
| sessions | current_snapshot_id 指向 B，更新上下文用量报告和会话更新时间 |
| tool_approvals | 关闭仍未结算的审批项 |
| run_events | 保存 run.finished，供网页显示最终回复与状态 |

文件核验失败时不会按成功路径推进会话文件版本，Runtime 报告的完成也可能被后端改为失败。

### 10. 网页展示、下载与下一轮提问

网页通过后端读取任务和事件，不直接读取 Worker 私有日志。

| 用户操作 | 实际读取的数据 |
| --- | --- |
| 刷新网页 | 后端读取 sessions、runs、run_events 和审批记录，恢复消息与任务状态 |
| 查看实时进度 | 后端按事件游标读取 Redis 缓存，必要时从 run_events 补读 |
| 下载文件 | 后端校验用户归属及产物清单，读取 `/data/artifacts/R1/sample.txt` |
| 再次提问 | 后端读取 sessions.current_snapshot_id，以 B 为默认输入；Worker 读取 B，并重放 S1 会话日志 |

下一轮的文件来自快照 B，模型对话来自 S1 的会话日志。下载只把文件交给用户，不会自动覆盖用户电脑上的原文件。
