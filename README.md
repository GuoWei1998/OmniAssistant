# OmniAssistant

> 一个可扩展的个人 AI 助手，覆盖编码、研究与日常任务。

**OmniAssistant** 是一个通用型个人 AI Agent 系统，目标是构建一套**可扩展、可观测、可持续演进**的智能体平台。

项目从 **Coding Agent** 场景切入，逐步扩展到 Research Agent 和个人任务自动化。系统以自主实现的 Agent Runtime 为核心，配套可插拔的模型服务、独立的 Sandbox 执行环境、后端服务以及可观测与评测体系。

除了"Agent 能不能完成任务"，项目同样关注执行过程的**可靠性、安全性、可恢复性与性能**。

> **当前状态：** 已实现 v0.2 沙箱执行。v0.3 在顶层 `evaluation/` 提供 SWE-bench Full 全量推理与官方评分入口。详见[评测使用指南](docs/usage.md#运行-v03-评测)。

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

使用方式、配置和代码结构见 [开发指南](docs/development.md)；`local` 与 `sandbox` 两种工具执行方式的选择、命令与示例见 [使用指南](docs/usage.md)；执行流程与接口约定见 [v0.1 设计](docs/v0.1-design.md)，测试结果见 [验收记录](docs/v0.1-acceptance.md)。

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

项目逐步推进，不要求一次性实现全部功能。周期为单人业余开发的粗略估计，以实际为准。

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

镜像、资源限制和网络策略由 Agent-env 部署配置决定。接入方式见 [V0.2 设计](docs/v0.2-design.md)，服务器部署验收见 [V0.2 验证指南](docs/v0.2-verification.md)。

**建议周期：1–2 周**

### V0.3 — Coding Agent 评测

使用 SWE-bench Full 全量 test split 验证仓库修复能力，逐题生成补丁并交给官方评分器。实现与验收方式见 [v0.3 评测设计](docs/v0.3-design.md)。

### 后续方向（草案，待细化）

| 阶段 | 方向 |
|---|---|
| V0.4 | Context 与 Memory：上下文压缩、会话持久化、Checkpoint 与任务恢复 |
| V0.5 | [后端服务与 Web 工作台](docs/v0.5-design.md)。Spring Boot、异步 Worker、沙箱文件交付、审批、SSE、个人用量与管理工作台。[启动与测试](docs/usage.md#v05-web-工作台) |
| V0.6 | Research Agent：Web Search / Fetch、文档解析、报告生成 |
| V0.7+ | MCP / Skills、本地模型接入、Personal Assistant |

## 6. 非目标

为控制范围，以下内容暂不在考虑之列：

- 自行实现容器运行时或模型推理引擎
- 第一版即支持多租户与分布式部署
- 追求与现有商业 Coding Agent 功能对等

## License

待定。
