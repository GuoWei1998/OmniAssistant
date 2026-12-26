# 接口契约

本页描述代码基线中的实际格式。HTTP 以 /api/v1 为公共前缀，内部 Worker HTTP 以 /internal 为前缀。API 列表来自控制器，字段和校验以对应类为依据。

## 公共 HTTP

JSON 响应由 ApiResponses 包为 {"code":"OK","message":"","data":...}。ResponseStatusException 返回相应状态和同形错误体。Spring Security 的 401/403、SSE、文件下载和其他异常不保证同一 JSON 封装。

公共资源接口使用 Bearer access token，除注册、登录和刷新。注册返回账号 ID，登录与刷新返回 access_token/refresh_token。

| 方法与相对路径 | 输入或结果 |
| --- | --- |
| POST /auth/register | username、password；密码 10–72 字节范围校验 |
| POST /auth/login | username、password；用户名按原值匹配，单用户名一分钟超过 20 次返回 429 |
| POST /auth/refresh、/auth/logout | refresh_token |
| GET /auth/me | id、username、role、daily_token_limit、auto_approve |
| PUT /auth/me/auto-approve | {"enabled":true}；返回 auto_approve |
| GET /models | 启用的模型配置 |
| GET、POST /workspaces | 列表或 {"name":"项目"} 创建 |
| POST /workspaces/default | 个人默认 workspace |
| DELETE /workspaces/{id} | 归档 workspace |
| POST /workspaces/{id}/snapshots | multipart files[] 与 paths JSON 字符串，一一对应 |
| GET /workspaces/{id}/snapshots | 快照列表 |
| POST /workspaces/{id}/snapshots/merge | 快照 ID 数组，后出现的同路径文件优先 |
| POST /sessions | workspace_id、可选 model_id/title |
| POST /sessions/start | 首次 task、workspace_id、model_id、snapshot_id、export_paths、可选 mode；需 Idempotency-Key |
| GET /sessions | offset、q、workspace；最多 100 条 |
| GET /sessions/{id} | offset；返回 session、历史 plan 投影（可为空）与最多 250 条 messages |
| PATCH /sessions/{id} | 修改 title |
| DELETE /sessions/{id} | 归档会话，活动 Run 时受限 |
| POST /sessions/{id}/runs | task、snapshot_id、export_paths、可选 mode；需 Idempotency-Key |
| POST /sessions/{id}/compact | focus、snapshot_id；需 Idempotency-Key |
| GET /sessions/{id}/runs | 含 mode 的历史 Run 列表 |
| GET /runs/{id} | 状态、结果、审批、产物、mode、confirmed_plan、cancel_requested_at、configuration |
| POST /runs/{id}/cancel | 请求取消 |
| POST /runs/{id}/approvals/{approval} | {"approved":true或false} |
| GET /runs/{id}/events | SSE，Last-Event-ID 默认 0 |
| GET /runs/{run}/artifacts/{artifact} | 按用户授权下载二进制文件 |
| GET /usage/summary | 当前用户的聚合用量 |

管理员提供 GET /admin/overview、/admin/users、/admin/runs、/admin/runs/{id}、/admin/models，PATCH /admin/users/{id}，POST /admin/runs/{id}/cancel，PUT /admin/models/{id}。具体可编辑字段见 [Admin.java](../../backend/src/main/java/com/omniassistant/Admin.java)。

### 创建任务示例

```http
POST /api/v1/sessions/start
Authorization: Bearer <access-token>
Idempotency-Key: <稳定请求键>
Content-Type: application/json

{"workspace_id":"<个人或项目ID>","model_id":"deepseek-flash","task":"修改 sample.txt 并确认","snapshot_id":"<附件快照ID>","export_paths":[]}
```

成功数据为 {"session_id":"...","run":{"run_id":"..."}}。已有会话提交返回 {"run_id":"..."}。重复同键同参数返回原结果，同键换参数返回 409。snapshot_id 为空时继承当前会话版本，尚无文件时使用空输入。

快照 manifest 为 [{"path":"sample.txt","size":9,"sha256":"<完整指纹>"}]。传输每次最多 64 个文件，单文件 16 MiB，总量 64 MiB。路径是受限的工作区相对路径。快照合并入口最多接受 65 个来源，最终内容仍受文件数和大小限制。

### Web 执行模式与历史字段

Web 的 mode 仅接受 execute，缺省也为 execute；提交 plan、非法类型或 confirmed_plan 字段返回 400，压缩入口遵循相同限制。计划确认和拒绝路径不注册，返回 404。新任务的 configuration 返回 {schema_version,values,sources}，仅包含白名单执行值及来源，不返回连接配置或价格字段；旧任务没有完整执行快照时可为空。

