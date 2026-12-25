# Agent Runtime 设计

## 1. 目标与范围

Agent Runtime 接收一次任务，在会话中组织模型输入、调用模型、执行工具并保存结果，直到模型给出最终回复或触发停止条件。命令行、Web 任务执行进程和评测共用这条执行主干。

| 使用者 | 主要诉求 |
| --- | --- |
| 用户 | 连续提问时保留必要上下文，工具操作经过授权，失败原因可解释 |
| 调用 Runtime 的程序 | 提交任务、接收进度、处理审批和取消、取得统一结果 |
| 工具与模型适配维护者 | 通过稳定边界接入，不修改执行循环的基本规则 |
| 项目维护者 | 能判断历史是否可信、中断后能否继续、文件副作用是否已确认 |

优先保证工具调用协议完整、上下文预算可控、历史可恢复和不明副作用不被自动重做。Runtime 返回执行结果，Web 后端还需核验事件与文件，才能确定全局最终状态。

### 1.1 范围

本模块覆盖单次任务执行、上下文管理、工具授权与调用、会话持久化和资源收尾。Web 身份、调度、配额和最终业务结算由后端及任务执行进程负责；未实现的扩展能力见第 8 章，相关风险见第 7 节。

### 1.2 约束

| 约束 | 影响 |
| --- | --- |
| Python 异步执行 | 模型和工具采用异步调用，取消需等待工具结算与资源收尾 |
| 当前接入 DeepSeek 非流式模型接口 | 一次请求返回完整响应；模型需支持原生工具调用 |
| 每个运行时实例最多一个活动任务 | 并发任务由调用方安排多个实例；同一会话另有文件写锁保护 |
| 工具批次串行执行 | 同一响应中的工具按顺序完成，不并行修改文件 |
| 会话以追加日志持久化 | 先保存历史转换，再改变内存视图；压缩不覆盖旧记录 |
| 本地、沙箱和评测环境 | 经 ExecutionWorkspace 统一接入，具体隔离与文件交付语义由适配器负责 |

模型协议、执行结果及工作区接口见[接口契约](contracts.md)。当前不包含多 Agent、插件等扩展。

## 2. 模块职责与边界

### 2.1 完整目标架构

下图沿用原重构方案的完整目标架构，包含当前主干和待建设能力。第 3–7 节描述当前运行规则；各目标模块的功能、设计及实现范围见第 8 章。图中出现某项能力不表示已经实现。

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

| 层次 | 职责 | 边界 |
| --- | --- | --- |
| 入口与装配层 | 宿主接入、依赖装配和输入路由 | 不自行保存第二份消息历史，不承担工具执行和模型重试 |
| 运行时主干层 | 会话与任务编排、步骤循环、临时执行状态和资源收尾 | 不直接依赖终端界面、消息队列、数据库或插件加载实现 |
| 行为与状态层 | 命令、工具、上下文、状态投影、权限、会话、任务和事件规则 | 各模块维护自身事实，跨模块通过明确接口协作 |
| 扩展与服务 | 提供模型与工作区服务，注册工具、命令和其他扩展能力 | 不复制执行循环，不绕过权限，不直接修改会话历史 |

外围实现负责模型适配、文件与沙箱、日志、消息传输和产物交付，通过协议接入上述模块。共享契约不依赖具体宿主或基础设施。当前工具注册表在运行时创建时冻结，动态能力快照、任务 DAG 和多 Agent 等仍待实现。

### 2.2 外部协作与责任边界

| 通信方 | 交给 Runtime 的内容 | Runtime 返回或调用 |
| --- | --- | --- |
| 命令行 | 本地会话、问题、配置和审批交互 | 执行结果、进度、本地或沙箱文件操作 |
| Web 任务执行进程 | 后端认领的任务、会话、输入、配置及任务 ID | 公开进度的来源、审批回调、执行结果和导出目录 |
| 评测适配器 | 单题问题、检出目录和受限命令环境 | 文件修改及运行结果，最终评分由评测器负责 |
| 模型服务 | 指令、历史、摘要和工具定义 | 模型文本、工具调用及用量 |
| 工具与执行环境 | 已校验和授权的操作 | 文件内容、命令结果、产物与清理结果 |
| 持久化存储 | 会话转换及私有执行事件 | 历史恢复与排查证据 |

Runtime 不负责 Web 登录、用户数据归属、配额、消息队列和数据库任务结算。Web 任务执行进程负责把后端控制与 Runtime 接起来；Agent env 提供沙箱服务。命令行可以直接执行本地工具，因此权限与文件影响需要按所选环境理解。

### 2.3 部署与运行边界

Runtime 是 Python 库，运行在命令行、Web 任务执行进程或评测适配器内。模型 API、审批回调、会话仓库和执行环境由装配入口提供，无需单独启动 Runtime 服务。

| 入口 | 会话与指令 | 执行环境与持久化 |
| --- | --- | --- |
| 命令行 | 本地会话，可恢复；允许加载全局指令 | 本地工具或 Agent env，默认日志在工作目录内 |
| Web | 执行进程恢复会话，关闭全局指令 | Agent env；快照只读，产物和私有日志写入独立卷 |
| 评测 | 每题独立会话，关闭全局指令 | 临时代码检出和受限命令环境，由评测器管理生命周期 |

Agent env 在首次需要文件或已批准命令时创建沙箱，同一任务内复用，结束时关闭。每次访问沙箱执行接口前向管理服务取得路由。Runtime 所在进程必须能访问模型、管理服务及返回的沙箱地址，浏览器能打开页面不能证明这些连接可用。

默认模型 deepseek-flash、最大 80 步、模型超时 60 秒、工具超时 30 秒、最大输出 8192 tokens、可重试次数 2。调用方可按接口提供配置；Web 使用后端指定的模型和上下文限制。具体格式见[接口契约](contracts.md)。

### 代码阅读顺序

本节对应实现入口，正文中的子模块名称不要求与类名一一相同。

[CLI](../../src/omniassistant/entrypoints/cli.py) → [Dispatcher](../../src/omniassistant/commands/dispatcher.py) → [Application](../../src/omniassistant/application.py) → [QueryEngine](../../src/omniassistant/runtime/query_engine.py) → [QueryLoop](../../src/omniassistant/runtime/query_loop.py) → [ContextManager](../../src/omniassistant/context/__init__.py) → [ModelGateway](../../src/omniassistant/services/api/model_gateway.py) → [ToolExecutor](../../src/omniassistant/tools/executor.py) → [SessionWrite](../../src/omniassistant/sessions/service.py)。

[任务内状态](../../src/omniassistant/runtime/run_context.py)对应第 3.2 节的单次任务数据；[Web 任务执行入口](../../src/omniassistant/entrypoints/web_worker.py)负责对接后端；[Agent env 适配器](../../src/omniassistant/services/workspace/agent_env.py)负责沙箱协议。

## 3. 核心概念与状态

### 3.1 术语解释

| 术语 | 含义 |
| --- | --- |
| 调用方／宿主 | 运行 Runtime 的程序，例如命令行、Web 任务执行进程或评测适配器 |
| 会话（Session） | 多次任务共享的消息、摘要、指令和模型绑定 |
| 任务（Run） | 一次问题或手动压缩，与程序启动次数无关 |
| 步骤（Step） | 普通循环中的一次模型请求及其工具批次；最终纯文本回复也占一步 |
| 任务内状态（RunContext） | 当前任务的步数、待结算批次、最终文本与累计用量，每次任务新建 |
| 有效历史（Transcript） | 此刻供模型继续对话的消息视图，可能已清理或摘要 |
| 会话日志（Journal） | 保存历史转换的追加记录，用来重建有效历史，不覆盖旧消息 |
| 私有执行日志（Trace） | 记录模型和工具过程，供排查及事件重放，含不宜公开的内容 |
| 批次结算 | 将模型工具调用和对应工具结果配对保存，使后续模型请求协议完整 |
| 执行环境／工作区 | 工具操作的文件和命令环境，可以是本地或 Agent env 沙箱 |
| 结果不明 | 操作可能已发生，但缺少可信结果；与已确认执行失败不同 |

### 3.2 会话、任务与单步状态

会话跨多次提问存在；一次提问产生一个任务；一个任务可能包含多次模型请求。程序启动只是创建运行环境，不等于一次任务。

