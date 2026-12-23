# OmniAssistant

> 一个可扩展的个人 AI 助手，覆盖编码、研究与日常任务。

**OmniAssistant** 是一个通用型个人 AI Agent 系统，目标是构建一套**可扩展、可观测、可持续演进**的智能体平台。

项目从 **Coding Agent** 场景切入，逐步扩展到 Research Agent 和个人任务自动化。系统以自主实现的 Agent Runtime 为核心，配套可插拔的模型服务、独立的 Sandbox 执行环境、后端服务以及可观测与评测体系。

除了"Agent 能不能完成任务"，项目同样关注执行过程的**可靠性、安全性、可恢复性与性能**。

> **当前版本 v0.5** 已支持通过网页提交任务、审批工具和下载产物，CLI 支持本地与沙箱执行。了解现有模块和一次任务的数据流，见[当前架构](docs/design/overview.md)。

## 本地开发

使用 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)：

```sh
uv sync --locked
cp .env.example .env
# 在 .env 中填写 API Key 后运行
uv run omniassistant --workspace /path/to/repository "阅读代码并说明项目入口"
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

CLI、Web 工作台和评测的启动及验证命令见[使用指南](docs/usage.md)。

## 目录

1. [项目目标](#1-项目目标)
2. [整体架构](#2-整体架构)
3. [技术栈规划](#3-技术栈规划)
4. [核心数据模型](#4-核心数据模型)
5. [迭代计划](#5-迭代计划)
6. [非目标](#6-非目标)

## 1. 项目目标

### 1.1 核心目标

- **通用 Agent Framework**：自主实现 Agent Loop、Tool Calling、Context Management、Memory、Skills 等核心能力。
- **多领域支持**：通过可配置的领域能力（Tools、Skills、Prompt、权限）支持 Coding、Research 等场景。
- **可插拔模型服务**：支持云端 LLM API，以及通过 vLLM、SGLang 部署的本地模型。
- **自主管理的执行环境**：实现独立的 Sandbox 管理模块，支持隔离执行、资源限制、生命周期管理与环境预热。
- **完整的后端服务**：逐步建设用户鉴权、会话管理、任务调度、数据持久化、用量统计与管理后台。
- **可观测与可评测**：记录模型调用、工具执行、Token 消耗、执行轨迹与任务结果，支持性能分析与策略对比。

### 1.2 设计原则

| 原则 | 说明 |
|---|---|
| **Agent First** | 优先建设 Agent 核心能力，再按需完善基础设施和后端服务。 |
| **Modular Design** | 模块之间通过明确的接口交互，Agent Runtime 不与具体模型、数据库、执行环境或 Web 框架耦合。 |
| **Progressive Development** | 从最小可用的 Coding Agent 开始逐步演进，第一版不引入过多组件。 |
| **Observable & Evaluatable** | Agent 不仅要能运行，还要能解释执行过程、定位失败原因，并量化不同方案的效果。 |
| **Learning by Building** | 自主实现有学习价值的关键模块；成熟的通用基础设施（如容器运行时、数据库）直接复用。 |

## 2. 整体架构

项目采用分层架构，将业务后端、Agent Runtime、执行环境与模型服务解耦。Coding / Research / Personal 并不是独立的运行时，而是**挂载在同一个 Agent Runtime 上的领域配置**。

```mermaid
flowchart TB
    Client["Client<br/>CLI / Web UI / REST API"]
    Backend["Backend Service<br/>Auth / Session / Task / Usage"]

    subgraph Runtime["Agent Runtime"]
        direction TB
        Core["Agent Loop / Context / Tool Registry<br/>Memory / State / Permission"]
        Profiles["Domain Profiles<br/>Coding / Research / Personal<br/>(Tools + Skills + Prompt + Permissions)"]
        Profiles -.配置.-> Core
    end

    Model["Model Provider<br/>Cloud API / vLLM / SGLang"]
    Sandbox["Execution Workspace<br/>Local / Agent-env"]
    Obs["Observability & Evaluation<br/>Trace / Metrics / Replay"]

    Client --> Backend
    Backend --> Runtime
    Core --> Model
    Core --> Sandbox
    Core --> Obs