会话详情的 plan 为 {plan_id,version,text,status,reason,source_run_id,execution_run_id,created_at,configuration}。状态为 pending、approved、rejected 或 invalidated；approved 表示已绑定执行任务，不代表执行成功。该字段仅用于兼容读取历史记录，不开放 Web 计划生成或确认。有未执行或已失效计划的旧会话继续提交普通任务返回 409，需新建对话。

## 内部 HTTP 与 MQ

内部 HTTP 使用 X-Worker-Token，不返回公共 API 包装体。

| 路径 | 输入与作用 |
| --- | --- |
| POST /internal/runs/{id}/claim | attempt_id、worker_id；返回 granted、run_id、session_id、user_id、kind、mode、confirmed_plan、plan_decision、task、snapshot_id、manifest、config、exports |
| POST /internal/runs/{id}/control | attempt_id、可选 sandbox_id；返回 allowed、cancelled，并续租 |
| GET /internal/runs/{id}/approvals/{a}?attempt=... | 审批状态；未落库可返回 pending |
| POST /internal/heartbeat | 更新 Worker 心跳 |
| GET /internal/expired | 返回过期租约 Run，供清理和对账 |

RabbitMQ 队列均使用 agent.run. 前缀。默认 exchange 按队列名路由，持久化消息及 publisher confirms，Worker prefetch 为 1。

| 队列后缀 | 方向 | 主要字段 |
| --- | --- | --- |
| dispatch | Backend → Worker | version=1、run_id |
| event | Worker → Backend | run_id、attempt_id、number、type、data |
| approval | Worker → Backend | run_id、attempt_id、approval_id、step、tool、call_id、preview、deadline |
| result | Worker → Backend | run_id、attempt_id、status、stop_reason、steps、usage、final_text、error、artifacts、removed_paths、context_report、可选 plan、last_number |
| dlq | 错误投递 → Backend | 原消息及 RabbitMQ 死信元数据 |

claim.plan_decision 只包含历史计划引用、状态与原因，用于将后端失效决定同步到已有 Journal。result.plan 只包含计划引用、正文、状态、原因与执行关联，不携带读取证据；后端只据此维护公开投影。Worker 不根据投影补造私有执行依据。新 Web 任务固定 execute；旧队列中 mode 非 execute 或携带 confirmed_plan 的任务以 failed / web_plan_disabled 结束，不进入 Runtime。

number 是每个 Run 的公开 Worker 事件序号，last_number 指定终态前必须接收的最后编号。它与 SSE seq、私有 Trace seq 分开计算。当前 claim、event、approval、result 没有统一版本字段校验，dispatch 的 version 也未被 Worker 强制验证。

## 三种事件

| 类型 | 格式和接收方 | 恢复方式 |
| --- | --- | --- |
| 私有 Trace | schema_version=1、seq、timestamp、session_id、run_id、step_id、type、data | events.jsonl，包含模型请求和响应等私有资料 |
| Worker 公开投影 | 仅投影 step、tool 和 context 部分事件；附 step | MQ number 去重，来自 Trace 的持久化重放 |
| 浏览器 SSE | version=1、run_id、seq、type、data，id 为 seq | 按 Last-Event-ID 从 Redis 或 PG 补读 |

公开投影限制 argv/path/cwd/pattern 的长度，对 stdout/stderr 截断和基础脱敏。模型请求与内部推理不会经此投影。审批事件由 Backend 生成。run.finished 的 data 为 status、text，前端据此渲染最终消息。SSE 最长约一分钟后重新连接，接收到终态会关闭。

```text
id: 7
data: {"version":1,"run_id":"...","seq":7,"type":"tool.finished","data":{"call_id":"...","status":"ok","step":2}}
```

## Python 契约

| 契约 | 字段或方法 |
| --- | --- |
| TaskIntent | task、config、可选 run_id/configuration/permission_rules/mode；mode 默认 execute |
| ConfirmPlanIntent | plan（PlanRef）、config、可选 run_id/configuration/permission_rules；只供可信宿主确认入口使用 |
| CompactIntent | focus、config、可选 run_id/configuration |
| QueryEngine | submit、compact、confirm_plan、get_plan、revise_plan、reject_plan、invalidate_plan、cancel |
| RunResult | run_id、status、stop_reason、steps、usage、log_path、final_text、error、export_path、context_report、plan（可选 PlanRef）、plan_status |
| Message | role、content、tool_calls、tool_call_id、provider_state |
| ToolCall | call_id、name、arguments_json |
| ToolResult | call_id、status、content、error_code、truncated、duration_ms |
| ModelProvider | capabilities(model)、异步 complete(request) |
| ExecutionWorkspace | normalize_path、prepare_command、read、read_for_write、exists、write、files、command、export、close |
| ApprovalHandler | 异步 approve(ApprovalRequest) → bool 或 ApprovalDecision；仅 true 或 approved 表示批准 |
| PermissionRule | tool、decision（allow/ask/deny）、environment（默认星号） |
| PermissionService | evaluate、replace_rules、snapshot；通过装配注入，不依赖 Web 接口 |

