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

模型协议、执行结果及工作区接口见[接口契约](contracts.md)。当前支持单个只读子 Agent，尚不包含并行团队和插件等扩展。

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

外围实现负责模型适配、文件与沙箱、日志、消息传输和产物交付，通过协议接入上述模块。共享契约不依赖具体宿主或基础设施。当前工具注册表在运行时创建时冻结，动态能力快照、任务 DAG 和多 Agent 并行仍待实现。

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

仓库中的 humanizer 可由 CLI 显式选择为任务 Skill。Web 不加载服务器个人 Skills，也不经过 CLI 斜杠命令路径。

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

命令系统处理用户显式控制请求，统一命令定义、参数校验、结果和错误。应用路由区分普通任务、专用压缩、查询、计划控制与宿主动作。工具权限和审批仍由执行层落实。

##### 职责与调用架构

```mermaid
flowchart TD
    Input[CLI 用户输入] --> App[Application.handle：解析与路由]
    App --> Registry[CommandRegistry / CommandSpec：查找、参数与可用性校验]
    App --> Handlers[查询与控制处理器]
    Handlers --> Services[CommandServices：配置、权限、上下文、状态与计划]
    Services --> Runtime[Runtime 服务：落实状态与持久化规则]

    App --> Execution[任务 / 压缩 / 计划确认意图]
    Typed[Web / 评测：类型化请求] --> Execute[execute：统一执行路由]
    Execution --> Execute
    Execute --> Engine[QueryEngine]
    Engine --> Loop[普通任务：QueryLoop]
    Engine --> Compact[手动压缩：专用摘要路径]

    App --> HostAction[HostActionResult：新建、恢复、退出]
    HostAction --> Host[CLI：管理会话与进程]
    Handlers --> Result[CommandData / CommandError]
    Result --> Render[CLI：文本或 JSON 展示]
    Engine --> RunResult[RunResult：执行结果]
    RunResult --> Render
```

| 模块 | 职责与边界 |
| --- | --- |
| CommandSpec / ParameterSpec | 声明名称、说明、用法、类别、参数、宿主范围、会话与运行状态要求 |
| CommandRegistry | 保存内置命令规格，检查重名和定义错误，冻结后禁止追加；按宿主提供帮助清单 |
| Application | 接收文本或 CommandRequest，检查命令与参数，分流请求；为执行意图补全生效配置和模式 |
| 查询与控制处理器 | 通过 CommandServices 读取数据或请求状态变更，返回结构化结果，不打印、不执行模型工具循环 |
| RuntimeCommandServices | 将处理器需要的接口接到现有 Runtime 服务，不另建配置、权限或计划状态 |
| CLI 装配 | 加载配置，装配工具、权限、审批和执行环境，按需创建模型客户端并负责关闭 |
| CLI 交互 | 读取输入、展示结果；根据宿主动作创建或恢复会话、退出进程 |

内置注册表在 Python 导入 builtins 模块时构建并冻结，同一进程后续输入复用该表。帮助清单与参数规则使用同一份规格。Dispatcher 保留兼容分发接口；CLI 主流程由 Application 调用注册表解析，不依赖旧 CommandAction 分支。

##### 请求分类与参数校验

| 类别 | 示例 | 路由与副作用 |
| --- | --- | --- |
| 普通任务 | 修改 sample.txt 并验证 | 生成 TaskIntent，进入 QueryEngine 工具循环 |
| 专用压缩 | `/compact [关注点]` | 生成 CompactIntent；可能请求摘要模型，不进入普通工具循环 |
| 查询 | `/help`、`/status`、`/config`、`/permissions`、`/context` | 读取服务或只读视图，不调用模型、不新增 Run、不改写会话日志 |
| 控制 | `/plan`、`/exit-plan`、修改或拒绝计划 | 调用现有控制服务；状态变更沿用会话写锁和 Journal |
| 计划确认 | `/approve-plan PLAN_ID VERSION` | 生成 ConfirmPlanIntent，核验确切版本后创建独立执行任务 |
| 宿主动作 | `/new`、`/resume`（可选 ID 或 last）、`/exit` | 返回 HostActionResult，由 CLI 管理会话或进程 |

`/plan` 在执行模式下进入 Plan，在 Plan 模式下查看当前计划；`/plan PLAN_ID VERSION` 始终查询指定版本。`/exit-plan` 切换后续输入的模式，不执行计划。计划状态与确认规则见第 8.3.6 节。

参数在进入处理器前完成校验，包括必填项、参数个数、类型及取值范围。计划版本必须为正整数；`/revise-plan PLAN_ID VERSION NEW_TEXT` 的正文和 `/compact` 的关注点保留内部空格与换行。直接构造的 CommandRequest 也检查参数形状、宿主和状态，不能绕过文本解析的限制。CLI 忽略空白输入；直接提交空白文本返回 invalid_arguments，不创建任务。

##### 结果与错误

| 结果 | 内容与用途 |
| --- | --- |
| CommandData | command、data、message、mode_changed；承载查询数据、控制反馈及模式变更通知 |
| HostActionResult | command、action、selector；要求宿主新建、恢复或退出会话 |
| CommandFailure / CommandError | code、command、message、usage、reason；异常携带可序列化错误结果，reason 保留服务原因码 |
| RunResult | 沿用任务执行结果，包含状态、停止原因、用量及日志等信息 |

命令错误区分 unknown_command（未知命令）、invalid_arguments（参数错误）、unsupported_host（宿主不支持）和 unavailable_state（当前状态不允许）。已知但不可用的命令明确报错，不回落为模型任务。计划服务错误保留 plan_stale、plan_not_found 等原因；日志失败向上传播并停止 CLI，不能当作普通参数错误继续。

CLI 普通文本和 `--json` 展示使用同一份结果。单次命令的 JSON 结果与命令错误写入 stderr，任务的 RunResult JSON 写入 stdout；命令 JSON 不混入额外的人类提示。宿主动作完成后才报告成功，恢复失败返回 session_restore_failed。

##### 配置、权限与状态归属

- 配置查询读取 ResolvedConfig 的生效值和字段来源，不重新合并环境变量，不返回 API Key 或令牌。
- 权限查询读取 PermissionService 的规则、修订号和当前模式，区分宿主、用户及任务规则；规则快照不等于某次工具调用的最终判定。
- 状态查询组合服务提供的只读视图，不维护第二份会话、计划或任务事实。计划查询仅返回审阅字段，不公开依赖路径、指纹和内部摘要。
- 计划修改、拒绝、确认与模式切换调用现有服务，沿用版本校验、依赖核验、写锁和持久化；自动工具审批不能替代计划确认。
- Application 管理启动模式覆盖的生效与清除。宿主替换会话后通知 Application 重置覆盖规则，持久模式仍由会话 Journal 保存。
- CLI 查询和本地控制不创建模型客户端、不要求 API Key；实际执行前才检查模型连接配置，客户端在后续任务中复用，退出时关闭。

##### 宿主支持范围