例如，“修改文件并验证”可经历：第一步模型读取文件，第二步模型写文件并运行测试，第三步模型根据结果回复。这是一个任务、三个步骤，下一次追问仍可使用同一会话。

| 状态 | 存续时间 | 负责方 |
| --- | --- | --- |
| 有效消息、摘要、指令、模型绑定及可用性 | 整个会话 | 会话管理与追加日志 |
| 当前步数、待结算工具批次、最终文本、累计用量 | 当前任务 | 任务执行状态，每次任务新建 |
| 活动异步任务与取消入口 | 当前运行时实例 | 生命周期管理 |
| 当前状态和步数的内存投影 | 当前实例 | 进度存储，不是恢复依据 |
| 用户、排队、租约、审批和全局终态 | Web 任务 | 后端；Runtime 不自行维护这些数据库记录 |

## 4. 关键执行流程

### 4.1 普通提问：读取文件并回答

1. 调用方创建或恢复会话，提交问题和运行配置。命令行可生成任务 ID，Web 沿用后端任务 ID。
2. Runtime 检查实例是否已有任务、会话是否可用、问题是否为空，以及模型是否支持工具调用。同一会话不能直接更换模型。
3. 创建执行事件记录与执行环境，取得会话写锁，确认内存历史与日志一致，保存任务开始及用户消息。
4. 上下文管理组合系统指令、会话指令、工具定义和历史，先检查预算，再请求模型。
5. 模型提出读取文件，工具执行模块校验参数和权限，执行读取并限制输出长度。
6. 将模型的工具调用及整批工具结果作为一次消息提交写入日志，再更新有效历史。
7. 下一步模型看到读取结果，返回不含工具调用的文本。保存回复，结束循环。
8. 普通任务成功后导出沙箱文件，等待环境清理，记录结果与结束事实，释放会话锁。调用方显示结果，或交后端结算。

### 4.2 写入审批与工具结算

工具执行顺序为：校验参数、权限初判、预检操作、权限复判、必要时调用审批、权限与预检复查、执行入口复查、执行、限制结果长度、记录结果。明确拒绝在预检前返回，避免为了展示被禁止的操作而创建沙箱或上传文件。当前工具为读取文件、搜索代码、写入文件和执行命令。

预检用于生成可审批的操作内容。写文件以完整文件指纹检查既有内容；审批等待期间文件变化，重新预检发现差异后返回冲突，避免按照旧预览覆盖新内容。命令接受参数列表，默认不通过 shell 解释。

读取和搜索通常允许，写入与命令需要审批。审批交互由调用方提供：命令行询问用户，Web 由执行进程转给后端。模型不能通过回复文本绕过权限判定。

一批工具串行执行。取消时为尚未完成的调用补齐取消结果，以保持调用与结果配对；若批次尚未结算就遇到不可恢复故障，会话标记为不可直接继续。

### 4.3 自动上下文管理与手动压缩

1. 每步请求前估算输入预算。达到阈值时，先缩短较旧且较大的工具输出，保留参数摘要、头尾和状态。
2. 仍需缩减时，选择较早的完整消息组，调用模型生成结构化摘要，保留近期消息。
3. 清理和压缩先追加会话日志，再替换当前有效历史；原消息仍保存在之前的日志记录中。
4. 模型报告上下文超限且允许自动压缩时，最多进行一次受控压缩恢复，再次发送请求。

手动压缩使用同一会话锁与模型网关，不追加普通问题、不执行工具循环、不导出文件。摘要用量计入该次任务。摘要调用不计作普通工具循环步骤，因此任务步数与所有模型请求总数不总是一致。

### 4.4 取消与重新加载

调用方通过任务 ID 取消当前异步任务。Runtime 尽力结算工具协议，等待执行环境清理，再返回取消结果。命令行在任务执行期间不读取下一条命令，可通过终端中断取消；Web 由后端控制信号转交。

重新加载会话时重放日志。末尾不完整行被截去，未正常结束的执行标记为中断，下一次任务增加“先检查工作区”的提醒。这是恢复已保存历史，不是从崩溃的代码行继续运行，也不保证自动重做上次任务。

### 4.5 错误分类与停止条件

| 场景 | Runtime 行为 |
| --- | --- |
| 模型连接、限流和可重试服务错误 | 只重试模型请求，指数退避并结合 Retry-After |
| 非法模型角色、空响应、结束原因不匹配或重复工具调用 ID | 拒绝异常响应，不直接执行其中工具 |
| 模型输出被长度截断 | 以输出限制结束，不执行该响应中的整批工具 |
| 达到最大步数或上下文硬限 | 返回 limited，保留已确认历史及已经发生的副作用 |
| 工具参数、普通文件 I/O 错误或命令失败 | 形成工具错误结果，允许模型判断下一步 |
| 审批拒绝 | 形成 denied 工具结果，模型可继续回答 |
| 用户取消 | 结算工具协议、等待环境清理，返回 cancelled |
| 日志写入失败 | 停止后续动作，会话可能标记为不可用 |
| 沙箱命令结果不明 | 停止使用该环境，取消已知执行，不按普通错误自动重试 |
| 导出或清理失败 | 返回失败或恢复告警，不能报告普通成功 |

沙箱接口返回 HTTP 422 启动失败时，向模型说明可执行程序可能缺失，允许换可用工具重试，不据此判定整个沙箱没有外网。远程已确认超时与命令提交后失去结果也需要区别处理。

## 5. 接口与数据设计

### 5.1 调用与适配接口

| 接口 | 输入 | 输出或责任 |
| --- | --- | --- |
| 普通任务入口 | 会话、问题、运行配置及可选任务 ID | 执行结果、停止原因、用量与日志位置 |
| 手动压缩入口 | 会话、压缩重点、运行配置及可选任务 ID | 压缩后的有效历史与本次结果 |
| 取消入口 | 当前任务 ID | 对匹配的活动任务发出取消 |
| 模型适配 | 模型能力查询、完整模型请求 | 完整响应及用量，接受网关校验 |
| 审批回调 | 工具、参数、预检预览与执行信息 | 批准或拒绝，交互由调用方实现 |
| 执行环境 | 文件、命令、导出和关闭操作 | 本地或沙箱的执行结果 |
| 存储与观察者 | 会话转换和私有事件 | 先保存记录，再通知进度观察者 |

字段、方法签名及默认配置见[接口契约](contracts.md)。Runtime 不定义 Web HTTP 或 MQ 接口，这些由调用它的任务执行进程对接。

### 5.2 上下文数据与预算

模型输入包含系统 Prompt、AGENTS.md 指令、工具定义、历史与摘要。会话加载指令时，命令行可使用 `~/.omniassistant/AGENTS.md` 和项目工作目录的 AGENTS.md，总限 32 KiB。项目约定优先于全局约定，但仍受系统和审批规则约束。

当前长期记忆是用户维护的 AGENTS.md，不包含自动提取的用户画像、向量检索或跨会话记忆库。

预算以 JSON UTF-8 字节数约三分之一估算，并用模型实际输入用量校准。有效窗口取模型窗口与配置限制的较小值，再预留最大输出。输入硬限另留 1024 tokens；自动压缩阈值默认是可用输入空间的 0.8，近期保留比例默认 0.2。较旧工具输出超过 2048 字节时可被清理。

完整工具调用组不能被任意拆开。自动摘要若没有缩短内容则不采用；自动压缩失败会记录事件，若输入仍超出硬限，则以预算限制结束。手动压缩失败明确返回错误。

### 5.3 持久化与恢复数据

| 记录 | 内容与用途 | 是否作为恢复依据 |
| --- | --- | --- |
| 会话追加日志 | 开始、消息批次、工具结果清理、摘要及结束转换，格式版本为 1；含计划版本与状态 | 重放得到有效历史和计划视图；旧记录保留 |
| 私有执行日志 | 模型请求与响应、步骤、工具和上下文事件 | 用于排查及执行进程的公开事件重放，不自动重做工具 |
| 内存进度投影 | 任务 ID、状态、步数及修订号 | 仅供当前实例查询，不是持久状态仓库 |
| 执行进程完成回执 | 已完成任务及待重发结果 | 由 Web 执行进程用于重复投递恢复，不属于会话消息 |
| 后端公开事件及任务记录 | 用户可见过程与全局最终状态 | 由后端负责，不能替代 Runtime 的有效消息历史 |

事件先写私有日志，再通知观察者。观察者异常被隔离，不能替代审批决定。会话日志保存历史转换，不能与任意文件写入或远程命令组成一个原子事务。

