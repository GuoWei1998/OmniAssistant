# Agent Runtime 架构与彻底重构方案

> 方案版本：v2  
> 编写日期：2026-12-17  
> 状态：目标架构设计，尚未实施  
> 项目基线：OmniAssistant `main@424b8c6`  
> 参考源码：claude-code-best/claude-code `main@cbb8359`

## 1. 文档目的与核心决策

本方案参考 Claude Code 的教学分层与实际源码，对 OmniAssistant Agent Runtime 进行彻底重构。目标不是在现有 `AgentRuntime` 外套一层新对象，而是重新定义模块、数据所有权、调用协议与生命周期。

核心决策：

1. **不保留兼容层。** 删除旧 `AgentRuntime` 入口及旧调用方式，不保留旧 API 转发、双运行时或长期双协议。
2. **架构完整性优先。** Commands、StateStore、权限、任务、Skills、插件、MCP、LSP、Plan、Hooks、多 Agent 与远程入口均进入目标设计，即使当前尚未实现。
3. **边界优先于最小修改量。** 同步迁移 CLI、Web Worker、评测及必要的后端、前端消费者，不以“外部完全不改”为约束。
4. **StateStore 属于行为与状态层。** 它不是 QueryLoop 的内部状态容器，也不是会话日志或数据库的替代品。
5. **单一运行时主干。** Coding、Research、Personal、子 Agent 和不同宿主共享 QueryEngine/QueryLoop，通过配置与能力组合表达差异。
6. **复用正确的底层实现。** 文件指纹、路径安全、模型协议转换、沙箱通信等成熟逻辑可以迁移复用；复用算法不等于保留旧架构。

本文替代此前以“保持 AgentRuntime API 不变”为前提的 v1 方案。完整架构与分批实现是两个维度：暂缓某项能力的实现，不代表省略其协议与归属。

## 2. 参考资料与适用边界

### 2.1 参考来源

