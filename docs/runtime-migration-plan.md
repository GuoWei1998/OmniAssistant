# Agent Runtime 迁移计划（临时）

本清单依据 agent_runtime_architecture.md v2，记录实施状态。阶段 A 要求 CLI、Web Worker 和评测一次切换到同一新主干，并处理存量数据；阶段 B 按能力单独交付。

## 阶段 A：核心迁移

- [x] 拆分 QueryEngine、QueryLoop、RunContext 和 ModelGateway，移除 AgentRuntime 接口。
- [x] 切换 CLI、Web Worker、评测和安装入口，拆分公共模型、工作区协议和具体适配器。
- [x] 拆分工具调度、审批、会话写入和日志实现。单写租约由 JournalRepository 持有，会话写入先提交再应用。
- [x] 提供版本化 Journal 和 Worker Receipt、旧数据的离线副本迁移工具。
- [x] 提供基础 CLI 命令、运行状态投影及 QueryEngine 取消入口。
- [ ] 完整的跨宿主命令协议、配置和权限状态视图、能力快照、任务与扩展端口。
- [ ] 按设计最终冻结公开请求、事件及结果协议，并验收对应的消费者。

现有 Web API 和前端通过原有后端任务入口访问共同运行时。自动审批继续由后端决定。StateStore 当前投影进度和终止状态，会话内容由会话对象和 Journal 保存。

### 存量数据及回退

先暂停任务入口，等待进行中的 Run 结算，并对账副作用状态不明的任务。停止写入本地 CLI 数据或 Worker 私有目录后，为每处数据执行以下命令。源目录应是同时包含 `sessions/` 和 `runs/` 的运行时根目录，目标目录必须是新路径。

```sh
uv run python deploy/migrate_runtime.py /path/to/old-runtime /path/to/new-runtime
```

迁移工具校验并复制 Journal 和 Receipt，将未版本化记录写为版本 1，保留已版本化的 Run Trace 和未完整写入的日志尾片段。目标目录验证后再切换到新代码和新目录。若要回退，停止入队并对账新任务后，恢复旧版本代码及对应的原数据目录。已有回执由 Worker 重放，迁移工具不执行任务。

## 阶段 B：扩展能力

- [ ] 分别设计验收并实现 MCP、LSP、Skills、Plugins。
- [ ] 实现 Plan、Hooks、Task、多 Agent 和 Remote。
- [ ] 根据产品范围实现流式展示、只读工具并发和领域 Profile。

## 验收原则

迁移前后的行为以现有测试和新增的契约、异常与端到端测试验证。外部副作用未知时保留执行证据，禁止自动重放。迁移期间不把尚未落地的能力标记为已完成。