## 6. 关键决策与取舍

### 6.1 关键选择与代价

| 问题 | 采用的策略 | 代价或限制 |
| --- | --- | --- |
| 三种入口执行逻辑容易分叉 | 调用统一执行入口，由调用方注入模型、审批、存储和执行环境 | 调用方仍要实现身份、调度或评分等外围职责 |
| 模型可能返回不合法工具请求 | 模型响应校验、工具参数校验、授权、执行和结果限长分层处理 | 多层校验需区分普通工具错误与基础设施故障 |
| 历史不断增长 | 先清理旧工具输出，再摘要较早历史，保留完整工具调用组 | 摘要消耗模型用量，也可能遗漏细节 |
| 进程退出后丢失对话 | 追加日志与会话单写锁，加载时重放 | 日志与外部操作不能构成同一事务 |
| 中断后重复工具产生副作用 | 对结果不明的批次停止直接继续，要求检查执行现场 | 不能把所有失败都自动重试 |

### 6.2 跨模块决策与变更影响

[执行主干与 Web 结算边界](decisions/0001-runtime-and-service-boundaries.md)记录入口复用和宿主分工。Runtime 用追加日志保存上下文转换、用工具完整批次提交消息、对不明副作用停止重放。这些规则共同约束新增工具、并发执行与持久化改造。

如果后续引入并行工具、多 Agent 或数据库会话仓库，应先说明会话写锁、工具结果顺序及恢复协议如何改变，再实施迁移。

## 7. 验收与风险

### 7.1 验收场景与验证入口

| 场景 | 验收标准 |
| --- | --- |
| 模型返回多个工具调用 | 串行执行，调用与结果完整配对后写入历史 |
| 审批期间文件被修改 | 返回文件冲突，不按旧审批内容覆盖 |
| 明确拒绝与自动审批同时存在 | 不请求审批，不预检或执行被禁止的工具 |
| 等待批准期间策略发生变化 | 拒绝或使旧批准失效，不执行该操作 |
| Plan 中模型请求写入或命令 | 预检前拒绝，不触发审批，不修改文件或导出产物；读取和搜索仍可用 |
| 模型输出截断但包含工具调用 | 整批工具均不执行，结果为输出限制 |
| 历史达到压缩阈值 | 先清理再按需摘要，保留调用组边界，日志可重放出相同有效历史 |
| 用户取消时仍有待执行工具 | 补齐取消结果，完成环境清理后返回 |
| 写日志失败或远程命令结果不明 | 不继续执行依赖动作，不自动重放不明副作用 |
| 同会话被两个实例同时写入 | 单写锁拒绝冲突，不混写日志 |

现有测试以 test_runtime、test_context、test_tools、test_agent_env、test_boundaries 和 test_runtime_migration 为主。回归入口为 `uv run pytest -q`；Web 还需验证审批、取消与后端结算链路。

### 7.2 风险与技术债务

| 风险或缺口 | 当前边界及后续方向 |
| --- | --- |
| 工具副作用与日志存在故障窗口 | 对结果不明情况停止继续；不能承诺完全可复现或恰好执行一次 |
| 执行环境的底层能力不同 | 接口统一不等于隔离、路径策略和原子写入能力完全一致；真实环境仍需验收 |
| Python 会话默认用户为 local | CLI 默认 local；Web Worker 从已认证的任务认领结果注入真实用户 ID，资源访问仍由 Backend 授权 |
| 上下文 token 为估算，摘要可能丢失细节 | 保留原始日志并用真实用量校准，硬限仍可能触发 |
| 进度存储只含少量内存状态 | 未投影配置、权限或审批，不应当作完整任务服务 |
| 扩展机制尚未实现 | 无完整命令规格、动态配置编辑、能力刷新、任务 DAG、子 Agent、MCP/LSP、插件、Hooks或 Remote |

仓库中的 humanizer 是开发文档协作 Skill，产品 Runtime 当前不加载 Skills。命令行斜杠命令由自身分发，Web 不经过这条命令路径。

## 8. 详细设计

本章按第 2.1 节的四层架构展开。模块名称用于说明职责；实现可以由多个文件共同承担，也可以尚未拆成独立类。“已实现”指具备本文所述功能；“部分实现”会列明已有能力与缺口；“待实现”仅保留职责占位，不代表已经提供可调用接口。

### 8.1 入口与装配层

本层核心功能：入口预热 -> 配置与环境解析 -> 能力装配 -> 进入交互或执行模式

#### 8.1.1 宿主入口：CLI / REPL、Web Worker、Headless / Evaluation

功能：把不同使用场景转换为统一的任务或压缩请求，并处理各自的身份、审批交互和结果交付。

| 入口 | 设计与责任 | 当前实现 |
| --- | --- | --- |
| CLI / REPL | 解析启动参数、加载配置、创建或恢复会话；处理命令、终端审批与结果输出 | 已实现，支持单次任务与交互会话 |
| Web Worker | 领取后端任务、续租、加载输入与会话，将审批和取消转交 Runtime，保存回执并发布产物 | 已实现，Web 授权和最终结算仍由后端负责 |
| Headless / Evaluation | 非交互提交任务，由调用方提供工作目录、审批策略及命令环境 | 评测入口已实现；独立通用 Headless 入口待实现 |

三个入口共享执行主干。Web 消息不经过 CLI 斜杠命令解析；评测评分不属于 Runtime。入口退出、连接断开和任务取消是不同操作，不应混为同一个生命周期动作。

代码入口：[CLI](../../src/omniassistant/entrypoints/cli.py)、[Web Worker](../../src/omniassistant/entrypoints/web_worker.py)、[评测适配器](../../evaluation/agents/omniassistant_agent.py)。

#### 8.1.2 装配根：Bootstrap / CapabilityAssembler

功能：连接模型、工具、审批、会话仓库、执行日志及工作区实现，让运行时依赖协议而非具体基础设施。

当前为部分实现。装配根通过 `build_engine` 注入模型、工具注册表、审批回调、会话仓库和日志实现，调用方可以提供执行环境工厂与观察者。运行时创建时冻结工具注册表，禁止后续随意增删。

CapabilityAssembler 待实现。其职责占位为汇集工具、命令、上下文来源、Agent 定义及 Hooks，发布带版本的完整能力快照。动态刷新、命名空间冲突及权限撤销的处理尚未落地，当前不能依赖这些能力。

代码入口：[bootstrap.py](../../src/omniassistant/bootstrap.py)、[工具注册表](../../src/omniassistant/tools/base.py)。

#### 8.1.3 应用路由：Application / InputRouter

功能：根据输入类型选择普通任务、专用压缩或宿主操作，避免用户控制逻辑进入模型循环。

当前为部分实现。Application 接收已类型化的任务或压缩意图，分别调用统一执行入口。CLI 先由命令分发器区分普通文本、命令和压缩，再自行处理新会话、退出等宿主动作；Web 与评测由各自入口构造执行意图。

跨宿主 InputRouter、统一 UserRequest 和完整 CommandResult 联合协议待实现。当前不能假定所有宿主支持同一套命令，也没有把终端或 React 对象放入执行契约。

代码入口：[application.py](../../src/omniassistant/application.py)、[请求类型](../../src/omniassistant/contracts/requests.py)。

### 8.2 运行时主干层

#### 8.2.1 会话与任务编排：QueryEngine

功能：提供提交、压缩和取消入口，管理一次任务的开始、执行、收尾与结果生成。

当前主干已实现，主要设计如下。

- 接收会话、类型化意图及配置，检查活动任务、会话可用性、模型一致性和工具调用能力。
- 创建任务内状态、日志和执行环境，取得会话单写锁；普通问题进入循环，手动压缩走专用路径。
- 成功的 Execute 普通任务执行文件导出，Plan 跳过导出；取消和异常也进入环境清理，再保存结果并释放资源。
- 结果包含状态、停止原因、步数、用量、文本、错误、日志位置及导出和上下文报告。

每个实例最多一个活动任务。会话由调用方传入，可在后续任务或进程恢复时重建，不要求同一 Engine 对象永久驻留。取消通过匹配任务 ID 取消活动异步任务，不等待获取会话写锁。

执行配置已随请求携带不可变快照，工具表在装配时冻结；统一 CapabilitySnapshot 和能力版本仍待实现。Runtime 结果也不等同于 Web 后端已经完成结算。