| 宿主 | 输入与支持范围 |
| --- | --- |
| CLI | 支持注册表中的斜杠命令、Plan 交互及指定版本确认；任务执行期间不接收新命令，通过终端中断取消 |
| Web | 使用现有 HTTP 操作及类型化任务、压缩请求；聊天文本不解释为 CLI 命令，Plan 入口关闭 |
| 评测 | 直接提交类型化任务，使用评测配置与权限，不接入交互命令 |

命令注册不向其他宿主自动开放能力。Web 与评测共用 execute 执行路由，保留调用方指定的任务 ID、配置和模式；它们的身份、调度、取消与资源交付仍由各自入口负责。命令注册表不提供动态插件注册、运行中并发输入或配置编辑。

##### 代码与验证入口

实现入口：[命令规格与注册表](../../src/omniassistant/commands/registry.py)、[内置命令](../../src/omniassistant/commands/builtins.py)、[请求与结果契约](../../src/omniassistant/contracts/commands.py)、[处理器](../../src/omniassistant/commands/handlers.py)、[服务适配](../../src/omniassistant/commands/services.py)、[应用路由](../../src/omniassistant/application.py)、[CLI 装配](../../src/omniassistant/entrypoints/cli_bootstrap.py)及 [CLI](../../src/omniassistant/entrypoints/cli.py)。命令用法见[接口契约](contracts.md)。

验证覆盖命令重名与冻结、参数和错误分类、宿主可用性、查询零模型调用与日志不变、计划版本及依赖检查、会话新建与恢复、JSON 输出、模型客户端复用与关闭。测试入口为 [test_commands.py](../../tests/test_commands.py)、[test_command_handlers.py](../../tests/test_command_handlers.py)和 [test_application.py](../../tests/test_application.py)；Plan 与 CLI 兼容行为另由 test_plan_confirmation、test_plan_workflow、test_host_interaction 和 test_cli 覆盖。

#### 8.3.2 工具系统：ToolRegistry / Scheduler / Executor

功能：注册模型可调用能力，管理批次顺序，并完成单次调用的校验、授权和结果结算。

已实现当前四类工具。注册表检查工具 schema 和重名，初始化后冻结；调度器串行执行批次，取消时补齐后续调用结果；执行器处理参数解析、预检、权限、审批、复检、执行、输出限长及结果事件。

工具预检返回预览与指纹。需要审批时，批准后再次预检并比较，发现变化则停止该操作。普通参数、文件或命令错误形成工具结果；日志和不确定环境故障上抛停止执行。模型工具调用和结果按原顺序交给会话提交。

目标中的来源命名空间、完整能力和并发约束元数据、受控只读并发待实现。当前不能因工具“可见”就跳过执行前的权限检查。

代码入口：[注册表](../../src/omniassistant/tools/base.py)、[调度器](../../src/omniassistant/tools/scheduler.py)、[执行器](../../src/omniassistant/tools/executor.py)。

#### 8.3.3 上下文与摘要：ContextManager / CompactionManager

功能：准备模型有效输入，管理预算、旧工具结果清理与历史摘要。

ContextManager 组合系统指令、环境说明、项目规则、已选 Skill、工具和历史，按来源报告预算占用，支持工具结果清理、历史摘要和一次受控溢出恢复。ContextProvider 负责提供来源内容，任务快照固定正文与版本。

##### 职责与调用架构

ContextProvider 提供一类上下文，ContextAssembler 汇集来源并生成任务快照，ContextManager 负责实际模型输入及预算。Skill 的解析和选择由第 8.4.3 节负责；清理与摘要继续复用现有实现。

```mermaid
flowchart TD
    Startup[宿主启动与装配] --> Providers[注册 ContextProvider]
    Startup --> Catalog[SkillCatalog：解析、索引与版本]
    Input[用户问题与显式 Skill 选择] --> App[Application：生成任务请求]
    App --> Engine[QueryEngine：开始任务]

    Providers --> Assembly[ContextAssembler：组装本次上下文]
    Catalog --> Selection[SkillSelection：校验选择]
    Engine --> Selection
    Selection --> Assembly
    System[系统与模式指令] --> Assembly
    Rules[全局及项目规则] --> Assembly
    Env[执行环境与可用工具说明] --> Assembly

    Assembly --> Snapshot[RunContextSnapshot：来源、正文与版本]
    Snapshot --> Context[ContextManager：预算、清理与摘要]
    History[会话历史与当前问题] --> Context
    Context --> Request[ModelRequest]
    Request --> Loop[现有模型工具循环]
    Loop --> Permission[现有权限、审批与 Workspace]
    Snapshot --> Journal[会话记录与私有上下文快照]
```

##### 来源与生效时间

| 来源 | 内容与边界 |
| --- | --- |
| 系统指令 | 宿主提供的行为约束及 Plan / Execute 说明 |
| 全局和项目规则 | 现有 AGENTS.md；项目规则优先于全局规则，不能覆盖系统约束与权限 |
| 环境与能力说明 | 由实际 Workspace、模式和可用工具生成，不采信 Skill 对环境能力的声明 |
| 已选 Skill | 本次任务的方法指导，保留来源与版本，不新增工具或授权 |
| 会话历史与摘要 | 由会话维护，作为消息加入请求，不复制到 Provider 状态中 |

上下文片段包含来源标识、类别、位置、作用范围、内容指纹和正文；类别与标识共同区分来源，避免同名规则与 Skill 冲突。来源类别不提高项目文件或 Skill 的指令权限。

宿主启动时固定 Provider 集合和 Skill 目录；任务开始时加载项目规则、解析选择并固定正文与版本。同一 Run 不重新读取这些文件。Plan / Execute 切换时，根据可信状态重新生成模式指令和工具说明，其余来源保持固定。后续任务可重新加载项目规则；Skill 目录更新通过重启生效，不做热更新。

普通任务与 Plan 均按任务边界固定规则。文件变化检查与模型输入分开：Plan 确认和首次修改前仍核验当前规则及 Skill 版本，变化时使计划失效，不替换正文后沿用旧批准。

##### 预算、清理与摘要

- 展开的规则和 Skill 与系统指令、工具、历史一起计入预算，报告按来源及 Skill 列出占用；估算与实际用量校准沿用现有规则。
- 首次模型请求前检查固定上下文是否能装入输入硬限。规则和已选 Skill 本身超限时明确失败，不截断正文或静默删除已选 Skill。
- 总输入达到阈值时，先清理旧工具结果，再摘要完整历史组；每次请求和摘要辅助请求都检查实际输入预算。压缩历史不会移除任务固定指令。
- 清理和压缩先追加会话日志，再改变有效历史，保留工具调用组边界。手动压缩共用写锁、模型网关和用量汇总，不进入普通工具循环。

预算及失败规则见第 4.3、5.2 节。CompactionManager 的职责由现有 compaction 模块承担，不为类名另建执行链路。AGENTS.md 是用户维护的长期规则，会话摘要和日志用于历史管理，三者用途不同。