```

> V0.1 阶段没有 Backend，CLI 直接调用 Agent Runtime。

### 2.1 Agent Runtime

系统核心，负责一次 Agent 任务从输入到结束的完整执行过程。

主要能力：

- Agent Loop
- Tool Calling 与 Tool Registry
- Context Management
- Session / Run / Step 状态管理
- Memory 与 Checkpoint
- Permission 与 Approval
- Streaming Events
- Planning / Multi-Agent（后续扩展）

Runtime 只依赖模型与执行环境的抽象接口，不直接依赖具体基础设施。

### 2.2 Domain Profiles

不同领域共享同一个 Runtime，差异体现在 Tools、Skills、System Prompt 与执行权限的配置上。

**Coding Agent**

- 文件读取与修改
- 代码搜索与分析
- Shell 命令执行
- Bug 定位与修复
- 测试运行
- 代码审查与报告生成

**Research Agent**

- Web Search / Web Fetch
- 文档解析
- 信息整理
- 多来源事实核查
- 研究报告生成

**Personal Assistant**

- 个人知识管理
- 任务自动化
- 外部服务 API 集成
- 定时任务与工作流

### 2.3 Model Provider

提供统一的模型调用接口，屏蔽不同 LLM 服务的差异。

计划支持：

- DeepSeek 云端 API（v0.1 首先接入）
- OpenAI-compatible API（同时覆盖 vLLM、SGLang 等暴露兼容接口的本地推理服务）
- Anthropic API

核心能力：

- 模型配置与切换
- 流式输出
- Tool Calling 适配
- Token Usage 统计
- 请求超时、重试与限流
- 模型能力声明（Capability Declaration）

不假设不同模型的工具调用和结构化输出能力一致；Runtime 通过能力声明决定调用方式，并对不支持的能力做降级。

### 2.4 Sandbox Runtime

为 Agent 提供受控的工具执行环境。v0.2 接入独立的 Agent-env，由其连接 Docker 或 Kubernetes，OmniAssistant 通过工作区接口使用文件和命令能力。

核心功能：

- Sandbox 创建、销毁与状态管理
- Workspace 管理
- Shell 命令执行
- 文件读写
- 命令超时与取消
- CPU / Memory 资源限制
- 执行日志收集
- 工具执行权限控制

长期扩展：

- 独立的 Go Sandbox Service
- 容器池化与环境预热
- Snapshot / Workspace 复用
- Kubernetes Sandbox
- 多租户资源隔离
- Sandbox 生命周期观测

**安全原则：** 默认最小权限；限制文件挂载、网络访问和容器能力；不向执行容器暴露宿主机凭据或 Docker Socket。

### 2.5 Backend Service

负责产品层面的业务能力。

- 用户注册、登录、认证与授权
- Session 管理
- Agent Task 管理（创建、取消、状态查询）
- 异步任务调度
- SSE 流式事件推送
- 数据持久化
- 用户用量统计
- 管理员后台

后续引入 Redis、消息队列和独立 Worker，以支持并发执行、任务恢复和资源管理。

### 2.6 Observability & Evaluation

**Observability**

- Model Request Trace
- Tool Execution Trace
- Agent Step Events
- Token Usage
- Latency Breakdown
- Error Classification
- Sandbox Metrics

**Evaluation**

- Task Success Rate
- Average Agent Steps
- Token / Cost per Task
- Tool Call Success Rate
- End-to-End Latency
- Sandbox Startup Latency
- Failure Recovery Rate

后续支持执行轨迹查看、固定测试任务集与实验对比。

## 3. 技术栈规划

| 模块 | 初期选型 | 后续演进 |
|---|---|---|
| Agent Runtime | Python（自研） | 接入 MCP / Skills 生态；按需拆分为独立 Runtime Service |
| Model Provider | DeepSeek 云端 API | 本地 vLLM / SGLang |
| Sandbox | Agent-env HTTP（Docker / Kubernetes） | 网络策略、租约与环境预热 |
| Backend | v0.5 Java / Spring Boot | 用户、会话、任务和管理后台 |
| Persistence | 内存会话（v0.1） | v0.4 会话 JSONL；v0.5 PostgreSQL 业务数据与 Web 回放 |
| Cache | 本地 CLI 无缓存服务依赖 | v0.5 Redis 通知与缓存 |
| Message Queue | 暂不引入 | v0.5 RabbitMQ 异步派发与结果回传 |
| Observability | JSONL Events | OpenTelemetry / Prometheus / Grafana |
| Frontend | CLI | Web Chat / Admin Dashboard |
| Deployment | Local / Docker Compose | 多服务部署 |

Python 负责 Agent Runtime 和本地 CLI。v0.5 规划由 Java 管理业务状态，Python Worker 复用现有 Runtime 执行任务。

## 4. 核心数据模型

为支持未来的任务恢复、观测和多用户管理，项目从初期就统一以下概念：

| 概念 | 含义 |
|---|---|
| User | 使用 OmniAssistant 的用户 |
| Session | 用户与 Agent 之间的长期会话 |
| Run | 一次具体的 Agent 任务执行实例 |
| Step | Run 内部的一次模型决策或工具执行 |
| Event | 执行过程中产生的结构化事件 |
| Tool Execution | 一次工具调用及其结果 |
| Sandbox | 一个受控的执行环境 |

```text
User
 └── Session
      └── Run
           ├── Step
           │    ├── Model Call
           │    └── Tool Execution
           ├── Events
           └── Sandbox（引用）