代码入口：[query_engine.py](../../src/omniassistant/runtime/query_engine.py)。

#### 8.2.2 模型与工具循环：QueryLoop

功能：推进单个任务的 Step，决定继续调用工具还是结束。

已实现。每步先经过上下文预算检查，再通过模型网关取得完整响应。输出截断时结束且不执行工具；无工具调用时保存最终消息并完成；有工具调用时串行执行，先保存模型调用和整批结果，再更新有效历史，进入下一步。

循环使用会话提供的历史视图，不另外维护第二份权威消息。模型请求重试属于网关，审批属于权限服务，持久化属于会话提交，文件与命令副作用属于工具及执行环境。达到步数限制或发生取消、日志错误、环境错误时交由任务入口统一收尾。

代码入口：[query_loop.py](../../src/omniassistant/runtime/query_loop.py)。

#### 8.2.3 单任务临时状态：RunContext

功能：保存一次执行中会变化、但不应进入共享业务状态仓库的临时数据。

已实现当前所需字段：步数、待结算批次标志、最终文本和累计用量。每次普通任务或压缩都新建，历史消息仍由会话持有。普通及摘要模型调用的用量汇入该任务；待结算标志帮助判断异常后会话是否可以继续。

原方案设想的任务／会话标识、配置与能力快照、取消信号、事件端口和资源 scope 尚未全部收进 RunContext，目前分别由任务入口、会话及局部变量管理。它不包含数据库连接、界面对象或整份 StateStore。可恢复事实仍要交给所属模块保存，不能仅留在此对象中。

代码入口：[run_context.py](../../src/omniassistant/runtime/run_context.py)。

### 8.3 行为与状态层

#### 8.3.1 命令系统：CommandRegistry / Dispatcher

功能：处理用户显式控制请求。命令属于控制面，模型调用的工具属于行动面；两者不能互相绕过权限规则。

当前为部分实现。CLI 使用静态命令映射和分发器，普通文本返回任务意图，`/compact` 返回压缩意图，其他内置命令返回宿主动作。未知命令直接报错，不发送给模型。当前支持的命令清单见[接口契约](contracts.md)。

完整 CommandRegistry、CommandSpec 及其参数 schema、来源、能力要求、权限、调度和可见性字段待实现；显示、服务操作、会话动作、控制动作与交互请求的统一结果协议也待实现。查询命令在活动任务中可用等目标调度规则尚未普遍支持，当前 CLI 执行任务时不读取新命令。

代码入口：[dispatcher.py](../../src/omniassistant/commands/dispatcher.py)。

#### 8.3.2 工具系统：ToolRegistry / Scheduler / Executor

功能：注册模型可调用能力，管理批次顺序，并完成单次调用的校验、授权和结果结算。

已实现当前四类工具。注册表检查工具 schema 和重名，初始化后冻结；调度器串行执行批次，取消时补齐后续调用结果；执行器处理参数解析、预检、权限、审批、复检、执行、输出限长及结果事件。

工具预检返回预览与指纹。需要审批时，批准后再次预检并比较，发现变化则停止该操作。普通参数、文件或命令错误形成工具结果；日志和不确定环境故障上抛停止执行。模型工具调用和结果按原顺序交给会话提交。

目标中的来源命名空间、完整能力和并发约束元数据、受控只读并发待实现。当前不能因工具“可见”就跳过执行前的权限检查。

代码入口：[注册表](../../src/omniassistant/tools/base.py)、[调度器](../../src/omniassistant/tools/scheduler.py)、[执行器](../../src/omniassistant/tools/executor.py)。

#### 8.3.3 上下文与摘要：ContextManager / CompactionManager

功能：准备模型有效输入，管理预算、旧工具结果清理与历史摘要。

当前为部分实现。ContextManager 组合指令、工具与历史，估算输入并以实际用量校准，按“清理 → 摘要 → 一次受控溢出恢复”处理。手动压缩共用会话写锁、模型网关和用量汇总，不进入普通工具循环。

清理与压缩先写转换日志，再改变有效历史，保留工具调用组边界。预算、失败处理及长期记忆范围见第 4.3、5.2 节。摘要辅助逻辑位于 compaction 模块，尚未拆成原方案中的独立 CompactionManager 服务。

带来源、范围、信任与版本的 ContextProvider，以及 Profile、Skills 等统一 Prompt 组合待实现。当前 AGENTS.md 记忆与会话恢复日志分别维护，不能互相替代。

代码入口：[ContextManager](../../src/omniassistant/context/__init__.py)、[PromptComposer](../../src/omniassistant/context/prompt_composer.py)、[摘要逻辑](../../src/omniassistant/context/compaction.py)。

#### 8.3.4 状态投影：StateStore / Reducers / Selectors

功能：为调用方提供可查询、可订阅的进度视图，避免界面直接依赖其他模块内部可变对象。

当前为部分实现。StateStore 支持选择、派发、订阅及可选修订号校验。当前投影只有修订号、任务 ID、状态和步数，响应任务开始、步骤开始和任务结束事件；监听器异常被隔离。

消息及摘要归会话，临时批次和用量归 RunContext，Web 租约与审批归后端。StateStore 不复制完整 Transcript，不执行工具、写日志、裁决审批或承担数据库事务。当前更新逻辑位于 Store 内，尚未拆出独立 Reducers / Selectors 模块。

配置、权限模式、任务图和能力连接状态投影待实现。目标中应由各事实所有者提交成功后发布带版本变化，再重建投影；当前不能把 Store 当作这些服务已经存在的证明。

代码入口：[store.py](../../src/omniassistant/state/store.py)。

#### 8.3.5 权限与审批：PermissionService / ApprovalService

本模块管理工具操作的授权与审批，并约束 Plan 的只读运行和确认执行。配置、权限判定、工具审批和计划确认分别承担以下职责。

| 模块 | 负责 | 输出 |
| --- | --- | --- |
| ConfigService | 合并、校验并固定任务参数 | 生效配置及逐字段来源 |
| PermissionService | 组合工具、宿主、用户、任务规则及模式限制 | allow / ask / deny、策略修订号及判定来源 |
| ApprovalService | 为 ask 操作等待宿主决定，检查审批期限与返回值 | 本次工具调用的审批结果 |
| PlanService | 保存计划版本，核验确认条件并绑定执行任务 | 计划状态、失效原因和执行关联 |
| ToolExecutor | 在执行前落实权限、审批和预检复查 | 工具结果或拒绝原因 |

##### 职责与调用架构

```mermaid
flowchart TD
    Sources[默认值、宿主配置、用户及任务选项] --> Config[ConfigService：合并、校验、冻结]
    Config --> Snapshot[本次 Run 配置快照：值与来源]
    Snapshot -.运行参数.-> Executor[ToolExecutor：参数校验与预检]
    Tool[模型工具调用] --> Executor
    Host[宿主、用户、任务和工具规则] --> Permission[PermissionService：权限判定]
    Mode[任务模式：Plan / Execute] --> Permission
    Executor --> Permission
    Permission --> Deny[deny：返回拒绝结果]
    Permission --> Allow[allow]
    Permission --> Ask[ask]
    Ask --> Approval[ApprovalService：审批请求与决定]
    Approval --> UI[CLI 交互 / Web 后端审批]
    UI --> Decision{是否批准}
    Decision -->|拒绝或超时| Deny
    Decision -->|批准| Recheck[重新检查权限及预检指纹]
    Allow --> Recheck
    Recheck --> Execute[工具执行 → ExecutionWorkspace]
```

工具执行按图中的流程授权：deny 直接拒绝，allow 进入执行前复查，ask 等待宿主审批。ToolExecutor 在预检前、审批前后和执行入口检查权限，批准后重新预检并比较指纹。CLI 提供终端交互，Web 后端负责用户授权、审批决定及持久化，评测使用自身审批回调。计划版本确认是独立控制流程，规则见下文。

##### 配置来源与生效时间

配置分为连接配置和执行配置。API Key、服务地址及访问令牌由宿主读取，保留在连接对象中；它们不进入执行配置快照。执行配置包含模型、thinking、上下文窗口、压缩参数、步数、超时、输出及文件大小限制。