##### 记录与验证

Journal 的 started 记录内嵌带版本、内容指纹和正文的上下文快照；run.started 保存请求选择及来源清单，context.skills_applied 记录实际模型请求采用的 Skill。Trace 和 Journal 通过快照指纹关联，不另建快照卷。恢复时校验快照完整性，不自动执行工具；新任务重新组装，旧记录缺少快照时按无 Skill 处理。

验证覆盖来源优先级、任务内版本固定、模式切换、分来源预算、压缩后指导仍生效，以及 Plan 依赖变化和旧日志兼容。实现涉及契约、context、QueryEngine、PlanWorkflow、宿主装配及会话记录，不改写已有模型工具循环。

实现入口：[上下文契约](../../src/omniassistant/contracts/context.py)、[Provider 与组装](../../src/omniassistant/context/providers.py)、[ContextManager](../../src/omniassistant/context/__init__.py)、[PromptComposer](../../src/omniassistant/context/prompt_composer.py)及[摘要逻辑](../../src/omniassistant/context/compaction.py)。

#### 8.3.4 状态投影：StateStore / Reducers / Selectors

功能：为调用方提供可查询、可订阅的进度视图，避免界面直接依赖其他模块内部可变对象。

当前为部分实现。StateStore 支持选择、派发、订阅及可选修订号校验。当前投影只有修订号、任务 ID、状态和步数，响应任务开始、步骤开始和任务结束事件；监听器异常被隔离。

消息及摘要归会话，临时批次和用量归 RunContext，Web 租约与审批归后端。StateStore 不复制完整 Transcript，不执行工具、写日志、裁决审批或承担数据库事务。当前更新逻辑位于 Store 内，尚未拆出独立 Reducers / Selectors 模块。

配置、权限模式、任务图和能力连接状态投影待实现。目标中应由各事实所有者提交成功后发布带版本变化，再重建投影；当前不能把 Store 当作这些服务已经存在的证明。

代码入口：[store.py](../../src/omniassistant/state/store.py)。

#### 8.3.5 权限与审批：PermissionService / ApprovalService

本模块根据工具、宿主、用户和任务规则判定操作是否允许，并为需要确认的工具调用处理审批。Plan 的阶段切换与版本审阅由第 8.3.6 节的工作流负责。

| 模块 | 负责 | 输出 |
| --- | --- | --- |
| ConfigService | 合并、校验并固定任务参数 | 生效配置及逐字段来源 |
| PermissionService | 组合工具、宿主、用户、任务规则及模式限制 | allow / ask / deny、策略修订号及判定来源 |
| ApprovalService | 为 ask 操作等待宿主决定，检查审批期限与返回值 | 本次工具调用的审批结果 |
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

工具执行按图中的流程授权：deny 直接拒绝，allow 进入执行前复查，ask 等待宿主审批。ToolExecutor 在预检前、审批前后和执行入口检查权限，批准后重新预检并比较指纹。CLI 提供终端交互，Web 后端负责用户授权、审批决定及持久化，评测使用自身审批回调。计划版本确认是独立控制流程，见第 8.3.6 节；自动工具审批不能代替计划审阅。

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

#### 8.3.6 Plan 工作流：PlanWorkflow / PlanService

Plan 让 Agent 在修改前读取输入、提出方案并等待用户审阅。模型通过控制工具请求切换，宿主收集决定，运行时落实权限。正常交互在同一 Session、同一 Run 内完成，共用步数、用量、取消信号和执行环境。

##### 职责与架构

```mermaid
flowchart TD
    CLI[CLI：启动模式、计划审阅] --> Engine[QueryEngine：Run 生命周期]
    Engine --> Flow[PlanWorkflow：阶段转换]
    Loop[QueryLoop] --> Scheduler[ToolScheduler：控制工具批次边界]
    Scheduler --> Flow
    Flow --> Plans[PlanService：版本、依赖与确认]
    Flow --> Review[PlanReviewer：批准、反馈、取消]
    Review --> CLI
    Flow --> Journal[SessionWrite：持久化后更新状态]
    Flow --> Prompt[下一步 Prompt 与工具集合]
    Flow --> Workspace[PhasedWorkspace：切换执行视图]
    Workspace --> ReadOnly[PlanningWorkspace：只读与证据采集]
    Workspace --> Guard[ConfirmedPlanWorkspace：首次修改前复核]
```

| 模块 | 职责与状态归属 |
| --- | --- |
| Session.control_state | 当前 mode、phase 和 previous_mode；Journal 是恢复依据 |
| PlanWorkflow | 当前 Run 的控制请求、规划环境及审阅流程，不另建消息历史 |
| PlanService | 计划正文、版本、所有者、依赖摘要及执行占用 |
| PlanReviewer | 可信宿主交互，与工具 ApprovalHandler 分开；Web 不装配 |
| QueryLoop / ToolScheduler | 在完整工具批次提交后调用转换，再按新阶段准备下一步 |
| PhasedWorkspace | 保持同一底层环境，提供只读或确认执行视图；结束时统一关闭 |

工具注册表保持冻结；控制工具定义由已启用的工作流按阶段提供。未注入 plan_reviewer 的宿主不提供这两个工具，也不能通过伪造调用启用它们。CLI 注入 TerminalPlanReview；Web 固定 execute，评测默认不启用交互工作流。

##### 阶段与控制工具

```mermaid
stateDiagram-v2
    executing --> planning: EnterPlanMode
    planning --> awaiting_plan_approval: ExitPlanMode 提交版本
    awaiting_plan_approval --> executing: 用户批准且依赖核验通过
    awaiting_plan_approval --> planning: 用户反馈修改
    awaiting_plan_approval --> planning: 取消、超时或失败后结束本次 Run
```

| 工具 | 可用阶段 | 输入 | 效果 |
| --- | --- | --- | --- |
| EnterPlanMode | executing | 空对象 | 收紧为只读，保存进入前模式，开始收集规划依赖 |
| ExitPlanMode | planning | plan：非空正文，UTF-8 最多 128 KiB | 保存确切版本并请求用户审阅；调用成功不等于批准 |

控制工具仍检查宿主、用户和任务规则，deny 优先；进入规划遇到 ask 时走工具审批。退出规划必须取得独立的 PlanReviewDecision，工具自动批准不代替这项决定。批准仅恢复进入前的模式，权限按当前有效规则判断，不恢复旧权限快照。

控制工具形成批次边界：该控制调用之后的同批调用得到 denied / control_boundary，不能执行。模型调用与整批结果先追加到 Journal，再处理阶段转换；下一步刷新 Prompt、工具定义及执行器模式。控制调用之前已经完成的操作不会回滚。错误参数或被拒绝的控制请求也结束该批次，模型须在下一步重新请求。

##### 只读规划与计划审阅

Plan 只开放 read_file、search_code 和 ExitPlanMode 控制工具。ToolExecutor 阻止其他模型工具；PlanningWorkspace 拒绝写入及命令，包括测试和所谓“只读命令”。宿主日志、沙箱输入准备、适配器固定枚举及清理照常运行。