- [Claude Code Best 源码](https://github.com/claude-code-best/claude-code)
- [Claude Code 源码学习专题](https://www.xuanyuancode.com/learn-claude-code)
- [架构总览](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc3)
- [核心引擎](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc5)
- [命令系统](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc7)
- [状态管理](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc9)
- [权限机制](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc10)
- [插件与 Agent](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc12)
- [Plan Mode](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc15)
- [Skills 系统](https://www.xuanyuancode.com/learn-claude-code/tutorials/cc21)

### 2.2 借鉴什么，不照搬什么

| 参考结构 | 借鉴的设计 | OmniAssistant 的调整 |
|---|---|---|
| `main.tsx` | 装配根、能力初始化、入口选择 | 分离 Bootstrap、InputRouter 与各宿主 |
| `QueryEngine.ts` | 会话级编排 | 按会话建立逻辑实例，Worker 重启可重建 |
| `query.ts` | 模型与工具的闭环 | 独立 QueryLoop，不维护重复的会话历史 |
| `commands.ts`、`types/command.ts` | 用户控制面、local/prompt/交互命令 | 使用跨宿主 CommandResult，不把 React/终端对象写入协议 |
| `Tool.ts`、工具执行服务 | 统一工具、权限与调度 | 保留预检、审批后复检及批次结算的可靠性 |
| `state/AppStateStore.ts`、`state/store.ts` | 可订阅状态与模块协作 | 拆清事实、读模型、资源句柄和 UI 状态 |
| 上下文与压缩服务 | 指令组合、预算、裁剪与摘要 | 保留 OmniAssistant 的校准、日志回放和溢出恢复 |
| Plugins、Skills、MCP、LSP、Agent | 统一扩展接入 | 明确贡献协议、命名空间、权限与生命周期 |

参考仓库是逆向恢复、工程化改造的实现，不能等同于 Anthropic 官方完整源码。教学图也不等于全部实际调用关系：本基线的 REPL 可直接调用 `query()`，非交互路径通过 `ask()`/QueryEngine 包装底层循环。

因此，本方案借鉴职责划分，不复制全局变量、终端 UI 耦合或所有功能分支。

## 3. 当前架构与主要问题

### 3.1 现有模块

当前 Python 主代码为 28 个文件、约 3,396 行。主要模块包括：

| 现有位置 | 当前职责 |
|---|---|
| `src/omniassistant/runtime.py` | 运行初始化、Agent Loop、模型重试、日志提交、导出与结算 |
| `src/omniassistant/models.py` | 消息、模型、工具、Session、RunConfig 与 RunResult |
| `src/omniassistant/context/` | AGENTS.md、预算、裁剪、压缩与报告 |
| `src/omniassistant/tools/` | 工具注册、预检、审批、执行、限长与结果结算 |
| `src/omniassistant/providers/deepseek.py` | DeepSeek 非流式模型协议适配 |
| `src/omniassistant/session_store.py` | 单写锁、会话日志、历史回放与中断恢复 |
| `src/omniassistant/events.py` | 私有运行日志与尽力而为的展示回调 |
| `src/omniassistant/adapters/agent_env.py` | 沙箱创建、文件传输、导出与清理 |
| `src/omniassistant/worker/` | 任务领取、续租、Web 审批、公开事件与回执 |
| `evaluation/agents/omniassistant_agent.py` | 评测专用工具、审批、Docker 命令与日志归档 |

当前 `runtime.py` 约 422 行，其中 `AgentRuntime.run()` 为 281 行。主要问题不是基础能力不足，而是运行初始化、循环、模型调用、上下文、持久化和资源收尾集中在一个方法中。

现有 CLI 通过条件分支处理 `/context`、`/compact`、`/new`、`/exit`，没有完整的命令协议与注册分发机制。模型能力、会话状态、运行状态和展示状态也没有形成目标级别的清晰边界。

### 3.2 必须保留的可靠性

- 模型响应校验，截断响应和重复 tool call ID 不执行工具。
- 重试只覆盖模型请求，不重放已经执行的工具。
- 审批前 prepare、审批后复检文件指纹。
- 取消时补齐批次中尚未执行的 tool result，保持消息协议有效。
- assistant 和整批 tool result 按一个逻辑转换提交。
- 会话单写锁、旧 revision 检查、破碎尾记录恢复。
- 事件写入失败会阻止后续副作用；展示回调失败不能授权或重复执行。
- 沙箱不确定结果、导出失败、清理失败均不能伪装成成功。
- Worker 重复投递只重发回执，不重新执行任务。

## 4. 完整目标架构

```mermaid
flowchart TB
    subgraph Entry[入口与装配层]
        CLI[CLI / REPL]
        Web[Web Worker]
        Headless[Headless / Evaluation]
        Boot[Bootstrap / CapabilityAssembler]
        App[Application / InputRouter]
        CLI --> App
        Web --> App
        Headless --> App
        Boot -.注入依赖.-> App
    end
    subgraph Runtime[运行时主干层]
        Engine[QueryEngine：会话与 Run 编排]
        Loop[QueryLoop：Step 循环]
        Run[RunContext：单 Run 临时执行态]
        Engine --> Loop
        Engine --> Run
    end
    subgraph Behavior[行为与状态层]
        Commands[CommandRegistry / Dispatcher]
        Tools[ToolRegistry / Scheduler / Executor]
        Context[ContextManager / CompactionManager]
        State[StateStore / Reducers / Selectors]
        Permissions[PermissionService / ApprovalService]
        Sessions[SessionService / Transcript]
        Tasks[TaskManager]
        Events[EventPublisher / UsageLedger]
    end
    subgraph Extensions[扩展与服务]
        Plugins[Plugins / Skills / Agents / Profiles]
        Integration[MCP / LSP / Hooks / Remote]
        Gateway[ModelGateway / Workspace 协议]
    end
    Infra[外围实现：Provider / Local / Agent-env / Journal / MQ / Backend / Artifacts]
    App --> Commands
    App --> Engine
    Engine --> Sessions
    Engine --> Context
    Loop --> Tools
    Loop --> Gateway
    Tools --> Permissions
    Tools --> Tasks
    Sessions -.提交后投影.-> State
    Permissions -.状态事件.-> State
    Tasks -.状态事件.-> State
    Engine --> Events
    Boot --> Plugins
    Boot --> Integration
    Boot --> Infra
    Infra -.实现协议.-> Gateway
```

上图表达职责与主要调用，不表示所有模块必须按纵向顺序执行。`contracts/` 提供共同值类型和端口，装配根负责连接具体实现。

## 5. 分层、依赖与边界规则

| 层次 | 负责 | 不负责 |
|---|---|---|
| 入口与装配 | 身份上下文、依赖注入、输入分类、宿主输出 | 保存消息、工具执行、模型重试 |
| 运行时主干 | 会话运行入口、循环推进、终止和资源 scope | UI、插件安装、具体模型 SDK、MQ/数据库实现 |
| 行为与状态 | 命令、上下文、工具、状态、权限、会话和任务规则 | 直接控制宿主进程，访问其他模块内部可变对象 |
| 扩展与服务 | 贡献能力、适配外部服务、定义领域组合 | 复制 Agent Loop、绕过权限、直接改 Transcript |
| 外围基础设施 | 实现模型、工作区、日志、传输和持久化协议 | 决定模型下一步动作，代替会话或任务服务裁决 |

强制依赖规则：

1. `contracts/` 不依赖宿主、具体基础设施或业务管理实现。
2. `runtime/` 不导入 `entrypoints/`、具体 Provider、RabbitMQ、数据库、插件加载器或终端 UI。
3. Commands 返回类型化结果；需要运行时执行时返回 Intent，由 Application 调用 QueryEngine，避免反向 import。
4. 同层服务通过窄协议协作，禁止获取其他服务的内部字典或直接改 StateStore snapshot。
5. 扩展只注册能力或调用授予的服务端口；子 Agent 使用 AgentRunnerPort，不直接构造第二套循环。
6. UI 观察者只消费状态/事件；观察者异常不能影响权限与任务结算。
7. 数据所有权和依赖规则需要自动化测试，不仅依靠目录命名。

## 6. 目标源码目录

```text
src/omniassistant/
├── bootstrap.py                 # 装配根与 CapabilityAssembler
├── application.py               # 输入分类、命令结果路由
├── contracts/                   # 值类型与跨模块端口
│   ├── requests.py              # UserRequest、Intent、CommandResult
│   ├── messages.py              # Message、ToolCall、模型输出
│   ├── runs.py                  # RunConfig、RuntimeResult、RunEvent
│   └── ports.py                 # Model、Workspace、Control、AgentRunner 等
├── entrypoints/
│   ├── cli.py
│   ├── headless.py
│   └── web_worker.py
├── runtime/
│   ├── query_engine.py
│   ├── query_loop.py
│   └── run_context.py
├── commands/
│   ├── protocol.py
│   ├── registry.py
│   ├── dispatcher.py
│   └── builtin/                 # 查询、会话、运行、配置、扩展、宿主命令
├── tools/
│   ├── protocol.py
│   ├── registry.py
│   ├── scheduler.py
│   ├── executor.py
│   └── builtin/                 # 文件、搜索、Shell、Web、Skill、Agent、Task 等
├── context/
│   ├── manager.py
│   ├── prompt_composer.py
│   ├── providers.py             # 指令、Git、日期、记忆、环境
│   ├── budget.py
│   ├── pruning.py
│   └── compaction.py
├── state/
│   ├── state_store.py
│   ├── slices.py
│   ├── actions.py
│   ├── reducers.py
│   └── selectors.py
├── sessions/                    # Service、Transcript、Repository 协议、恢复规则
├── permissions/                 # Policy、Approval、Plan 状态机
├── tasks/                       # TaskManager、任务状态机、AgentRunner 协议
├── events/                      # 事件发布、UsageLedger、投影协议
├── configuration/               # 配置合并、校验与生效范围
├── skills/                      # Skill 解析、索引、发现、展开
├── plugins/                     # 清单、贡献、加载隔离与管理
├── agents/                      # AgentDefinition
├── profiles/                    # Coding / Research / Personal
├── hooks/                       # HookRunner、事件与限制
├── remote/                      # 远程请求、事件和控制适配
├── services/
│   ├── api/                     # ModelGateway、ProviderRouter、具体 Provider
│   ├── workspace/               # Local、Agent-env、Evaluation Docker
│   ├── mcp/                     # 连接、发现、调用、资源、认证
│   └── lsp/                     # 工作区、索引、诊断与查询
└── infrastructure/
    ├── persistence/             # 会话/任务 repository 具体实现
    ├── trace/                   # 私有日志 sink
    └── transport/               # Worker 投递、投影、回执、控制与产物发布
```

这是完整目标目录，不要求第一阶段为每个未实现能力创建空文件。模块内部文件应随职责落地；不建立 `legacy/`、兼容 `runtime.py` 或旧 API 别名。

## 7. 运行时主干设计

### 7.1 QueryEngine：会话级编排器

每个会话一个逻辑 Engine，不要求同一个 Python 对象永久驻留。Worker 在后续 Run 或进程恢复时通过 Repository 重建会话。

对外概念接口：

| 接口 | 语义 |
|---|---|
| `submit(TaskIntent)` | 提交普通或提示型任务，驱动 QueryLoop |
| `compact(CompactIntent)` | 专用压缩操作，不进入普通工具循环 |
| `cancel(run_id)` | 发出取消信号，不等待会话写锁 |

QueryEngine 负责取得会话写入权、固定运行配置与能力版本、创建 RunContext、调用 Loop/压缩服务、收尾与生成 RuntimeResult。实际返回的事件流与结果封装应在契约阶段统一，不为旧 `run(session, task, config)` 保留入口。

### 7.2 QueryLoop：单次 Run 的 Step 循环

只负责：准备本 Step 输入、请求模型、按完整响应分流、安排工具、提交结果、判断下一 Step 或终止。

QueryLoop 不自行加载会话文件、不控制 Worker、不做插件扫描、不创建 UI、不实现模型 SDK 重试，也不保存第二份可变 Transcript。

### 7.3 RunContext：临时执行态

包含 Run/Session 标识、配置和能力快照、当前 Step、取消信号、事件端口、工作区资源 scope、模型用量增量与待结算批次标记。

禁止包含完整的可变消息历史副本、数据库连接配置、UI 对象或整个业务 StateStore 的可变内部对象。运行结束后释放资源句柄；可恢复的事实必须由所属服务提交。

### 7.4 ModelGateway 与模型适配

ModelGateway 负责统一模型输出、响应校验、超时、可重试错误、Retry-After、模型调用事件及用量记录；ProviderRouter 选择具体 Provider。

协议需同时表达 `complete` 与 `stream` 能力。当前 DeepSeek 实现是非流式的；流式能力是目标设计，不宣称已实现。delta 只用于展示，完整消息、结束原因与 tool call 校验通过后才能进入执行和持久化链。

重试只覆盖允许重试的模型请求。流式失败不得把两次响应片段拼成一次成功输出，也不得重放已执行的工具。

## 8. 命令系统设计

### 8.1 命令与工具的区别

- Commands：用户显式控制系统，属于控制面。
- Tools：模型调用行动能力，属于行动面。
- 两者可以调用同一 Service，但共享授权与审计，不能互相绕过限制。

参考源码的 `/compact` 属于 local 命令，但会调用摘要模型。因此 local/prompt/dialog 描述命令的执行类型，不是“是否使用模型”的分类。

### 8.2 CommandSpec 与结果类型

CommandSpec 至少包含 `name`、`aliases`、`args_schema`、`kind`、`source`、`required_capabilities`、`permission`、`scheduling`、`visibility` 和 handler。

CommandResult 为联合类型：

- `DisplayResult`：直接展示的结构化查询结果。
- `ServiceResult`：管理服务操作结果。
- `SessionAction`：新建、切换、恢复、分支等请求。
- `ControlAction`：取消或任务控制。
- `TaskIntent / PromptEnvelope`：进入模型循环的任务。
- `CompactIntent`：专用压缩请求。
- `HostAction / DialogRequest`：宿主交互，不携带 React 或终端对象。

### 8.3 完整目标命令目录

| 类别 | 代表命令 | 负责模块 |
|---|---|---|
| 查询诊断 | `/help`、`/status`、`/context`、`/usage`、`/cost`、`/history` | StateStore、Context、Usage、Session、诊断服务 |
| 会话控制 | `/new`、`/clear`、`/resume`、`/fork`、`/rename` | SessionService |
| 运行控制 | `/compact`、`/cancel`、`/tasks` | QueryEngine、TaskManager |
| 配置权限 | `/model`、`/config`、`/permissions`、`/plan`、`/hooks` | Config、Permission、Plan、Hook 服务 |
| 提示型命令 | `/review`、`/explain`、`/test`、`/skill-name` | Prompt 展开、QueryEngine |
| 扩展管理 | `/mcp`、`/lsp`、`/plugin`、`/skills`、`/agents` | 扩展管理服务 |
| 环境产物 | `/workspace`、`/files`、`/diff`、`/artifacts`、`/remote` | Workspace、Artifact、Remote 服务 |
| 宿主交互 | `/exit`、登录/退出登录、主题和界面命令 | 各宿主；Web 身份由后端处理 |

上述为目标功能目录，不代表全部已经实现或所有宿主均适用。缺失能力应被过滤或返回明确 unavailable，不建立假成功 handler。成本价格不可用时，`/cost` 返回不可估算，而不是伪造金额。

### 8.4 三条典型路径

```mermaid
flowchart LR
    Input["用户命令"] --> Dispatcher["解析 / 注册 / 权限 / 调度"]
    Dispatcher --> Status["/status：只读服务"]
    Dispatcher --> Compact["/compact：CompactIntent"]
    Dispatcher --> Review["/review：TaskIntent"]
    Status --> Display["DisplayResult"]
    Compact --> CompactEngine["QueryEngine.compact"]
    CompactEngine --> Summary["CompactionManager / 摘要提交"]
    Review --> Submit["QueryEngine.submit"]
    Submit --> Loop["QueryLoop / Model / Tools"]
```

`/clear` 清除有效上下文视图，不物理删除审计日志。`/exit` 在 CLI 结束交互，在 Web 关闭当前连接；不终止共享 Worker，也不隐式取消所有后台任务。

### 8.5 命令调度规则

查询状态与取消可在活动 Run 中使用。compact、clear、模型切换等写操作必须经过会话写入闸门，在安全边界执行或返回明确 busy。

未知 Slash 命令直接报错，不能悄悄当普通文本送给模型。敏感命令参数不得进入公开日志。所有命令携带 request_id，写请求需要去重与审计。

## 9. StateStore 与数据所有权

### 9.1 明确 StateStore 的位置

`state/state_store.py` 属于行为与状态层，提供 `select(selector)`、`dispatch(action, expected_revision)`、`subscribe(listener)`。

它提供可订阅快照与读模型，不负责模型循环、写入会话日志、审批裁决、任务执行或数据库事务。

### 9.2 单一事实来源

| 状态 | 权威写入者 | StateStore 的角色 |
|---|---|---|
| messages、summary、revision、恢复检查点 | SessionService + Repository | 展示摘要与版本，不复制完整 Transcript |
| 当前 Step、取消信号、待结算批次、资源句柄 | QueryEngine/QueryLoop 的 RunContext | 接收安全的运行进度投影 |
| 有效配置与权限模式 | ConfigService / PermissionService | 只读当前配置和模式视图 |
| Task DAG、结果引用、前后台状态 | TaskManager + 任务 Repository | 任务查询与订阅视图 |
| allow/deny/ask、审批决策、Plan 状态 | PermissionService / ApprovalService | 审批与模式视图 |
| 能力注册、连接健康状态 | CapabilityAssembler / 各集成管理器 | 带 revision 的能力与连接视图 |
| 全局 Run 租约、用户授权、快照与产物版本 | Backend + Worker | 不覆盖其权威状态 |
| 面板、滚动、选中项 | 当前 UI 宿主 | 不进入共享业务 StateStore |

Reducer 只执行合法 Action 的状态变换，不做 I/O、权限判断、模型调用或副作用。配置更新先由 ConfigService 校验，审批先由有权限的 ApprovalService/后端裁决，再更新投影。

### 9.3 提交与恢复顺序

1. 所属 Service 校验请求和 revision。
2. 提交可恢复的事实；失败则不能发布成功状态。
3. 发布带 owner revision 的状态变化。
4. StateStore 按版本应用变化，订阅者读取新快照。
5. 跨 Worker 恢复时从 Session、Task、Approval 等事实重建 Store，而不是反序列化带资源句柄的整份 Store。

事件传递丢失通过重新加载事实和 revision 对账修复，不依赖观察者恰好收到每条通知。

## 10. 工具、权限与计划模式

### 10.1 工具链路

ToolSpec 包含 schema、来源、执行能力、只读/副作用标记与并发约束。ToolRegistry 负责注册与可见性；ToolScheduler 负责批次调度；ToolExecutor 负责单调用执行与结算。

统一链路：

`schema → prepare → Policy → Approval（需要时）→ recheck → execute → bound result → settle`

工具可见性过滤不是执行授权。执行前仍需验证权限、能力撤销和工作区约束。批准后文件指纹变更必须停止，不能沿用旧预览写入。

只读工具可在明确标记后受控并发，副作用工具默认保序；即使完成顺序不同，结果按原 call_id 顺序提交。第一阶段可以保留串行执行策略，但不能省略 Scheduler 协议。

### 10.2 权限模型

权限评估同时考虑宿主授权范围、用户策略、Run/Agent 配置、工作区范围、工具与资源规则。限制组合只收窄，不允许 Skill、Hook 或子 Agent 自行提权。

`allow / deny / ask` 由 PermissionService 返回，ApprovalService 处理需要交互的请求。Web 审批的最终决策由后端校验身份并持久化；Runtime 不绕过它创建第二份独立权威审批。

### 10.3 Plan 与 Hooks

Plan 是权限与会话状态机，不是 Prompt 布尔开关。进入计划态后限制写入；退出计划态需要批准并显式切换，拒绝则仍留在计划态。

`/plan` 和 Plan Tools 使用同一服务。HookRunner 覆盖 PreRun、PreTool、PostTool、Stop、PreCompact/PostCompact 等生命周期事件；Hook 不能改变授权上限或绕过拒绝。

## 11. 上下文、记忆与压缩

PromptComposer 组合基础指令、领域 Profile、用户/项目规则、Git/日期、记忆、当前环境、模式和 Skill 展开内容。ContextProvider 返回来源、范围、信任与版本信息，外部内容不能提升为系统授权。

ContextManager 负责预算和有效上下文视图；CompactionManager 负责摘要。预算包含 system、instructions、tools、history、summary、输出预留及实际 usage 校准。

自动处理保持“裁剪 → 摘要 → 一次受控溢出恢复”的行为。手动压缩与普通任务共用 Session 写锁、ModelGateway、UsageLedger 和提交服务，但不进入普通工具循环、不追加虚假的 task 消息、不导出文件。

摘要与裁剪变换先提交再应用；保留完整工具消息组，避免产生 orphan tool result。Memory 管理与 Transcript 分离，不能以记忆文件替代会话恢复日志。

## 12. 任务、子 Agent 与领域配置

TaskManager 管理任务 ID、父子关系、状态机、结果引用、前后台选择、取消与资源生命周期。task_id、run_id、session_id、tool_call_id 和 attempt_id 具有不同语义，不混用。

AgentTool、TaskOutput/TaskStop 与 `/tasks`、`/cancel` 调用同一 TaskManager。TaskManager 通过 AgentRunnerPort 请求运行子 Agent，装配根创建隔离的子会话及 QueryEngine，行为层不直接 import 核心实现。

子 Agent 独立 Transcript、取消 scope、能力与预算，权限不得超过父级。父任务结束时的子任务处理必须明确：等待、移交受管理后台或取消；不能留下无 owner 的进程。

UsageLedger 记录每次模型调用，摘要也计入。父任务汇总子任务时采用调用标识去重，不能同时累加同一 usage 的父级汇总和子级原始记录。

Coding、Research、Personal 以 Profile 表达 Prompt、Tools、Skills、Model 和权限组合，不创建三套 Runtime。

## 13. 扩展能力与能力快照

| 模块 | 职责与接入方式 |
|---|---|
| MCP | 连接、认证、发现、调用、资源读取、重连；映射成 ToolSpec/ContextProvider |
| LSP | 工作区初始化、索引、诊断、查询与关闭；经统一工具协议暴露 |
| Skills | 解析 frontmatter、建立索引、按需展开；生成 PromptCommand 或请求子 Agent |
| Plugins | 校验 manifest，贡献 Tool、Command、Skill、Hook 与集成配置；加载失败隔离 |
| Agents / Profiles | 定义可复用角色与领域配置，不接管 Loop |
| Remote | 传输 UserRequest、RunEvent 和 ControlAction；只开放宿主支持且获授权的操作 |

CapabilityAssembler 发布 `CapabilitySnapshot`：tools、commands、context_providers、agent_definitions、hooks 与 revision。

初始装配和后续能力刷新必须原子发布。活动 Run 不使用“一半旧、一半新”的注册表；新增能力在安全 Step 边界整体应用，权限撤销在每次执行前即时检查。

扩展名称使用来源命名空间，重复注册明确报错或要求显式选择。内置管理命令不可静默被插件覆盖。未实现模块的 capabilities 关闭，不能装配假实现。

## 14. 事件、工作区与 OmniAssistant 特有能力

### 14.1 三种记录分离

| 记录 | 用途 | 不替代 |
|---|---|---|
| Session Journal | 恢复会话事实和上下文转换 | Run 执行轨迹、Worker 回执 |
| Run Trace | 模型、工具、审批、压缩和终止的私有执行轨迹 | 会话权威状态 |
| Worker Receipt | 重复投递时重发结果与公开事件，不重做任务 | Session Journal、后端事务 |

EventPublisher 先写需要可靠记录的事件，再通知非关键订阅者。私有模型输入、完整工具输出、凭据等不直接进入公开事件。

### 14.2 工作区统一协议

Local、Agent-env 和评测 Docker 实现统一 WorkspacePort，封装读写、搜索/枚举、命令、导出和关闭。具体执行安全逻辑在适配实现，不在 QueryLoop 中判断“当前是哪种沙箱”。

成功 task 才执行正常产物导出；压缩或查询不能为导出创建沙箱。取消和异常都必须等待清理确认，未知执行结果不得静默回落到本地执行。

### 14.3 Web 与后端边界

保留任务认领、attempt_id、续租、快照校验、Web 审批、公开投影、回执去重、产物发布和文件版本推进。

RuntimeResult 描述 Runtime 的执行结果，不等于后端 Run 已结算。Worker 继续发布 receipt；后端在公开事件齐备、租约和审批校验通过后推进文件版本。

取消需经 RunControlPort 到达运行时。失去租约后停止新副作用，清理和对账后再完成回传；不能由 Runtime 自行覆盖后端业务状态。

## 15. 一次任务的执行与终止

```mermaid
sequenceDiagram
    participant Host as 宿主 / Application
    participant Engine as QueryEngine
    participant Session as SessionService
    participant Loop as QueryLoop
    participant Model as ModelGateway
    participant Tool as ToolScheduler / Executor
    Host->>Engine: submit(TaskIntent)
    Engine->>Session: acquire + 恢复与版本校验
    Engine->>Loop: RunContext + 有效 Transcript 访问端口
    loop 每个 Step
        Loop->>Model: 上下文预算通过后的请求
        Model-->>Loop: 完整、校验后的响应
        alt 包含工具调用
            Loop->>Tool: schema / policy / approval / execute
            Tool-->>Loop: 按调用顺序的完整批次结果
            Loop->>Session: commit_batch(assistant, results)
        else 最终文本或限额
            Loop->>Session: 提交有效消息 / 终止事实
        end
    end
    Loop-->>Engine: LoopOutcome
    Engine->>Engine: task 成功导出，等待资源清理
    Engine->>Session: 提交结束事实并释放写入权
    Engine-->>Host: RuntimeResult / 事件
```

终止条件包括 stop、输出长度上限、Step/预算上限、用户取消、模型错误、日志错误、上下文超限、工作区失败和未知副作用。

取消必须是协作式信号，不是“收到 cancel 就宣布 cancelled”。最终状态、原始执行错误和清理错误应明确区分；清理/日志失败不得被正常完成覆盖。异常优先级在契约测试中固定。

副作用与本地日志无法保证跨系统原子性，因此不承诺任意工具的 exactly-once。工具已执行但提交不明时，记录不确定性并要求恢复检查，禁止自动重放。

## 16. 从现有实现到目标模块的映射

| 现有代码 | 目标位置 | 处理方式 |
|---|---|---|
| `runtime.py` | `runtime/`、ModelGateway、SessionService | 删除旧类与入口，按职责重建 |
| `models.py` | `contracts/` 与各领域包 | 公共值类型和领域状态拆分 |
| `cli.py` | `entrypoints/cli.py`、Application、Commands | 删除硬编码命令分支，切换新接口 |
| `worker/main.py` | Web 入口与 transport adapter | 保留分布式规则，迁移运行接口与契约 |
| `worker/protocol.py` | transport/trace 的投影、回执与校验 | 按职责拆分，保持公开安全与去重 |
| `context/` | ContextManager、PromptComposer、CompactionManager | 复用预算/裁剪算法，去除对旧 Session 结构的耦合 |
| `tools/base.py`、`executor.py` | Tool 协议、Registry、Scheduler、Executor、Permissions | 保留可靠性，拆清调度与授权 |
| `session_store.py` | SessionService + JournalRepository | 保留恢复逻辑，事实提交与具体文件 I/O 分离 |
| `events.py` | EventPublisher + TraceSink + UsageLedger | 可靠事件、观察者和公开投影分离 |
| `providers/deepseek.py` | `services/api/` | 迁移模型协议转换，统一 Gateway |
| `execution.py`、`adapters/agent_env.py` | WorkspacePort + workspace adapters | 统一 Local/沙箱/评测生命周期 |
| 评测 Agent | Evaluation 入口与 Profile/Workspace | 不再依赖旧 AgentRuntime |

Java、前端与数据库是否修改由新契约决定，不再预设“零改动”。新状态机、命令 API、事件版本或持久化字段需要变化时，同步完成消费者和 schema 迁移。

## 17. 实施阶段与范围估算

### 17.1 核心重构阶段 A

| 阶段 | 主要交付 | 估计 |
|---|---|---:|
| 契约与依赖设计 | 新类型、状态机、事件/存储版本、边界测试 | 1–2 人日 |
| 主干、状态、会话 | QueryEngine/Loop、RunContext、StateStore、SessionService | 3–5 人日 |
| 命令与权限 | 完整协议、基础内置命令、审批和计划接口 | 2–4 人日 |
| 宿主与数据迁移 | CLI/Worker/评测、新消费者、离线导入或封存 | 2–4 人日 |
| 回归与端到端 | 可靠性、Web 链路、取消与恢复验证 | 2–3 人日 |
| **合计** | **核心破坏式重构** | **10–18 人日** |

估计基于熟悉仓库、已有测试环境、单人执行，属于规划区间，不是承诺工期。核心范围约 30–45 个生产文件、8–15 个测试文件，包含拆分与新建；明确文件级清单后再收敛。

阶段 A 至少实现基础查询、会话、压缩、取消、配置/权限命令与真实状态视图；对未实现的扩展建立完整协议及禁用能力标识。

### 17.2 完整扩展阶段 B

分别实现 MCP/LSP、Skills/Plugins、Plan/Hooks、Task/多 Agent、Remote 与领域工具。每项使用本文既定边界独立验收，不重新修改主干去容纳某个特例。

全部扩展的工期不包含在 10–18 人日中；需明确平台范围、服务协议和产品功能后分别估算。模型流式展示与工具并发也应独立验收，不用新能力掩盖重构回归。

## 18. 一次切换、存量数据与回退

1. 固定新请求、事件、Session Journal 和 Worker Receipt 的 schema_version，制定离线导入或封存方案。
2. 在切换前停止新任务入队，drain 活动 Run；仍存在未知副作用的 Run 先对账，不自动补跑。
3. 在用户确认影响范围并完成备份后执行存量数据迁移；保留可恢复的旧数据备份。
4. CLI、Worker、评测和必要的后端/前端统一切换新协议，部署中只有一套 Agent Loop。
5. 新 Runtime 只读新 schema；旧数据解释逻辑只存在于离线迁移器，不进入在线兼容分支。
6. 回退采用停止入队、drain、恢复匹配版本的代码与数据快照后整体重启，而不是同时跑旧/新 Runtime。

已执行的外部副作用不能通过代码回退撤销。回退不能简单恢复旧日志后重放写文件、Shell 或外部工具；需要保留迁移后的执行证据并逐项对账。

## 19. 验收标准

### 19.1 架构验收

- 无旧 AgentRuntime 引用、旧 API 转发、双运行时及兼容包。
- Runtime 不依赖 UI、具体模型、数据库、MQ 或插件实现。
- Commands、Tools、Context、State、Permissions、Sessions、Tasks、Events 各自有契约和 owner。
- StateStore 在行为与状态层；消息历史只有一个权威可变来源。
- 所有设计中的扩展有接入协议、能力标识和明确生命周期。

### 19.2 行为与安全验收

- `/status`、`/context` 不启动工具循环；`/compact` 正确计摘要用量，不导出；`/review` 进入统一循环。
- 命令覆盖适用宿主，未知/禁用命令明确拒绝，敏感参数脱敏。
- 活动 Run 中查询/取消可用，写命令通过会话闸门，取消不因写锁死锁。
- 截断或非法模型响应不执行工具；重试不重放副作用。
- 审批后复检、拒绝、不确定结果、取消补齐和调用顺序均有测试。
- 崩溃尾记录、旧 revision、提交失败和恢复告警可验证。
- Stream delta 不执行半个 tool call；并发只读结果仍按协议顺序提交。
- 子 Agent 权限、预算、结果和资源生命周期隔离。

### 19.3 端到端验收

覆盖 CLI 交互/单次、评测归档和 Web 全链路：输入快照 → 认领续租 → 审批 → 文件变更 → 公开事件 → 导出 → receipt → 后端文件版本结算 → 重连重放。

同时覆盖重复投递、Worker 失联、审批超时、取消、日志故障、沙箱清理失败和产物缺失。后端结算不得早于事件齐备，重复消息不得触发工具重做。

### 19.4 已有验证与限制

前期对旧实现执行了九组离线测试，共 96 项通过；另有评测适配器测试 1 项通过，合计 97 项。这只是旧行为基线，不代表新架构已经验证通过。

未执行真实付费模型与完整分布式服务栈联调。新实现完成后必须重新运行测试，并补足新命令、状态机、扩展和端到端覆盖。

## 20. 待在实现阶段冻结的事项

- 新事件流、RuntimeResult 与 CommandResult 的具体序列化 schema。
- QueryEngine 的事件/结果返回形式，以及 Stream 失败与重新请求策略。
- Journal/Task/Receipt 的新版本与离线导入规则。
- 配置生效边界、模型切换后的消息转换或会话分支策略。
- Task 后台移交、预算分摊、子会话与工作区隔离粒度。
- 完整扩展的产品范围与阶段 B 工期。

这些事项需要契约设计与实现验证，不通过保留兼容层回避。最终判断标准是：**入口统一，主干单一，行为模块独立，状态所有权明确，扩展通过协议接入。**