| 入口 | 来源与优先级 | 冻结和生效时间 |
| --- | --- | --- |
| CLI | 默认值 → 宿主默认值 → 指定的 .env → 进程环境变量 → 显式 CLI 参数 | 启动时解析；每次提交携带不可变快照。REPL 内不动态修改配置 |
| 评测 | 默认值 → 宿主配置 → 指定的 .env → 进程环境变量 | 每题启动适配器时解析，提交后固定 |
| Web | 默认值 → Backend 环境变量；模型由会话绑定，窗口和上下文限额由模型目录提供 | Backend 启动时读取环境变量；提交 Run 时读取当前模型目录并保存完整快照。Worker 认领后使用该快照 |
| 直接调用 Runtime | 调用方传入 RunConfig，可附带 ResolvedConfig 来源信息 | 提交时固定；未提供来源时，各字段记为 caller |

CLI 的宿主默认步数为 20，Web 和评测默认 80。配置服务支持可信调用方传入用户设置和单次请求覆盖，Web 不提供这些字段的编辑接口。Web 请求不能任意覆盖执行配置；AGENTS.md、模型回复和工具输出也不是配置来源。模型目录的窗口与限额独立于通用环境参数，Worker 不用自己的同名环境变量覆盖新任务快照。

ConfigService 输出 ResolvedConfig，包含不可变 RunConfig 和每个字段的来源；序列化格式为 schema_version、values、sources。CLI 的 /config 展示这份结果。字段按白名单合并，未知字段、非法类型或越界值在执行前拒绝；权限、自动审批与凭据不属于可合并字段。

生效规则：

- 修改 .env 或环境变量后，CLI／评测需重新启动，Backend 需重启或重建容器。Settings 只读显式指定的文件，不修改进程环境，也不向父目录寻找配置。
- 管理员修改模型目录后，仅影响之后提交的任务；已排队和执行中的任务保持原配置。同一会话仍绑定原模型。
- Web 配置快照保存在 runs.config_snapshot 的 runtime_config 内，同一记录保存模型价格。私有 Trace 的 run.started 与会话 Journal 的 started 记录保存本次配置快照。
- 兼容旧任务时，若仅有模型快照，Worker 使用旧默认规则，读取 thinking 时标记来源为 legacy_worker。新格式缺字段、版本不支持或与模型字段冲突时直接拒绝，不能悄悄回落到默认值。
- 会话恢复重放消息，不自动重新执行旧任务。新提交的任务使用当前解析结果，旧快照留作排查证据；重试失败模型请求仍使用同一任务配置。

例如，任务 A 提交时上下文限额为 200000，随后管理员改为 300000：A 即使仍在排队也使用 200000，新任务 B 使用 300000。修改 Backend 的步数环境变量要重启服务后才影响新提交的任务。

##### 权限规则组合

权限规则由可信宿主装配，PermissionService 判定时不调用界面，也不记录用户批准。只有 ask 进入 ApprovalService；自动审批也必须经过这条路径。

| 规则来源 | 接入方式 | 作用范围 |
| --- | --- | --- |
| 工具 | requires_approval 基础要求 | 写入和命令始终至少为 ask；读取和搜索默认为 allow |
| 宿主 | PermissionService 的 host_rules；三个入口从 OMNIASSISTANT_PERMISSION_RULES 装配 | 当前运行时；Web 配置放在 Worker 环境中 |
| 用户 | 可信宿主注入 user_rules | 当前运行时；Web 不提供用户规则编辑或持久化接口 |
| 任务 | TaskIntent.permission_rules，使用不可变元组 | 仅本次 Run，不带入下一次提问；Web 不接受任务规则字段 |

规则字段为 tool、decision、environment。tool 支持完整工具名或单独的星号，environment 支持 local、sandbox、evaluation 或星号；省略 environment 表示全部环境。只匹配工具与环境，不按路径或命令文本推断授权，不提供文件级 ACL。Workspace 原有路径和隔离限制继续生效；若要禁止 Agent 修改文件，必须同时考虑写入工具和命令工具。

组合规则为 deny 优先于 ask、ask 优先于 allow，按全部匹配项计算，与列表顺序无关。任一明确拒绝都停止操作；没有拒绝但任一来源要求确认时进入审批；其余才直接允许。allow 不会取消其他来源的拒绝、询问或工具基础审批要求。自动审批也只处理 ask，无法放行 deny。

例如，在 .env 或进程环境中将 OMNIASSISTANT_PERMISSION_RULES 配置为 JSON 数组：`[{"tool":"execute_command","decision":"deny","environment":"sandbox"}]`。重启 Worker 后，沙箱命令会直接得到 policy_denied；即使用户已打开自动审批，也不会生成这次工具审批。CLI 的 /permissions 可查看装配后的规则。规则内容独立于 RunConfig，不允许通过普通任务配置、AGENTS.md 或模型回复覆盖。

##### 审批有效性、变更与失败

审批只覆盖一次工具调用的原始参数、预检内容及策略修订号。每次请求生成独立 approval_id，私有日志与 Web 审批记录沿用同一标识；不同工具调用不复用旧批准。交给审批回调的参数是深拷贝，回调修改它不会改变实际执行参数。批准后需要重新检查：

- 当前为 deny：返回 denied / policy_denied，不执行工具。
- 策略修订号变化，或原本 allow 的操作在执行前变成 ask：返回 denied / approval_stale。需要重新发起工具调用并取得新决定，不在执行器内部循环弹出审批。
- 预检内容或文件指纹变化：返回 file_conflict，不按旧预览覆盖文件。
- 等待超过审批期限，或批准后在预检、执行入口等待期间过期：返回 timeout / approval_timeout，不执行工具。
- 回调拒绝、异常或返回非法结果：不能进入工具执行，按下表区分原因。取消继续传播并结算取消结果，不转成普通审批拒绝。

ApprovalService 将宿主返回的 bool 或 ApprovalDecision 归一为 ApprovalOutcome，不以字符串、数字等真值代替明确批准。等待和批准的有效期使用进程内单调时钟检查；expires_at 使用 Unix 秒传给宿主展示和 Web 后端，不从历史日志恢复可执行授权。

| 场景 | 工具结果 | 运行规则 |
| --- | --- | --- |
| 用户拒绝 | denied / approval_denied | 保持当前文件，模型可解释或提出新操作 |
| 审批等待到期、迟到批准或执行前过期 | timeout / approval_timeout | 与工具执行的 tool_timeout 分开，不执行操作 |
| 回调或审批服务连接失败 | error / approval_unavailable | 不公开异常中的凭据或连接细节，不自动放行或自动重试审批 |
| 回调返回非法类型 | denied / approval_invalid_response | 不将未知结果当作批准 |
| 用户取消 | cancelled | 传播取消，完成批次结算与资源收尾 |
| 审计日志失败 | 停止任务 | 不能当作普通网络故障继续执行 |

默认审批期限为 300 秒；可信宿主可通过 QueryEngine 的 approval_timeout_s 注入。Web 沿用 Worker 的 APPROVAL_TIMEOUT_SECONDS（默认 300，范围 1–3600），同时约束本地等待和后端截止时间。该期限属于宿主审批控制，不是模型可覆盖的 RunConfig 字段；工具执行超时仍由 tool_timeout_s 控制。

approval.resolved 记录用户或宿主的结果及 approval_id；批准随后因策略、文件或期限变化而不能使用时，追加 approval.invalidated 和原因。Web 后端保留“用户曾批准”的事实，工具结果说明实际未执行的原因，不能把用户批准直接当作工具已执行。后端通过到期扫描、幂等处理和冲突检查维护审批状态；到期或取消后的迟到批准返回 409。

宿主可通过 PermissionService.replace_rules 替换宿主或用户规则。变更后修订号递增，已经在等待的批准失效；任务规则在提交后不变。内置入口在启动时加载环境配置，不提供远程热更新接口。检查落实到工具执行入口，不保证中止或回滚已经开始的命令，也不承诺跨进程原子撤权。

每次 Run 开始时将权限规则和修订号写入私有 Trace 的 permissions；各检查点追加 permission.evaluated，记录工具、阶段、决定、来源及修订号。拒绝原因通过 tool.finished 进入 Web 公开事件，不公开完整策略。恢复历史不会恢复旧授权，新任务按当前宿主策略判定。

##### Plan 只读执行

Plan 模式让 Agent 先读取和分析，再输出用户可审阅的实施计划。它适合范围不清、改动较大或需要先确认方案的任务，可以在写文件前明确影响范围和验证方法。