ExitPlanMode 在批次提交后冻结计划版本和读取证据，再显示给用户。计划正文、输入指纹、目录清单、存在性、指令、配置、权限及上下文摘要由 PlanService 保存。没有读取证据、读取失败或枚举不完整的版本标记为 invalidated，但仍展示正文与原因，允许讨论、反馈及取消。选择批准也不能执行该版本，需缩小搜索范围或读取明确文件后生成新版本。搜索结果区分枚举截断与匹配条数截断；枚举截断返回范围和缩小 search_code.path 的提示。证据每类最多 4096 项，单文件复核上限 16 MiB，核验受 tool_timeout_s 限制。

CLI 提供三种决定：

- approve：重新核验版本、输入、指令、配置、权限及上下文；核验通过后绑定当前 Run，进入执行。
- revise：拒绝当前版本，将反馈加入会话，保持 Plan，后续提交生成递增版本。
- cancel：结束当前 Run，保持只读状态，不授予执行权限。

只接受 PlanReviewDecision，bool 或其他真值不能当作批准。审阅通过独立的 plan_review_timeout_s 控制，Runtime 默认 300 秒，CLI 传入 None 不设置期限；工具审批仍使用原有期限。超时、回调失败和非法响应分别返回 plan_review_timeout、plan_review_unavailable、plan_review_invalid。非交互终端没有审阅能力时取消，不自动批准。

批准后首次文件写入或命令前，ConfirmedPlanWorkspace 再核验依赖。之后沿用工具审批及文件指纹规则，避免把本次任务自己的修改当作外部输入变化。计划确认不证明每个模型动作都符合正文，也不能锁住整个文件系统。

##### 持久化、取消与恢复

Journal 的 mode_changed 保存 ModeState；计划记录保存版本、状态、execution_run_id 和 execution_revision。同 Run 确认时源 Run 和执行 Run 相同，execution_revision 等于当前会话 Run 序号；旧版跨 Run 确认仍兼容。执行配置在整个 Run 内保持固定，阶段转换不重新解析配置。

取消或失败后，当前 pending／approved 版本失效，已消费的执行关联保留。等待审阅时取消不留下悬空工具协议。崩溃恢复只重放事实，不自动接续旧批准；发现未结束的已批准执行时使旧计划失效并回到 Plan，要求重新规划。日志版本保持 1，新读者接受旧记录；旧代码不认识 mode_changed，回退需使用匹配代码与日志备份。

##### CLI 使用与兼容入口

用 --mode plan 直接开始规划；默认从已保存的 control_state 恢复模式，没有保存状态时使用 execute。显式启动参数决定首轮模式，之后普通输入沿用工作流的当前模式。/status 展示初始 Run 模式、下一条模式、当前阶段和计划状态，/permissions 展示工具策略，/config 展示固定配置。

模型提交 ExitPlanMode 后，CLI 显示确切版本与正文，选择 a 批准、r 输入反馈、c 取消。批准后本次 Run 直接继续，下一次普通提问也沿用 execute。若模型直接返回规划文字而未调用控制工具，则结束只读 Run，保存 pending 计划，不自动执行。

交互命令：执行模式下输入 /plan 立即进入只读规划，不调用模型；规划模式下再次输入 /plan 查看当前计划，没有计划时提示输入任务。/plan PLAN_ID VERSION 始终只查看指定版本。输入 /exit-plan 切换为 execute，不提交模型任务、不自动执行计划；未执行或已失效的当前计划记录为 invalidated / user_exited_plan，保留正文，后续普通输入可作为新执行任务。切换只在会话空闲且可用时进行，并通过 mode_changed 持久化。

兼容命令继续保留：/revise-plan 修改正文并生成新版本，/reject-plan 拒绝版本，/approve-plan PLAN_ID VERSION 明确确认后创建独立 Execute Run。该兼容路径同样核验依赖，不能重复消费版本；不会自动重放旧工具。

实现入口：[工作流](../../src/omniassistant/runtime/plan_workflow.py)、[审阅契约](../../src/omniassistant/contracts/plan_review.py)、[PlanService](../../src/omniassistant/plans.py)、[阶段环境](../../src/omniassistant/services/workspace/phased.py)。验证见 [工作流测试](../../tests/test_plan_workflow.py)、[版本确认测试](../../tests/test_plan_confirmation.py)和[只读测试](../../tests/test_plan_mode.py)。

#### 8.3.7 会话提交与恢复：SessionService / Transcript

功能：维护有效历史及其持久记录，控制单写和中断恢复。

已实现当前提交与恢复链路，由 Session、SessionWrite 和 JournalRepository 分工承担，尚未形成统一命名的 SessionService 外观。Session 保存有效消息、模型绑定、指令及可用性；写入服务取得仓库单写锁、校验日志长度与内存版本，追加开始、消息、压缩和结束转换。

底层仓库处理文件锁、追加落盘、格式校验和重放。日志末尾不完整时截去尾行并标记中断，下次任务提醒检查执行现场。批次未结算或清理失败等情况可使会话不可直接继续。重放只恢复已提交事实，不重做外部工具。

会话分支、完整跨服务检查点与数据库仓库不是当前能力。相关日志与副作用故障窗口见第 5.3、7.2 节。

代码入口：[会话对象](../../src/omniassistant/sessions/transcript.py)、[提交服务](../../src/omniassistant/sessions/service.py)、[日志仓库](../../src/omniassistant/infrastructure/persistence/journal.py)。

#### 8.3.8 任务管理：TaskManager

主 Agent 通过 delegate_analysis 委派一次只读分析，并等待结果后继续。子 Agent 使用独立 Session、Run 和日志，复用同一 QueryEngine／QueryLoop，不复制父会话历史。首版固定 analysis 类型，每个父 Run 最多委派一次、深度为一层；不提供后台执行、并行团队或子 Agent 写入。

##### 职责与架构

```mermaid
flowchart TB
    Host[CLI / Web Worker] --> Parent[父 QueryEngine / QueryLoop]
    Parent --> Executor[ToolExecutor：权限、审批与 Hooks]
    Executor --> Delegate[delegate_analysis]
    Delegate --> Manager[TaskManager：父子关系、限额、取消与结果]
    Manager --> Port[AgentRunnerPort]
    Port --> Runner[LocalAgentRunner：当前进程创建子 Runtime]
    Runner --> Child[独立 QueryEngine / Session / Run]
    Child --> Read[read_file / search_code]
    Read --> View[借用式只读 Workspace]
    View --> Workspace[父任务持有的执行环境]
    Parent -.模型请求.-> Budget[共享 RunBudget：请求与用量记录]
    Child -.模型请求.-> Budget
    Child --> Report[分析报告及状态]
    Report --> Manager
    Manager --> Result[标准工具结果]
    Result --> Parent
    Manager --> Events[父任务进度事件]
    Child --> Logs[独立子会话与私有日志]
```

