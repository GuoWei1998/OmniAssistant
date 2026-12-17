# OmniAssistant 当前架构

v0.5 提供 Web 工作台和 CLI 两个入口，共用 Python Agent Runtime。Web 任务通过独立的 Agent-env 服务在沙箱中执行；CLI 还支持直接读写启动机器上的工作区。顶层 evaluation/ 通过任务与预测文件运行 SWE-bench，独立于网页请求链路。

## 一次网页任务如何执行

```mermaid
flowchart LR
    UI[浏览器 / React] -->|HTTP 与 SSE| API[Nginx → Spring Boot]
    API -->|事务写入 Run 与 outbox| PG[(PostgreSQL)]
    API -->|发布任务| MQ[RabbitMQ]
    MQ --> W[Python Worker]
    W -->|认领与续租| API
    W --> RT[Agent Runtime]
    RT --> M[DeepSeek]
    RT -->|工具调用| S[Agent-env Manager 与沙箱 Worker]
    W -->|事件、审批请求、结果| MQ
    MQ --> API
    API --> R[(Redis)]
```

1. **选择输入。** 浏览器上传文件，后端保存不可变快照和路径清单。提交任务时固定快照、模型配置和需要导出的路径。会话承载跨轮对话，每次 Run 单独选择文件输入。
2. **排队和领取。** 后端在一个数据库事务里创建 Run 和待发送记录，后台发布到 RabbitMQ。Worker 领取任务后向后端认领执行权并续租。消息重复投递时通过认领状态和本地执行记录协调处理。
3. **调用模型和工具。** Runtime 组装上下文，循环请求模型、执行工具并回填结果。Web Worker 使用 Agent-env 适配器，首次文件操作时创建沙箱并上传快照。Manager 提供沙箱路由，文件和命令请求直接访问路由指定的沙箱 Worker。
4. **用户审批。** 写文件或执行命令需要网页确认。后端持久化决定，Worker 获取决定后继续。浏览器通过 SSE 接收进度，重新打开会话时加载历史并按事件序号续读。
5. **交付文件。** 成功运行比较沙箱文件和输入清单，自动导出改动过的输入文件，并导出显式选择的路径。后端在结算 Run 时登记产物清单与结果快照，推进会话当前版本。每轮产物按用户身份提供下载。下一轮沿用会话快照，新上传的同路径附件优先。

## 阅读代码的入口

| 要回答的问题 | 从哪里开始 |
|---|---|
| 网页怎样提交任务、恢复消息和展示审批？ | [WorkspaceChat.tsx](../frontend/src/WorkspaceChat.tsx)、[api.ts](../frontend/src/api.ts) |
| 谁可以读取快照和下载产物？ | [FilesApi.java](../backend/src/main/java/com/omniassistant/FilesApi.java) |
| Run 的状态、事务、队列和重放由谁管理？ | [Runs.java](../backend/src/main/java/com/omniassistant/Runs.java)、[Messaging.java](../backend/src/main/java/com/omniassistant/Messaging.java)、[WorkApi.java](../backend/src/main/java/com/omniassistant/WorkApi.java) |
| 网页任务如何进入模型循环？ | [Web Worker](../src/omniassistant/entrypoints/web_worker.py) → [QueryEngine](../src/omniassistant/runtime/query_engine.py) |
| 上下文和恢复记录在哪里？ | [context/](../src/omniassistant/context/)、[JournalRepository](../src/omniassistant/infrastructure/persistence/journal.py) |
| 谁负责沙箱生命周期？ | [agent_env.py](../src/omniassistant/adapters/agent_env.py) |
| CLI 从哪里选择本地执行？ | [cli.py](../src/omniassistant/entrypoints/cli.py) |

## 数据与部署边界

PostgreSQL 保存用户、工作区、会话、Run、审批、事件和产物元数据。Redis 支持登录令牌刷新、在线状态和实时事件分发。RabbitMQ 负责跨进程投递。文件内容使用快照卷和产物卷；Worker 私有卷保存会话与执行恢复记录。浏览器只接收面向用户的事件和授权下载的产物。

Compose 在本机或服务器启动六个服务，入口为 Nginx。Agent-env 单独部署。一次网页任务涉及三段独立网络连接：浏览器访问工作台，OmniAssistant Worker 访问 DeepSeek 和 Manager，OmniAssistant Worker 访问 Manager 返回的沙箱地址。工具内部发起的公网请求使用沙箱自己的网络。部署与验收步骤见[使用指南](usage.md)。