Plan 使用不可变的 TaskIntent.mode，取值为 plan 或 execute，默认 execute。它由可信宿主选择，不放入可合并的 RunConfig，也不从 AGENTS.md、用户问题或模型回复推断。一次 Run 内保持不变，没有模型可调用的退出 Plan 工具。

Runtime API、CLI 和 Web 均可选择 Plan 模式。命令示例：`uv run omniassistant --workspace ./ --mode plan "分析文件修改方案，只输出计划"`。该进程中的后续普通提问也使用 plan；/status 和 /permissions 展示模式。新启动或恢复会话时仍需显式传入 --mode plan，历史模式只用于审计，不覆盖本次宿主选择；已有待确认计划时，直接 Execute 会被阻止，必须明确确认版本。Web 在输入框选择下一条模式，后端提交时固定，Worker 按认领结果构造执行意图；评测入口仍默认 execute。

执行限制由三处落实：

1. PromptComposer 使用独立 Plan 系统提示；本次模型请求只包含 read_file、search_code 的工具定义。回复应包含拟改内容、影响文件、风险和验证步骤，不写计划文件、不声称测试已执行。
2. PermissionService 将模式限制作为权限下限；ToolExecutor 在预检前独立检查工具白名单。写文件、执行命令以及未列入白名单的新工具均返回 denied / plan_read_only，不请求审批。宿主 allow、自动审批或模型伪造调用不能放宽此限制；读取和搜索仍受宿主、用户及任务的其他规则约束。
3. QueryEngine 用继承只读约束的 PlanningWorkspace 包装本次执行环境，同时采集读取依赖。包装器允许读取、存在性检查和枚举，拒绝写前读取、写入、命令预检和命令执行；即使某个读取工具误调用写接口，也会被阻止。成功的 Plan 不导出文件产物，包装器的 export 也返回 None，结束时仍关闭底层环境。

全部模型命令都被拒绝，包括 cat、true、测试命令和所谓“只读脚本”。这里限制的是模型工具操作：会话日志、锁、必要的沙箱输入上传及环境清理继续由宿主执行。Agent-env 的搜索仍通过适配器固定的 find 枚举文件，这不开放模型指定 argv 的命令执行能力。包装器约束经 Workspace 的操作，不替代进程或容器隔离，也不授权任意 Python 插件绕开接口直接操作文件。

Plan 沿用普通模型循环、工具结果配对、预算、压缩和取消流程。私有 run.started、权限快照及 Journal 的 started 追加 mode，日志版本保持为 1；加载历史不会自动恢复可执行权限。最终计划保留为助手回复，并由 PlanService 在环境清理成功后追加计划版本记录；有无法核验的输入时标为 invalidated，不允许确认。

实现入口：[模式契约](../../src/omniassistant/contracts/modes.py)、[只读环境](../../src/omniassistant/services/workspace/read_only.py)、[Plan 验收](../../tests/test_plan_mode.py)。

##### 计划确认与执行切换

计划生成后结束本次 Plan Run，不占用等待确认的活动任务。PlanService 管理计划版本；QueryEngine 提供确认执行入口；SessionWrite 在同一会话写锁内追加计划记录和状态。自动工具审批不触发计划确认，计划确认也不代替工具审批。

| 数据 | 内容与归属 |
| --- | --- |
| PlanRef | plan_id 与正整数 version，必须指定确切版本 |
| PlanVersion | 正文、生成 Run、所有者、上下文修订号与摘要、指令／运行配置／权限摘要、读取依赖、状态和执行 Run ID |
| Session.plans | 从 Journal 重建的版本视图，旧版本保留；不是第二个持久仓库 |
| RunResult.plan / plan_status | 本次生成或确认的版本引用和计划状态；不代表工具已经执行成功 |

同一会话的计划沿用 plan_id，重新生成或修改正文时 version 递增。pending 表示等待确认；用户拒绝后为 rejected；输入、上下文或旧版本失效时为 invalidated。确认成功的一次 Journal 追加同时保存 approved 和 execution_run_id，绑定独立的新 Execute Run。拒绝或已使用的版本不能修改后继续复用，新计划必须有新版本。

确认和执行流程：

1. 可信宿主提交 ConfirmPlanIntent，明确给出 PlanRef。确认只接受当前会话的最新 pending 版本，检查所有者、会话可用性和该版本是否已被执行任务占用。
2. 在会话单写锁内，检查输入环境标识、上下文版本及摘要、指令、RunConfig 和权限规则摘要。运行配置变化也需要重新生成计划，不静默使用新配置执行旧计划。
3. 重新读取 Plan 实际访问过的文件并比较完整内容指纹；重新枚举访问过的目录并比较文件名集合；重查记录过的存在性。读不到、枚举被截断、证据超限或没有任何读取证据时，不批准执行。该依赖集合覆盖 Plan 的实际读取，不能声称未读取的整个仓库都被冻结。
4. 校验通过后，先追加 approved 与新 execution_run_id，再向同一会话追加新 Run 的开始和执行请求。执行请求正文取自持久化的指定版本，不接受调用方另传一段替代计划。普通“继续执行”不能绕过未确认、被拒绝或已失效计划。
5. ConfirmedPlanWorkspace 在首次写入或模型命令前再检查依赖、指令、配置和权限；确认后文件又发生变化时停止 Run。进入实际修改后，沿用原有工具审批、文件指纹和取消规则，不拿原始快照反复否定本次任务自己的修改。

输入核验受 tool_timeout_s 限制，单文件复核上限为 16 MiB；每类证据最多 4096 项，并保留底层枚举限制。若 Plan 已发生读取错误或前后读到不同内容，生成的版本直接失效。输入环境标识绑定本地根目录，或 Agent-env Manager 与输入根目录，或评测根目录与镜像名；不保存连接密钥。

| 情况 | 行为 |
| --- | --- |
| 提交旧版本、未知版本或其他所有者的版本 | 拒绝，不请求模型，不创建执行副作用 |
| 文件、目录清单、指令、配置、权限或上下文变化 | 持久化 invalidated，返回 plan_stale，要求新计划 |
| 重复确认、并发确认或旧进程视图 | 已消费版本拒绝复用；会话锁和日志长度校验阻止第二次执行 |
| 确认后、首次修改前输入变化 | 停止 Run，保留外部修改，不执行依赖旧输入的操作 |
| 确认已落盘后崩溃，或后续工具失败／拒绝 | 执行 ID 仍占用该版本，禁止自动重试副作用；重试需新计划版本 |
| 生成计划后手动压缩或重新发起 Plan | 原待确认版本失效，不能按旧上下文执行 |

计划确认校验不能锁住整个文件系统，也不能证明模型的每个动作都符合计划正文。首次修改后的并发变化仍需工具指纹检查和用户审批处理；对结果不明的操作不承诺恰好执行一次。

CLI 在同一交互会话中支持以下命令，也可通过 --resume 恢复后使用：

| 命令 | 作用 |
| --- | --- |
| /plan | 查看最新计划及状态；可加 PLAN_ID VERSION 查看历史版本 |
| /revise-plan PLAN_ID VERSION NEW_TEXT | 修改待确认正文，生成新版本，旧版本失效 |
| /reject-plan PLAN_ID VERSION | 拒绝指定待确认版本，不调用模型 |
| /approve-plan PLAN_ID VERSION | 明确确认版本并提交新 Execute Run；即使当前 CLI 以 --mode plan 启动，该次确认任务也独立使用 execute |

例如，先用 `uv run omniassistant --execution local --mode plan "分析项目并提出修改计划"` 生成计划，输出会给出 ID、版本和状态；再用 `uv run omniassistant --execution local --resume last "/plan"` 审阅，最后用同样的 --resume 与 `/approve-plan PLAN_ID VERSION` 确认。确认时保持生成计划时的模型、运行配置和执行环境一致。若会话里有未执行或已失效计划，想改为无关任务，应新建会话；不能把普通问题当作默认确认。

完整计划及依赖保存在 Journal；Web 通过公开投影与确认接口接入，不从数据库投影重建执行证据。Journal 兼容和回退规则见[数据模型](data-model.md)。实现及验收见 [PlanService](../../src/omniassistant/plans.py)、[依赖采集与执行前校验](../../src/omniassistant/services/workspace/plan_inputs.py)、[计划确认测试](../../tests/test_plan_confirmation.py)。

##### 宿主交互、取消与重连