| 模块 | 职责 |
| --- | --- |
| DelegateAnalysis | 声明委派参数，经过普通工具链路调用 TaskManager，返回受限结果 |
| TaskManager | 固定父子标识，限制一次委派，管理运行、取消和终态；不执行模型循环 |
| AgentRunnerPort / LocalAgentRunner | 提供内部执行端口；当前实现与父 Runtime 同进程运行，不另建服务 |
| BorrowedReadOnlyWorkspace | 借用父环境的读取能力，禁止写入、命令及导出；close 不关闭底层环境 |
| RunBudget | 在模型网关记录父子请求与已报告用量，约束整棵任务的消耗 |

##### 输入、能力与结果

模型仅提供 task 和可选 relevant_paths；后者是阅读指引，不是授权边界。任务标识、模型、配置、权限、预算和角色由宿主确定。子任务沿用用户身份与父任务固定的项目规则，不默认继承 Skill 或完整聊天历史；角色指令要求返回 summary、findings 和 limitations 的 JSON 报告。运行器校验格式和大小，报告仍需主 Agent 判断，不能成为系统指令或授权。

子工具表只注册读取和搜索；权限判定取父级当前有效规则与只读能力的交集。明确 deny 不可覆盖，父级要求 ask 的访问在首版从严拒绝，不转为自动批准。Workspace 在执行边界再次阻止模型写入和命令；输入准备、适配器固定枚举及清理沿用宿主规则，父级 Hooks 继续生效。子 Runtime 不注册 MCP、委派或 Plan 控制工具。

CLI 和 Web 默认开启，支持宿主关闭；共享库和评测默认关闭，由调用方显式启用。委派只在 Execute 可用，子任务的只读限制不使用 Plan 工作流。以后在 Plan 中开放委派前，需把子读取证据纳入父计划依赖。

##### 预算、取消与失败

子任务默认最多 8 步、输入限额 16000、输出上限 2048 tokens，步数、上下文、输出和重试不超过父级对应配置；等待期限由宿主独立配置，默认 120 秒。根任务默认最多 64 次模型请求、500000 tokens 的预算，摘要与重试也纳入。请求前按输入估算及最大输出预留，收到用量后校准；未报告的消耗不退款。估算不等于精确计费，也不能保证服务端实际消耗绝不越界。

每次实际模型请求有唯一标识，只累计一次。父 RunResult.usage 返回父子合计，子结果只作明细，不能重复相加；父会话 last_usage 保持父模型请求的用量，用于上下文校准。失败或取消未取得用量时标记统计不完整，不伪造零消耗。Web 只结算根 Run，不为内部子任务另建排队记录。

委派采用独立等待期限，普通文件工具保留原超时。父任务取消或委派超时后，TaskManager 先取消并等待子执行、日志和回调收尾，再返回或传播取消；父 QueryEngine 最后关闭 Workspace。子任务结束不能关闭父环境或共享模型客户端。子任务失败、达到限制或报告非法时返回明确状态，父 Agent 可说明限制或自行继续；日志故障停止父任务，不按普通分析失败忽略。

##### 记录、恢复与验收

父私有日志记录 task.created、task.started、task.progress 和 task.finished，关联 task_id、父子 Session／Run 及原工具调用。子日志和会话放在父 Run 目录的独立子目录，公开事件仅投影安全进度，子模型消息不进入父会话。恢复只重放已提交事实，未完成子任务不得自动重跑或推定成功。

验收覆盖会话隔离、固定上下文、只读与父级撤权、一次委派及深度限制、Hooks、取消和超时无遗留执行、父环境仍可使用、请求及用量去重、统计不完整、日志失败和旧会话恢复。现有 Web 队列调度继续由后端负责。

实现入口：[任务管理](../../src/omniassistant/tasks/manager.py)、[执行端口与契约](../../src/omniassistant/contracts/tasks.py)、[子 Runtime 装配](../../src/omniassistant/tasks/runner.py)、[预算与用量](../../src/omniassistant/tasks/budget.py)。配置与手工验证见[使用说明](../subagents.md)，离线回归见 [test_tasks.py](../../tests/test_tasks.py)。

#### 8.3.9 事件与用量：EventPublisher / UsageLedger

功能：记录执行事实并通知观察者，汇总模型用量，支撑排查与结果展示。

当前为部分实现。RunEvents 生成带版本和序号的私有事件，先写日志再通知观察者；观察者失败不授权、不中断或重复工具。Web 执行进程单独筛选公开事件、保存完成回执并交后端，不直接公开完整模型请求。

模型网关记录请求、响应或失败，任务内状态汇总已返回响应的用量，摘要调用也计入。会话日志、私有轨迹、执行进程回执和后端事件保持用途分离。

单根任务的父子用量由第 8.3.8 节的 RunBudget 汇总。独立 UsageLedger 和跨任务的持久计费账本仍待实现，当前不能将累计值理解为完整计费账本。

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

Plan 在选定环境外套 ReadOnlyWorkspace，执行约束见第 8.3.6 节；环境的输入准备和关闭行为继续保留。

LocalWorkspace 管理本地文件与进程；EvaluationWorkspace 组合本地文件访问和受限 Docker 命令；二者复用 ProcessRunner 收集输出、限制执行时间及清理进程组。Agent env 保留 HTTP 适配、惰性创建与远程结果校验。

本地直接修改文件、沙箱导出产物、评测收集 Git diff 的交付差异仍保留。已验证离线回归及 Backend、数据库、队列、Worker 和浏览器的服务栈链路，其中模型与 Agent env 使用 HTTP 测试替身；这不能替代真实模型、Agent env 和集群部署验收。真实 Docker 工作区命令验收使用下述独立入口。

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

目前仅cli支持skills的使用，要在 Web 验证真正的 humanizer Skill，还需要接入可用 Skill 查询、用户选择、后端任务字段及 Worker 参数传递；仅把 Skill 文件放到服务器上不会自动启用。

Skill 是可显式选择的任务指导，由 SKILL.md 的元数据和正文组成。用户选择后，正文通过 SkillContextProvider 进入本次任务；仓库中的 humanizer 可直接作为项目 Skill 使用。

##### 解析、索引与展开

| 模块 | 职责 |
| --- | --- |
| 解析器 parse_skill | 使用 PyYAML 安全加载器解析元数据，拒绝重复键、锚点、别名和可执行标签；校验名称、说明及正文 |
| SkillCatalog | 从宿主允许的根目录建立索引，保存来源、名称、说明、正文及内容指纹；启动后冻结 |
| SkillCatalog.select | 将用户选择解析为确切标识与版本，拒绝歧义、重复选择和超量选择 |
| SkillContextProvider | 按选择顺序将固定正文提供给 ContextAssembler，预算与记录规则见第 8.3.3 节 |

标识包含来源，例如 project:humanizer。同一来源内重名时报错；跨来源同名不静默覆盖，使用短名称有歧义时要求完整标识。解析失败、内容超限或路径越出允许根目录的条目不进入可用索引，并保留可查询诊断；显式选择这些条目时在模型执行前报错。