```

V0.1 使用内存会话，用 JSONL 保存详细执行事件；后续按需引入 SQLite 持久化状态。V0.1 暂无多用户，User 固定为单一本地用户，数据结构中保留该字段。

## 5. 迭代计划

项目逐步推进，不要求一次性实现全部功能。早期版本的建议周期仅供参考；接下来的 Runtime 优化按下文顺序分轮交付，每轮独立设计、开发和验收。

### V0.1 — Coding Agent CLI

**目标：实现一个能自主完成基本代码任务的 Agent。**

- [x] 基础 CLI 交互
- [x] 统一 Model Provider 接口
- [x] 接入 DeepSeek 云端 API
- [x] 自主实现 Agent Loop
- [x] 原生 Tool Calling
- [x] Tool Registry
- [x] 基础工具：`read_file` / `write_file` / `search_code` / `execute_command`
- [x] 基础 Context Management
- [x] 最大执行步数与工具超时
- [x] 敏感工具调用审批
- [x] 文件操作限制在指定工作目录内
- [x] 基础 JSONL 执行日志

**验收标准：** 给定一个本地代码仓库和明确的代码任务，Agent 能自主阅读代码、定位相关文件、修改代码、运行测试，并向用户输出执行结果。

> ⚠️ V0.1 的 `execute_command` 直接运行在宿主机上，尚无 Sandbox 隔离，因此必须配合审批机制，且仅用于可信的本地仓库。

**建议周期：1–2 周**

### V0.2 — Sandbox Runtime

**目标：为 Agent 提供独立、可控的代码执行环境。**

- [x] 通过工作区接口接入 Agent-env，支持本机和沙箱两种模式
- [x] Run 级沙箱创建与释放
- [x] 文件工具与命令共享远程工作区，支持显式上传和导出
- [x] 命令超时、取消和沙箱生命周期日志
- [ ] 在已部署的 Docker / Kubernetes 实例上验证连接、执行和资源回收

镜像、资源限制和网络策略由 Agent-env 部署配置决定。接入方式见 [沙箱接口](docs/design/contracts.md#agent-env-契约)，服务器部署验收见 [使用指南](docs/usage.md)。

**建议周期：1–2 周**

### V0.3 — Coding Agent 评测

使用 SWE-bench Full 全量 test split 验证仓库修复能力，逐题生成补丁并交给官方评分器。实现与验收方式见 [评测流程](docs/design/overview.md#三种使用入口)。

### 版本方向（原规划）

下表保留版本方向。下一阶段优先补齐 Runtime，Research Agent 等方向在相关基础能力就绪后推进，具体版本号与排期另行确定。

| 阶段 | 方向 |
|---|---|
| V0.4 | Context 与 Memory：上下文压缩、会话持久化、Checkpoint 与任务恢复 |
| V0.5 | [后端服务与 Web 工作台](docs/design/backend.md)。Spring Boot、异步 Worker、沙箱文件交付、审批、SSE、个人用量与管理工作台。[启动与测试](docs/usage.md#v05-web-工作台) |
| V0.6 | Research Agent：Web Search / Fetch、文档解析、报告生成 |
| V0.7+ | MCP / Skills、本地模型接入、Personal Assistant |


### Agent Runtime 优化计划（下一阶段）

按“统一现有执行边界 → 增加可用能力 → 扩展任务协作”的顺序推进。每轮围绕一个可运行场景交付，避免再次进行大范围架构迁移。模块边界及当前缺口见 [Runtime 详细设计](docs/design/agent-runtime.md#8-详细设计)。

| 顺序 | 交付范围 | 验收标准 |
| --- | --- | --- |
| 1. 统一执行环境 Workspace | 实现本地工作区，逐步将文件与命令工具接入统一接口；明确评测 Docker 适配，统一导出、超时、取消和关闭语义 | 同一文件修改任务在本地和 Agent env 均可完成，切换环境无需修改循环及工具业务逻辑；评测限制保持有效 |
| 2. 配置、权限与 Plan | 明确配置来源和生效时机，完善宿主、用户、任务与工具权限组合；实现可阅读分析、受控进入执行阶段的 Plan 模式 | 计划态不能写文件或执行有副作用的命令；自动审批不能覆盖明确拒绝；批准后才能切换到执行阶段 |
| 3. 命令系统与应用路由 | 完善命令注册、参数校验和结构化结果，接入真实配置与权限服务；区分任务、压缩、查询及宿主动作 | 命令可单独测试，未知或不可用命令明确报错，查询不启动模型工具循环；各宿主支持范围清楚 |
| 4. ContextProvider 与 Skills | 区分系统指令、项目规则、环境和 Skill 来源；实现 Skill 解析、索引、显式选择、按需展开及预算检查；采用启动时加载、任务内固定的能力装配 | 用户选择的 Skill 能指导真实任务，记录本次使用的 Skill；不能扩张权限或绕过上下文预算 |
| 5. 一个真实 MCP 服务 | 选定使用场景和服务，打通连接、发现、工具注册、调用、权限、超时及关闭；按所选服务确定认证和重连范围 | 外部与内置工具经过同一执行链路，重名、断连和调用失败均有明确处理 |
| 6. TaskManager 与单个子 Agent | 首先支持主任务委派只读分析并等待结果，明确父子会话、权限、预算、取消和结果归属 | 子会话独立、权限不超过父级，父任务取消后没有遗留执行，用量不重复统计 |

补充约束：

- Plan 必须由工具执行权限落实，不能只靠 Prompt 要求；命令工具也可能修改文件。
- 命令、配置和权限共享同一服务，Web 不必照搬 CLI 的全部斜杠命令。CLI 执行中接收取消命令可单独拆分交付。
- Skills 首版不依赖子 Agent；能力装配先支持静态注册，不提前建设热更新。
- 压缩和会话持久化已有可用实现，不为匹配架构图中的类名重复重构。

#### 按需求推进的扩展

| 模块 | 开发时机与边界 |
| --- | --- |
| 模型流式输出 | 若优先改善 Web 体验，可提前独立开发；完整响应校验通过后才能执行工具，需覆盖中断与重连 |
| LSP | 代码导航、符号引用和诊断需求明确后接入 |
| Plugins | 已有多种扩展且需要统一安装、管理与隔离后建设 |
| Hooks | 权限规则与生命周期稳定后接入，不允许扩张授权 |
| UsageLedger | 出现子任务汇总、计费或用量对账需求时建设，区分累计用量与持久账本 |
| 完整 StateStore | 随实际消费者增加投影，不复制会话、审批等模块的权威状态 |
| Remote、动态能力刷新 | 出现新宿主或运行中刷新需求后，单独设计协议与生命周期 |

#### 每轮开发方式

1. 先写清本轮场景、接口、状态归属、修改范围和验收标准，涉及存储变化时补充迁移方案。
2. 项目负责人 review 设计并确认范围后，再进行代码实现。
3. 完成针对性测试，通过一个实际任务展示结果，并走读主要代码改动。
4. 更新设计文档中的实现范围，再安排下一轮。

第一轮从 Workspace 统一开始。后续权限规则、Skills、MCP 和子 Agent 分轮评审，不一次性实施全部目标架构。

## 6. 非目标

为控制范围，以下内容暂不在考虑之列：

- 自行实现容器运行时或模型推理引擎
- 第一版即支持多租户与分布式部署
- 追求与现有商业 Coding Agent 功能对等

## License

待定。