RunConfig 默认模型 deepseek-flash，max_steps 为 80，模型超时 60 秒，工具超时 30 秒，最大输出 8192 tokens，可重试次数 2。context_window 默认 1000000，thinking 默认 false。CLI 宿主默认步数为 20，可由环境变量及显式参数覆盖。Web 提交时冻结配置，Worker 使用 claim.config.runtime_config 恢复，不再用 Worker 默认值覆盖新任务。

ResolvedConfig 包含 values（RunConfig）及 sources（逐字段来源），序列化为 {schema_version:1, values:{...}, sources:{...}}。TaskIntent 和 CompactIntent 的可选 configuration 携带该快照，其 values 必须与 config 一致；省略时所有来源记录为 caller。Web 的 config_snapshot 保留原模型与价格字段，新增 runtime_config；私有 Trace 的 run.started 与 Journal 的 started 均追加 configuration，日志格式版本保持为 1。连接凭据不进入快照，详细生效规则见 [Runtime 配置设计](agent-runtime.md#835-权限与审批permissionservice--approvalservice)。

TaskIntent.permission_rules 为不可变 PermissionRule 元组，仅限制本次 Run；宿主和用户规则通过 PermissionService 注入。ApprovalRequest 在 call_id、tool_name、arguments、workspace、preview、step 之外，附带 policy_revision、独立 approval_id 和 expires_at（宿主可见的 Unix 秒截止时间）。ToolExecutor 在审批后复查修订号及预检内容，明确拒绝返回 policy_denied，批准失效返回 approval_stale。权限规则、修订号及 permission.evaluated 写入私有 Trace；公开事件沿用 tool.finished 的 status/error_code，MQ 和 Web 审批字段保持兼容。具体边界见 [权限设计](agent-runtime.md#835-权限与审批permissionservice--approvalservice)。

ApprovalService 返回 ApprovalOutcome，状态为 approved、denied、timeout、unavailable 或 invalid_response，附带仅供当前进程使用的单调时钟期限；不序列化成可恢复授权。审批超时返回 approval_timeout，回调故障返回 approval_unavailable，非法返回值对应 approval_invalid_response。默认期限 300 秒，由 QueryEngine 的宿主参数 approval_timeout_s 注入；Web 使用现有 APPROVAL_TIMEOUT_SECONDS。私有 approval.resolved 新增 status/approval_id，批准失效追加 approval.invalidated（call_id、approval_id、reason）；Web 公开事件仍沿用现有格式。

TaskIntent.mode 仅接受 execute 或 plan，表示初始模式。启用 plan_reviewer 时，由 PlanWorkflow 在批次提交边界切换阶段；未启用时保持该模式。Plan 提供 read_file/search_code；启用工作流的宿主额外提供 ExitPlanMode 控制工具，执行器对其他工具返回 plan_read_only，ReadOnlyWorkspace 同时拒绝写入和命令，停留 Plan 时不导出文件；同 Run 批准后切换 Execute 并按正常规则交付文件。Trace 的 run.started、权限快照和 Journal 的 started 均追加 mode，旧日志仍可重放。CLI 用 --mode plan 选择该模式；Web 固定 execute，评测入口默认 execute。计划由 Journal 的 plan 记录持久化。ConfirmPlanIntent 只接受明确版本，检查后绑定新 Execute Run；普通 TaskIntent 不得绕过未确认或已失效计划。ConfirmPlanIntent 由 CLI 或可信 Runtime 调用方提交，Web 不开放计划确认入口。

PlanReviewer.review 接收 PlanReviewRequest（不可变 PlanVersion、run_id），只接受 PlanReviewDecision（approve / revise / cancel、feedback）。QueryEngine 的 plan_reviewer 默认为 None；CLI 注入终端审阅，Web 和评测不注入。EnterPlanMode 输入为空对象，ExitPlanMode 输入 plan 正文；控制后的同批调用返回 control_boundary，下一步才使用新模式。ModeState 保存 mode、phase、previous_mode；阶段为 executing、planning、awaiting_plan_approval。独立审阅不会被工具自动批准替代。详细规则见 [Plan 工作流](agent-runtime.md#836-plan-工作流planworkflow--planservice)。

CLI 命令由 [dispatcher.py](../../src/omniassistant/commands/dispatcher.py) 分发。当前注册项为 /new、/exit、/context、/status、/help、/resume、/config、/permissions，另有专用 /compact、/approve-plan；/plan 查看版本，/revise-plan 修改正文，/reject-plan 拒绝版本。未知命令报错。普通文本进入 TaskIntent，Web 文本不会经过此 Dispatcher。


### ExecutionWorkspace

ExecutionWorkspace 新增 input_identity，供计划核验执行环境身份：适配器提供稳定标识，持久化时只保存摘要。PlanInputs 保存读取文件摘要、目录枚举和存在性结果，ConfirmPlanIntent 校验后只消费一次。

每个 Run 注入一个执行环境对象，ToolContext.execution 为必填关键字参数。QueryEngine 只接收工厂；默认装配提供 LocalWorkspace，Web 使用 AgentEnvWorkspace，评测使用 EvaluationWorkspace。

| 方法 | 输入与输出约定 |
| --- | --- |
| normalize_path(path, allow_root=False) | 同步校验并返回工作区相对路径；各适配器保留自身路径限制 |
| prepare_command(cwd) | 异步返回规范化工作目录；本地检查目录存在，沙箱只做路径检查，避免未审批就创建环境 |
| read(path, limit) | 返回 bytes，超过文件字节上限时报错，缺失文件返回 file_unavailable 错误 |
| read_for_write(path, limit) | 返回旧文件 bytes；确认可新建时返回 None；不可访问不能等同于不存在 |
| exists(path) | 返回 bool，只有确认缺失才为 false；不能确认时抛出错误 |
| write(path, content, expected_hash=..., limit=...) | expected_hash 和 limit 为必填关键字参数，写入前再次核对旧内容；None 指纹仅用于新文件 |
| files(path) | 返回文件相对路径列表及截断标记；本地最多 4096 项，Agent env 最多 256 项，搜索结果继承截断状态 |
| command(argv, cwd, timeout_s, output_limit) | 返回 CommandOutput：退出码、stdout/stderr bytes 和截断标记；output_limit 为每个输出流的保留上限 |
| export(destination) | 返回导出目录或 None；本地及评测不复制额外产物，Agent env 按上传和导出策略交付 |
| close() | 回收该对象持有的资源，允许重复调用，不删除调用方的代码目录 |

Plan 使用继承 ReadOnlyWorkspace 的 PlanningWorkspace 收集依赖；read_for_write、prepare_command、write、command 抛出 plan_read_only，export 返回 None，close 仍委托底层环境。ConfirmedPlanWorkspace 在首次写入／命令前复核已确认版本，失效时以 plan_stale 停止执行。

普通工具失败沿用 ToolError，超时使用 TimeoutError；无法安全继续或确认清理时使用 ExecutionError，由 Runtime 停止任务。Agent env 仍通过单独 HTTP 协议调用，Python 接口统一不改变其服务端协议。原子替换与远程 HTTP 写入具有不同能力，不承诺跨环境原子条件写入。

## Agent-env 契约

Manager 处理 POST /v1/sandboxes、GET/DELETE /v1/sandboxes/{id} 和 POST /v1/sandboxes/{id}/route。创建使用 {"template":"linux"}，route 返回 base_url 和 Bearer token。文件 GET/PUT /files/{path} 与命令 POST /execs 发到该 base_url。

命令输入 argv、cwd、timeout_seconds，输出执行 ID。GET /execs/{id}/events?after=0 返回 NDJSON，stdout/stderr 以 Base64 编码，帧 seq 必须连续，exit_code=0 可以省略。DELETE /execs/{id} 请求取消。远端有记录保留期，事件丢失视为未知结果。适配实现见 [agent_env.py](../../src/omniassistant/services/workspace/agent_env.py)。

## 评测进程契约

统一入口为 python -m evaluation.run swe-bench --output DIR。可选 --agent 指向外部可执行程序。Agent 在当前题目检出目录执行，从 stdin 读取 UTF-8 issue，通过编辑目录交付修改，评测器收集 Git diff。

Agent 退出 0 时收集修改，退出 1 时该题记录 error.txt 并以空预测计分，其他非零状态中止批次。内置适配器允许步数耗尽时收集部分补丁，最终是否 resolved 由官方 harness 判定。

实验保存 dataset.json、dataset.sha256、manifest.json、instances/<id>/model.patch、predictions.jsonl 和 summary.json。使用 --sample-ratio 时，比例、种子和入选 ID 写入 manifest，恢复运行复用同一集合。默认单题超时 1800 秒，--phase 支持 all、predict、grade，官方评分依赖锁定 swebench==4.1.0。

源码入口见 [pipeline.py](../../evaluation/swe_bench/pipeline.py)和[内置适配器](../../evaluation/agents/omniassistant_agent.py)。