CLI 的 /config 展示执行值及来源；/status 区分下一条普通输入模式与最近任务模式，并展示所选执行环境、配置和最新计划状态。/plan 查看指定版本正文，/approve-plan 只确认该版本。恢复会话读取历史状态，启动参数决定下一条普通输入模式，不恢复旧工具授权。

Web 输入框提供“执行”和“规划（只读）”选项，选择保存在当前标签页的草稿中。页面顶部显示最近任务的实际模式，可展开查看提交时固定的配置和来源。模式选择不改变正在运行或已排队的任务；API Key 和服务连接信息不展示。

计划卡展示版本、正文、待确认／已确认／已拒绝／已失效状态、失效原因及是否已绑定执行任务。用户点击“确认 vN 并执行”才向版本确认接口提交；自动工具审批不代替这一步。拒绝只改变计划状态，不调用模型；补充要求后重新规划生成新版本。

Web 的职责分工如下：

- Backend 保存 session_plans 公开投影和已认证的决定。确认时锁定会话，检查版本、状态、文件基础版本和当前配置，以幂等请求键创建独立 Execute Run 并绑定该版本。重复确认复用同键结果或返回冲突，不创建第二个执行任务。
- Worker 使用真实用户 ID 恢复会话，将确认引用转换为 ConfirmPlanIntent。Journal 中的依赖校验仍由 Runtime 完成；私有证据缺失时不能放行。确认任务复用规划时的确切输入快照，重新规划可继承上一版规划输入及附件，不把 Plan 输入发布为会话成功版本。
- 页面重新连接时重读会话、计划和任务详情，再按事件序号补读。未完成同步时禁用新提交和计划决定；连接断开不会取消任务，也不会重新发送确认。确认响应丢失时保留请求键并刷新服务端状态。
- 停止先提交取消请求，展示“正在停止”，最终状态由后端返回。已绑定执行任务的版本保持占用；取消、失败或中断后标记失效，不能重新执行同一版本。Runtime 取消路径同步追加计划失效记录；排队取消等未进入 Runtime 的决定在后续任务认领时同步。

存储与接口字段见[数据模型](data-model.md)及[接口契约](contracts.md)。前端状态与重连规则见[前端设计](frontend.md)。

##### 代码与验证入口

代码入口：[配置服务](../../src/omniassistant/configuration/service.py)、[Backend 配置快照](../../backend/src/main/java/com/omniassistant/RunConfiguration.java)、[权限与审批服务](../../src/omniassistant/permissions/service.py)、[审批协议](../../src/omniassistant/permissions/protocol.py)。配置回归见 [test_configuration.py](../../tests/test_configuration.py)，权限回归见 [test_permissions.py](../../tests/test_permissions.py)，审批生命周期见 [test_approval_lifecycle.py](../../tests/test_approval_lifecycle.py)，Web 自动审批及到期边界见 [test_service_stack.py](../../tests/test_service_stack.py)。

#### 8.3.6 会话提交与恢复：SessionService / Transcript

功能：维护有效历史及其持久记录，控制单写和中断恢复。

已实现当前提交与恢复链路，由 Session、SessionWrite 和 JournalRepository 分工承担，尚未形成统一命名的 SessionService 外观。Session 保存有效消息、模型绑定、指令及可用性；写入服务取得仓库单写锁、校验日志长度与内存版本，追加开始、消息、压缩和结束转换。

底层仓库处理文件锁、追加落盘、格式校验和重放。日志末尾不完整时截去尾行并标记中断，下次任务提醒检查执行现场。批次未结算或清理失败等情况可使会话不可直接继续。重放只恢复已提交事实，不重做外部工具。

会话分支、完整跨服务检查点与数据库仓库不是当前能力。相关日志与副作用故障窗口见第 5.3、7.2 节。

代码入口：[会话对象](../../src/omniassistant/sessions/transcript.py)、[提交服务](../../src/omniassistant/sessions/service.py)、[日志仓库](../../src/omniassistant/infrastructure/persistence/journal.py)。

#### 8.3.7 任务管理：TaskManager

待实现。职责占位：管理父子任务、任务状态、结果引用、前后台归属、取消和资源生命周期，通过 AgentRunnerPort 请求子 Agent。后端已有的 Web Run 调度不能视为该模块已实现；子任务运行、预算与权限隔离需后续单独设计。

#### 8.3.8 事件与用量：EventPublisher / UsageLedger

功能：记录执行事实并通知观察者，汇总模型用量，支撑排查与结果展示。

当前为部分实现。RunEvents 生成带版本和序号的私有事件，先写日志再通知观察者；观察者失败不授权、不中断或重复工具。Web 执行进程单独筛选公开事件、保存完成回执并交后端，不直接公开完整模型请求。

模型网关记录请求、响应或失败，任务内状态汇总已返回响应的用量，摘要调用也计入。会话日志、私有轨迹、执行进程回执和后端事件保持用途分离。

独立 UsageLedger、按模型调用 ID 去重的持久账本及父子任务用量汇总待实现，当前不能将累计值理解为完整计费账本。

代码入口：[事件发布](../../src/omniassistant/events.py)、[私有日志](../../src/omniassistant/infrastructure/trace/jsonl.py)、[公开投影与回执](../../src/omniassistant/infrastructure/transport/worker_protocol.py)。

### 8.4 扩展与服务

#### 8.4.1 模型网关与适配：ModelGateway / Provider

功能：把执行主干与具体模型协议隔开，统一超时、校验、重试及调用事件。

当前完整响应链路已实现。Provider 提供模型能力和 complete 接口，DeepSeek 负责请求与消息格式转换；ModelGateway 校验响应角色、工具调用 ID、内容与结束原因，按可重试错误及 Retry-After 退避。重试只针对模型请求，不重新执行已完成工具。

ProviderRouter 与 stream 协议待实现。原方案要求流式片段只用于展示，必须取得完整且校验通过的消息后才能执行工具或提交历史；该规则保留为后续实现约束，当前无模型流式输出。

代码入口：[ModelGateway](../../src/omniassistant/services/api/model_gateway.py)、[DeepSeek](../../src/omniassistant/services/api/deepseek.py)、[模型契约](../../src/omniassistant/contracts/messages.py)。

#### 8.4.2 执行环境：Workspace 协议

功能：统一文件、命令、导出和关闭操作，让工具通过同一接口使用本地、Agent env 或评测环境。

##### 当前实现

LocalWorkspace、AgentEnvWorkspace 和 EvaluationWorkspace 已统一接入 ExecutionWorkspace。入口选择工厂，QueryEngine 为每个任务创建对象，所有文件与命令工具经该对象执行；工具不再判断 execution 是否存在，评测不再替换命令工具。

Plan 在选定环境外套 ReadOnlyWorkspace，执行约束见第 8.3.5 节；环境的输入准备和关闭行为继续保留。

LocalWorkspace 管理本地文件与进程；EvaluationWorkspace 组合本地文件访问和受限 Docker 命令；二者复用 ProcessRunner 收集输出、限制执行时间及清理进程组。Agent env 保留 HTTP 适配、惰性创建与远程结果校验。

本地直接修改文件、沙箱导出产物、评测收集 Git diff 的交付差异仍保留。当前完成离线回归及 HTTP／Docker 调用桩验证，真实 Docker、Agent env 和 Web 服务栈需在可用环境继续验收。

##### 统一后的调用架构

```mermaid
flowchart TD
    CLI[CLI 入口] --> Assembly[装配：选择执行环境]
    Web[Web Worker] --> Assembly
    Eval[评测入口] --> Assembly

    Assembly --> Local[LocalWorkspace]
    Assembly --> Remote[AgentEnvWorkspace]
    Assembly --> Evaluation[EvaluationWorkspace]

    Assembly -->|注入选定的 Workspace 工厂| Engine[QueryEngine]
    Engine --> Loop[QueryLoop]
    Loop --> Scheduler[ToolScheduler]
    Scheduler --> Executor[ToolExecutor：校验、审批、复检]

    Executor --> Read[ReadFile]
    Executor --> Write[WriteFile]
    Executor --> Search[SearchCode]
    Executor --> Command[ExecuteCommand]

    Read --> Port[ExecutionWorkspace 统一接口]
    Write --> Port
    Search --> Port
    Command --> Port

    Port -.本次选定的实现.-> Local
    Port -.本次选定的实现.-> Remote
    Port -.本次选定的实现.-> Evaluation

    Local --> LocalFS[本地文件系统]
    Local --> LocalProc[本地进程]

    Remote --> API[Agent env HTTP 接口]
    API --> Sandbox[远程沙箱]

    Evaluation --> Checkout[本地临时检出目录：文件操作]
    Evaluation --> Docker[受限 Docker：命令执行]

    Engine -->|成功时导出，结束时关闭| Port
```