启动时读取并保存受限大小的正文，未选中的正文不进入模型输入。“按需展开”指只注入已选正文，不在任务中实时读取磁盘。默认单文件上限 64 KiB、目录总加载量 1 MiB、目录条目 128、每任务选择 8 个。可信宿主可通过 SkillLimits 调整；目录总量或条目超限时整个目录不可用，不发布不完整索引。

首版仅展开 SKILL.md，不递归加载附带文件，不自动运行脚本。模型读取附带材料或执行命令时，继续经过现有工具、路径检查、预算和审批；新增材料是工具结果，不隐式替换固定的 Skill 正文。

##### 选择入口与宿主边界

支持共享 Runtime 和 CLI 显式选择；不做模型自动匹配、子 Agent、插件安装或动态刷新。

| 宿主 | 支持范围 |
| --- | --- |
| CLI | 启动时扫描项目 skills 子目录下的 SKILL.md；/skills 查询目录，--skill 可重复指定选择；不自动扫描个人目录 |
| Web | 保留现有任务入口，使用空目录与空选择，不读取服务器个人目录 |
| 评测 | 默认使用空目录与空选择；适配器可通过共享 Runtime 接口注入固定目录和选择 |

任务请求显式携带 Skill 标识列表，默认空列表；查询目录不调用模型。选择仅对本次任务生效，不作为新的会话默认值；启动参数声明的默认选择由宿主在每次提交时明确传入。宿主负责界面与参数，Runtime 负责解析、快照和执行前校验。

CLI 用法：

```sh
uv run omniassistant --execution local --workspace ./ /skills
uv run omniassistant --execution local --workspace ./ --skill project:humanizer "润色 README.md，保留技术事实"
```

--skill 在 REPL 每次提交时显式传入，也用于 /compact 和 /approve-plan；确认计划时须保持相同的 Skill 选择。修改 Skill 后重启 CLI 才加载新正文。

例如选择 project:humanizer 处理“润色 README.md”时，Runtime 注入其固定正文，模型读取并修改文件，文件写入仍需原有审批。记录应区分用户请求选择、成功加载和实际发送给模型的 Skill，不能仅凭提交参数声称已经使用。

##### 权限、恢复与验收

Skill 不能修改系统指令、RunConfig、工具注册表、权限或审批策略；元数据和正文中的相关声明不产生授权。Plan 中即使 Skill 要求写入或执行命令，也由执行层拒绝。

计划依赖包含所选 Skill 标识、顺序和内容版本；确认或首次修改前发现变化时使计划失效。崩溃恢复只重放选择与快照记录，不恢复旧批准、不自动执行 Skill 脚本。历史缺少快照时不按同名文件补造旧正文。

验收包括：选中的 Skill 进入真实模型请求并指导任务；日志能核对实际使用版本；未选正文不占用模型预算；格式、重名、路径及超限错误明确；任务中修改文件不改变已固定正文；Skill 无法绕过 Plan、权限和总预算。

实现入口：[Skill 目录与解析](../../src/omniassistant/skills/catalog.py)、[Provider](../../src/omniassistant/context/providers.py)、[任务请求](../../src/omniassistant/contracts/requests.py)及 [CLI 装配](../../src/omniassistant/entrypoints/cli_bootstrap.py)。测试入口：[test_skills.py](../../tests/test_skills.py)、[test_context_sources.py](../../tests/test_context_sources.py)和 [test_skill_cli.py](../../tests/test_skill_cli.py)。

#### 8.4.4 Plugins

待实现。职责占位：校验插件清单，按来源命名空间贡献工具、命令、Skill、Hook 和集成配置，隔离加载失败。插件不能覆盖授权规则或静默替换内置管理命令。

#### 8.4.5 Agents / Profiles

待实现。职责占位：定义角色及 Coding、Research、Personal 的提示、工具、模型和权限组合，复用同一执行主干。子 Agent 执行依赖 TaskManager 与 AgentRunnerPort，不另建一套 Loop。

#### 8.4.6 MCP

通过 MCP 接入外部业务工具。Client 随 OmniAssistant Runtime 运行；Server 位于独立的 omni-mcp-services 仓库。首个服务按经纬度查询 Open-Meteo 当前天气，返回温度、WMO 天气代码、带时区的观测时间及来源，不接受任意 URL，不读写任务文件。

##### 代码与部署边界

```mermaid
flowchart TB
    Browser[浏览器] --> Backend[OmniAssistant Backend]
    Backend --> Queue[任务队列]
    Queue --> Worker[Web Worker / Agent Runtime]
    CLI[CLI / Agent Runtime] --> Adapter[MCP Tool 适配器]
    Worker --> Adapter
    Adapter --> Client[MCP Client：发现、调用、超时与关闭]
    Client -->|Streamable HTTP| Server[omni-mcp-services：独立容器]
    Server --> API[Open-Meteo API]
    CLI --> Workspace[AgentEnvWorkspace]
    Worker --> Workspace
    Workspace --> Manager[agent-env Manager]
    Manager --> Sandbox[沙箱内 agent]
```

三个仓库可部署在同一服务器。MCP Server 与 agent-env 各自维护进程和镜像；Client 是 Runtime 内的组件，不另建公共 Client 服务。浏览器不直连 MCP，也不持有服务凭据。MCP 天气查询执行在服务容器，不经过任务沙箱。

| 模块 | 职责 |
| --- | --- |
| ServerConfig | 读取可信宿主指定的服务名、地址、工具白名单、只读声明、超时和凭据引用 |
| MCPClient | 使用官方 Python SDK 1.x 完成协议协商、分页发现、调用和连接关闭 |
| MCPTool | 将外部定义转换为现有 Tool，提供审批预览和来源元数据 |
| 独立 MCP Server | 校验内部服务凭据及请求参数，调用固定天气 API，返回结构化结果 |
| agent-env | 继续负责沙箱生命周期、命令和文件，不加入业务工具或 MCP Client |

##### 配置、发现与注册

配置从 CLI 指定的 .env／环境变量、或 Worker 环境变量读取，不接受聊天内容、项目文件或模型提供的新服务地址。未配置时不连接外部服务；评测默认不启用 MCP。

OMNIASSISTANT_MCP_SERVERS 是 JSON 数组，每项包含 name、url、tools、可选 read_only、token_env 和 timeout_s。token_env 指向宿主环境中的凭据；凭据不进入 RunConfig、Prompt 或日志。内部调用使用 Bearer 服务凭据，跨公网须使用 HTTPS；首版不实现 OAuth 授权发现、用户授权或令牌刷新。

CLI 装配时发现工具；Web 每个任务创建 Runtime 时发现。只注册白名单中的工具，名称为 mcp__服务名__工具名。拒绝重复服务名、重名工具、缺失工具、非法 Schema 和超限结果；注册后沿用 ToolRegistry 冻结规则。/mcp 查询发现结果及定义指纹，不启动模型循环。

工具定义须有 object 根参数 Schema，使用现有 JSON Schema 校验。默认最多 8 个服务、每服务白名单 32 个工具；发现最多 8 页、64 个工具，单定义最多 64 KiB，单响应最多 1 MiB。工具定义占用现有上下文预算，不另设绕过预算的工具通道。

##### 调用、权限与失败

外部工具与内置工具共用 ToolScheduler、ToolExecutor、参数校验、PermissionService、ApprovalService、结果限长和事件记录。默认外部工具需要审批；只有可信宿主 read_only 白名单可取消这一基础询问，服务端 readOnlyHint 不构成授权。明确 deny 仍优先，Plan 首版不开放 MCP 工具。

权限规则的 environment 仍表示当前 Run 的 Workspace 环境；外部调用实际发生在 MCP Server，审批预览须明确说明，不将其当作沙箱隔离。服务端还需独立校验业务访问权；内部共享凭据仅适用于本轮公共天气查询，不能作为未来多用户私有业务数据的授权方案。

首版采用短生命周期连接：发现和每次调用各自创建 SDK 会话，并在同一异步任务中关闭。调用前重新取得定义并比较启动指纹，发现变化时拒绝调用，要求重新装配；不热更新任务工具表。新调用建立新连接，不重放旧调用，不自动重试 tools/call。

| 场景 | 行为 |
| --- | --- |
| 启动发现失败、认证失败、工具缺失 | 装配失败，返回可识别错误，不启动模型任务 |
| 参数错误、明确拒绝或未批准 | 在现有执行链路中停止，不发送 tools/call |
| 业务工具返回 isError | 形成 mcp_tool_error，模型可解释失败 |
| 只读调用超时、断连或响应超限 | 返回对应工具错误；不自动重试，下一次显式调用可建立新连接 |
| 非只读调用已提交后超时、断连或取消 | 以 mcp_outcome_unknown 停止任务，不将结果不明操作作为普通失败重做 |
| Runtime 结束或取消 | 关闭本次 SDK 会话和 HTTP 资源，不关闭共享 Server |

工具结果只接收文本与结构化 JSON，不自动读取资源链接、处理图片、执行 Server Prompts、sampling 或 elicitation。来源名称及定义指纹记录在私有 run.started，tool.called／tool.finished 沿用原格式；凭据和原始连接异常不公开。

##### 验证与部署入口

测试覆盖真实 SDK 协商、发现与调用、认证、白名单、重名、Schema 变化、权限、审批、Plan 拒绝、超时、断连、取消、资源关闭及结果不明时不重发。天气 API 使用受控响应完成离线回归，另外提供独立真实 HTTP 联调入口。

部署与手工验收见 [MCP 使用说明](../mcp.md)。Client 位于 src/omniassistant/integrations/mcp；Server 位于独立 omni-mcp-services 仓库，二者通过协议协作，不互相导入业务代码。

#### 8.4.7 LSP

待实现。职责占位：管理代码工作区、索引、诊断、查询和关闭，通过统一工具接口暴露能力。

#### 8.4.8 Hooks

Hooks 是 Runtime 在固定生命周期节点调用的扩展逻辑，用于执行约定检查、阻止不符合条件的操作和记录结果。例如，模型请求 write_file 时，可先检查目标路径是否受保护，再决定是否进入原有审批与执行流程。Hook 由 Runtime 触发，不依赖模型主动调用。

已实现可信宿主注册的异步回调，不加载项目中的 Python 或 Shell 脚本，不改写工具参数、结果、Prompt 或会话历史。自动格式化、测试命令和外部通知发送涉及额外副作用，后续另行设计执行环境、授权和资源回收。

##### 职责与架构

```mermaid
flowchart TB
    Host[CLI / Web Worker 装配] --> Config[可信 Hook 配置]
    Config --> Registry[HookRegistry：注册、匹配与固定顺序]
    Registry --> Runner[HookRunner：超时、结果校验与失败处理]

    Engine[QueryEngine：任务开始与结束] --> Runner
    Executor[ToolExecutor：工具执行前检查] --> Runner
    Scheduler[ToolScheduler：结果结算后通知] --> Runner
    Context[ContextManager：摘要压缩前后] --> Runner

    Runner --> Handlers[已注册的 Hook 处理器]
    Runner --> Events[RunEvents：记录执行与失败]

    Executor --> Policy[现有权限判定]
    Policy --> Approval[现有审批与执行前复核]
    Approval --> Tools[内置工具 / MCP 工具]
    Tools --> Scheduler

    Events --> Logs[私有事件日志]
    Events --> Projection[CLI 展示 / Web 安全事件投影]
```

图中表示依赖关系；工具执行顺序见下文。Client、沙箱及业务 Server 不各自实现一套 Hooks，内置工具和 MCP 工具共用 Runtime 接入点。Agent-env 和 MCP Server 无需修改。

| 模块 | 职责与边界 |
| --- | --- |
| HookSpec / HookRegistry | 声明唯一标识、触发节点、处理器、工具匹配条件与超时；检查重名和非法配置，冻结注册顺序 |
| HookContext / HookResult | 提供带版本的输入快照；阻断型结果为 continue 或 block，通知型只报告处理状态 |
| HookRunner | 按顺序调用匹配处理器，限制等待时间与输出大小，归一错误并记录事件；不执行模型或工具循环 |
| QueryEngine | 管理任务级触发点，注入本次固定的 Hook 集合，维持导出、清理与最终结果规则 |
| ToolExecutor / ToolScheduler | 落实工具前置阻断和结算后通知，保持参数、权限、审批及批次协议完整 |
| ContextManager | 在真正的摘要压缩前后通知，不把一次预算检查或旧工具结果清理当作摘要压缩 |

RunEvents 的 observer 仍用于展示，其异常被隔离，不能返回阻断决定。HookRunner 使用独立的异步接口，结果由调用它的业务模块处理，不通过事件订阅反向控制执行。

##### 生命周期与调用顺序

| Hook | 触发位置 | 首版行为 |
| --- | --- | --- |
| BeforeRun | 任务已登记、上下文准备完成，普通循环或手动压缩开始前 | 检查并允许继续或阻止任务 |
| BeforeTool | 工具存在、参数合法且模式与初步权限允许之后，prepare 之前 | 检查并允许继续或阻止本次工具 |
| AfterTool | 工具结果限长并记录 tool.finished 后 | 通知；包含成功、失败、拒绝和取消状态，明确是否进入实际执行 |
| BeforeCompact | 已确定需要摘要压缩，构造摘要请求之前 | 通知；区分手动、阈值及溢出恢复原因 |
| AfterCompact | 摘要已追加到 Journal 并应用到有效历史后 | 通知；摘要失败时不触发 |
| AfterRun | 工具结算、导出和环境清理完成或失败后，最终完成记录之前 | 通知；接收已确定的状态及停止原因 |