装配根根据入口配置选择工厂，QueryEngine 在本次任务中创建并持有一个实现对象，再通过 ToolContext 传给工具。图中三种实现表示可选项，不是依次尝试的执行路径；远程失败不能自动回落到本地执行。

##### 职责划分

| 模块 | 负责 | 边界 |
| --- | --- | --- |
| 入口与装配 | 选择环境，提供根目录、上传及导出要求、连接配置和执行控制 | 具体适配器由外围装配，不让 QueryLoop 按环境分支 |
| QueryEngine | 创建本次 Workspace，成功普通任务调用导出，所有结束路径等待关闭 | 不实现本地进程管理、Docker 参数或 Agent env HTTP 请求 |
| ToolExecutor | 参数 schema、权限、审批前预检和批准后复检、工具结果结算 | 环境切换不改变授权规则 |
| 文件与命令工具 | 文本解码、行号、搜索匹配、指纹比对、diff 和模型可读结果 | 文件访问与进程执行交给 Workspace，不直接操作底层环境 |
| Workspace 实现 | 路径与文件访问、底层写入、命令执行、输出收集及资源清理 | 不决定模型下一步、不裁决用户审批、不直接改会话历史 |

ToolContext 中用于工具执行的 Workspace 对象始终存在，本地模式也显式注入 LocalWorkspace。Session 中的本地路径仍可用于指令、日志或上传源文件，不能把它等同于沙箱中的执行目录。

##### 三种实现与接口语义

| 实现 | 文件操作 | 命令执行 | 文件交付与资源 |
| --- | --- | --- | --- |
| LocalWorkspace | 在指定本地根目录内读写、枚举，保留路径检查和临时文件替换逻辑 | 本地子进程，保留环境变量筛选、输出上限和进程组清理 | 修改直接生效，本轮不额外复制导出；关闭只回收所持资源，不删除用户目录 |
| AgentEnvWorkspace | 通过 Worker 文件接口操作沙箱副本 | 提交远程命令并校验执行事件 | 保留惰性创建、输入上传、显式导出及 Web 变更输入文件导出；结束时删除沙箱 |
| EvaluationWorkspace | 读写本地临时检出目录 | 将同一目录挂载到受限 Docker，保留现有禁网及容器限制 | 保留文件修改供评测器收集 Git diff；回收命令容器，检出目录由评测器管理 |

协议包含路径归一化、命令目录预检、读取、写前读取、存在性、写入、枚举、命令、导出和关闭，具体签名见[接口契约](contracts.md#executionworkspace)。共同规则如下。

- 文件路径和命令工作目录使用相对路径。各实现负责根目录边界、符号链接、文件类型和大小检查；本地根目录路径不作为远程文件地址传递。既有禁止访问和传输的路径规则需要保留并逐项核对，不能在迁移时意外放宽。
- read 返回受限字节内容，tools 负责文本解释；files 明确列表是否截断，搜索工具不能把部分枚举报告为完整结果。
- exists 只有确认不存在时才返回 false。权限不足、远程不可访问或列表不完整必须报错，不能据此允许新建文件。read_for_write 返回旧文件字节，确认目标可新建时返回 None；write 接收 expected_hash 和文件大小限制，并在底层写入前再次核验。
- 写入继续保留旧内容指纹、审批后复检和写入前检查。底层写入方式由适配器负责，不能因接口统一而丢失本地原有的临时文件写入与替换逻辑，也不宣称所有环境都支持原子条件写入。
- command 接受 argv、相对 cwd、超时和输出上限，返回统一的退出码、stdout、stderr 和截断标记。默认不启用 shell，保留现有工具权限与审批流程。
- 环境标签继续区分本地与隔离执行，供 Prompt、审批预览和日志使用。统一接口不意味着本地命令获得沙箱隔离。

##### 生命周期、失败处理与验收

1. 创建任务时取得 Workspace 对象；Agent env 可继续延迟到首次工具操作才创建实际沙箱。
2. 工具通过统一接口执行。Web 的租约和取消检查仍由调用方控制并在适配器执行关键动作前落实，不能在迁移时丢失。
3. 成功普通任务调用 export；本地和评测可以返回无额外导出。压缩不为导出创建沙箱，Web 产物发布与后端文件版本结算继续由外围负责。
4. 成功、失败和取消均等待 close，关闭需支持重复调用。适配器回收自身持有的资源，不能删除调用方拥有的代码或快照目录。

普通文件或命令错误继续作为工具结果反馈；已确认超时与执行结果不明分别处理。超时和取消需停止并回收已知执行，不能只停止等待。远程写入或命令结果不明时停止继续使用该环境；导出或清理失败不得被正常完成覆盖，不自动重做不明副作用。

本轮验收覆盖三类环境的读、写、搜索和命令，以及路径越界、文件变化、输出截断、超时、取消和清理失败。相同工具应无需修改即可切换环境；评测无需专用命令工具；现有日志、审批、快照、回执及产物交付行为保持有效。迁移不改变业务数据库表或会话日志格式。

代码入口：[工作区契约](../../src/omniassistant/contracts/workspace.py)、[本地工作区](../../src/omniassistant/services/workspace/local.py)、[Agent env 适配器](../../src/omniassistant/services/workspace/agent_env.py)、[评测工作区](../../src/omniassistant/services/workspace/evaluation.py)、[进程管理](../../src/omniassistant/services/workspace/process.py)、[评测入口](../../evaluation/agents/omniassistant_agent.py)。

针对性验证见 [test_workspaces.py](../../tests/test_workspaces.py)；本地进程与 Agent env 故障回归分别在 test_tools、test_boundaries 和 test_agent_env 中。真实 Docker 验收在启动 Docker 后执行：

```sh
OMNI_WORKSPACE_DOCKER_TEST=1 uv run pytest -q tests/test_workspaces.py -k real_docker
```

验收默认使用 python:3.12 镜像，可通过 OMNI_EVAL_IMAGE 指定。此测试实际执行容器命令，并确认命令和文件工具使用同一检出目录。

#### 8.4.3 Skills

待实现。职责占位：解析 Skill 定义、建立索引、按需展开提示，接入命令或受控子 Agent。仓库开发所用 humanizer 不属于产品 Runtime 的 Skill 加载能力。

#### 8.4.4 Plugins

待实现。职责占位：校验插件清单，按来源命名空间贡献工具、命令、Skill、Hook 和集成配置，隔离加载失败。插件不能覆盖授权规则或静默替换内置管理命令。

#### 8.4.5 Agents / Profiles

待实现。职责占位：定义角色及 Coding、Research、Personal 的提示、工具、模型和权限组合，复用同一执行主干。子 Agent 执行依赖 TaskManager 与 AgentRunnerPort，不另建一套 Loop。

#### 8.4.6 MCP

待实现。职责占位：管理连接、认证、能力发现、调用、资源读取与重连，将外部能力映射到统一工具和上下文来源。

#### 8.4.7 LSP

待实现。职责占位：管理代码工作区、索引、诊断、查询和关闭，通过统一工具接口暴露能力。

#### 8.4.8 Hooks

待实现。职责占位：在任务开始、工具执行前后、停止和压缩前后运行受限回调，不提升权限、不绕过拒绝、不直接改写权威历史。

#### 8.4.9 Remote

待实现。职责占位：传递远程请求、事件与控制动作，只开放宿主支持且已获授权的操作。现有 Web Worker 传输适配不等于通用 Remote 模块。

#### 8.4.10 配置服务：ConfigService

已实现配置来源合并、字段校验及每次任务的不可变快照，规则见第 8.3.5 节。Settings 读取宿主连接参数和执行选项；ConfigService 生成带来源的 ResolvedConfig；RunConfig 保存执行值。Web 由 Backend 在提交时生成快照，Worker 严格恢复。动态编辑、用户配置持久化和状态投影仍待实现；活动任务不会跟随配置源变化。

代码入口：[Settings](../../src/omniassistant/config.py)、[ConfigService](../../src/omniassistant/configuration/service.py)、[RunConfig / ResolvedConfig](../../src/omniassistant/contracts/runs.py)。