普通工具顺序为：参数校验 → 模式与权限初判 → BeforeTool → prepare → 权限复判与必要审批 → 原有复核 → 工具执行 → 结果限长和结算 → AfterTool。BeforeTool 先于预检，避免为了最终被阻止的操作创建沙箱或上传文件；Hook 之后仍执行全部原有权限检查。

工具已知但被权限拒绝时，不运行 BeforeTool，AfterTool 可收到未执行的结果。批次中因控制边界或取消而根本未调度的后续项只保留原有协议结算，不逐项运行 Hook。非只读 MCP 等操作结果不明时，保持现有停止语义，不能补造普通成功或失败结果来触发通知。

EnterPlanMode、ExitPlanMode 首版不接入工具 Hooks，其授权、批次边界和阶段转换继续由 PlanWorkflow 负责。Plan 中允许的读取和搜索仍经过普通工具 Hooks。/help、/config 等不创建 Run 的查询不触发任务 Hooks；手动压缩触发任务与摘要 Hooks，不触发工具 Hooks。

AfterTool 表示单个结果已经结算，不代表整批消息已提交到 Journal。Hook 不负责提交或修补工具协议；整批持久化仍由 QueryLoop 和 SessionWrite 完成。

##### 配置、输入与权限边界

Hook 集合由可信宿主装配，默认为空。CLI 和 Web Worker 从 OMNIASSISTANT_HOOKS 读取 JSON 数组，只引用已注册处理器，不接受任意导入路径、命令或模型提供的可执行内容。启动时校验配置，每次 Run 固定集合、顺序、处理器版本和配置指纹，活动任务不热更新。评测默认关闭，可由适配器显式注入。

内置 protect_paths 处理器在 before_tool 检查 write_file 的指定相对路径及子路径；不解析符号链接别名，不代替命令或 MCP 业务访问的授权。observe 处理器仅记录生命周期元数据。自定义回调由可信装配代码通过 HookHandlerSpec 注册；修改实现时显式更新版本。

输入快照包含 Hook 标识、触发类型、Session／Run／Step／call_id、当前模式及执行环境，并按节点提供任务、工具参数、受限工具结果或压缩统计。处理器只接收所需数据的独立副本，不取得 Session、Journal、Workspace、Provider 或完整凭据；修改副本不影响实际操作。原始回调输出不注入模型上下文；工具被阻止时，仅通过标准工具结果返回受限原因。

Hook 只能增加限制。continue 仅表示本项检查通过，不授予权限，不代替工具审批或计划确认；block 不能被自动审批覆盖。Hook 不能扩大工具表、绕过预算，或在 Plan 中执行文件写入和命令。回调运行在 Runtime 所在进程：CLI 为本机，Web 为 Worker，并不具有 Agent-env 沙箱隔离。首版仅允许可信、可取消的处理器，不提供不可信代码隔离保证。

##### 失败、取消与恢复

| 场景 | 处理方式 |
| --- | --- |
| BeforeRun 返回 block、异常、超时或非法结果 | 不调用模型，返回相应 Hook 停止原因，仍执行资源收尾 |
| BeforeTool 返回 block | 返回 denied / hook_blocked，不预检、不审批、不执行该工具 |
| BeforeTool 异常、超时或非法结果 | 返回明确的 Hook 错误结果，不执行工具；模型可解释失败 |
| 通知型 Hook 异常、超时或非法结果 | 记录失败，保留原工具及任务结果，不重试原操作 |
| 用户取消 | 传播取消并等待处理器退出，继续原有批次结算和环境清理；通知不得无限延迟退出 |
| 事件日志写入失败 | 沿用日志故障规则停止任务，不按普通通知失败忽略 |

同一触发点按注册顺序串行执行；阻断型首次 block 或错误后停止后续检查，通知型单项失败不影响其他通知。默认单项超时 1 秒、单次触发总预算 5 秒，最大均为 30 秒。最多 32 项，单项配置最多 8 KiB；回调只返回最多 64 字节的原因码，拒绝任意文本输出。异步超时依赖处理器配合取消；阻塞进程的同步代码不在首版支持范围内。Hook 不递归触发 Hook，不自动重试，不请求新的模型步骤。

私有日志记录本次配置清单及指纹，并追加 hook.started、hook.finished，包含标识、关联调用、耗时、状态和受限原因。默认不重复记录完整输入；Web 仅投影安全字段，不公开任务原文、参数、回调输出或内部异常。任务最终事件在 AfterRun 处理后写入，通知失败不得掩盖导出、清理或执行结果不明等原始故障。

会话恢复重放已提交事实，不重放 Hook。新任务使用当前宿主集合；计划保存 Hook 指纹，确认和首次修改前核验，变化时以 hooks_changed 使旧计划失效。旧计划缺少该字段时按无 Hook 处理，仅与空集合兼容。日志中只有 started 而没有 finished，表示该回调结果未确认，不能推定未执行或自动补做。首版不增加数据库表，不以 Hook 日志承诺恰好执行一次。

##### 修改范围与验收

contracts/hooks.py 定义输入与结果，hooks 模块实现注册表、运行器与内置处理器；宿主装配入口注入注册表，QueryEngine、ToolExecutor、ToolScheduler 和 ContextManager 提供调用点，CLI 与 Web 事件投影展示受限字段。具体工具、Agent-env 和 MCP Server 保持原有职责。

验收覆盖固定顺序及匹配、空集合兼容、任务与工具阻断、超时、非法返回、取消、通知失败与日志失败的区别；确认明确 deny 不可被放行，自动审批不能覆盖 block，Plan 无副作用，内置与 MCP 工具共用链路，失败不重做工具，恢复不重放回调。摘要测试覆盖手动和自动压缩、仅清理未摘要、摘要失败及成功后的持久化顺序。

代码入口：[契约](../../src/omniassistant/contracts/hooks.py)、[注册表](../../src/omniassistant/hooks/registry.py)、[运行器](../../src/omniassistant/hooks/runner.py)及[内置处理器](../../src/omniassistant/hooks/builtins.py)。验证见 [test_hooks.py](../../tests/test_hooks.py)，配置及扩展示例见 [Hooks 使用说明](../hooks.md)。

#### 8.4.9 Remote

待实现。职责占位：传递远程请求、事件与控制动作，只开放宿主支持且已获授权的操作。现有 Web Worker 传输适配不等于通用 Remote 模块。

#### 8.4.10 配置服务：ConfigService

已实现配置来源合并、字段校验及每次任务的不可变快照，规则见第 8.3.5 节。Settings 读取宿主连接参数和执行选项；ConfigService 生成带来源的 ResolvedConfig；RunConfig 保存执行值。Web 由 Backend 在提交时生成快照，Worker 严格恢复。动态编辑、用户配置持久化和状态投影仍待实现；活动任务不会跟随配置源变化。

代码入口：[Settings](../../src/omniassistant/config.py)、[ConfigService](../../src/omniassistant/configuration/service.py)、[RunConfig / ResolvedConfig](../../src/omniassistant/contracts/runs.py)。
