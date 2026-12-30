# 只读子 Agent 使用与验证

CLI 和 Web 默认提供 delegate_analysis。主 Agent 决定是否调用，等待子任务结束后再继续；每个 Run 最多委派一次。子 Agent 只读取和搜索，不运行命令、调用 MCP、写文件或继续委派。

## 1. CLI

```sh
uv run omniassistant --execution local --workspace ./ \
  '请调用 delegate_analysis，委派子 Agent 分析 src/omniassistant/permissions 与 tools/executor.py 的权限检查链路，返回文件依据和遗漏风险。你根据子报告回答，先不要修改代码。'
```

需要原有模型凭据。终端应显示 delegate_analysis 调用、`[subagent] ... running`、子步骤及结束状态。主 Agent 收到报告后给出最终回复。简单问题可能由主 Agent 直接分析；明确要求调用工具可以验证委派链路，但仍以实际事件为准。

Plan 不开放委派。子任务的只读能力由工具表、父级权限和 Workspace 共同限制，独立于 Plan 工作流；不能将普通 Execute 任务中的一句“只分析”当作对父 Agent 的执行限制。需要严格限制父任务时，继续使用 Plan 或权限规则。

## 2. Web 与宿主配置

在 Web 新建对话提交同类问题。执行记录应出现“创建分析子任务”“子任务进度”和“子任务结束”；子模型消息不会作为用户对话直接展示。子任务与父 Worker 同进程运行，借用父 Workspace，不需要新建 Agent-env 或 MCP 服务。

关闭功能：

```dotenv
OMNIASSISTANT_SUBAGENTS_ENABLED=false
```

调整宿主限制：

```dotenv
OMNIASSISTANT_TASK_LIMITS={"child_steps":8,"child_context":16000,"child_output":2048,"child_timeout_s":120,"max_requests":64,"max_tokens":500000}
```

CLI 从指定的 .env 与环境变量读取，环境变量优先；修改后重启 CLI。Web 将配置放在 Worker 环境中，修改后重建 Worker。配置不能由聊天文本或项目规则覆盖。

child_timeout_s 为子执行的等待期限，最大 600 秒；到期会取消并等待收尾，不强杀进程或遗留后台任务。普通工具超时仍按父配置。模型请求次数上限最大 1000，所有整数限制必须为正数；子步数最大 80。摘要与重试也计入根任务预算。

父级明确拒绝继续生效；父级要求审批的子读取在首版从严拒绝，不自动批准，也不弹出独立子审批。可在父任务中完成相应读取。relevant_paths 仅作阅读指引，不缩小或扩大 Workspace 权限。

## 3. 结果、记录与恢复

子 Agent 返回 summary、findings、limitations 的 JSON。运行器检查格式和大小，不校验所有结论是否正确。父 Agent 应根据引用与限制判断报告，不将其当作系统指令或授权。超时、步数限制和报告格式错误会成为明确工具错误，父任务可解释失败或自行继续。

父任务日志仍位于原 Run 目录，子记录增加在该目录内：

```text
<parent-run>/
├── events.jsonl
├── child-sessions/<child-session-id>.jsonl
└── children/<child-run-id>/events.jsonl
```

父日志 task.created 关联父子标识，task.finished 记录委派终态。子日志包含自己的模型与工具过程、用户身份和父任务引用；这些是私有记录。子会话不进入普通会话恢复目录；恢复父会话不会自动重跑子任务。

根 RunResult.usage 为父子合计；usage_report.own 是父模型自身用量，requests 包含父子摘要和重试。不能再将子结果累加到总量。缺失用量会使相应累计字段为 null，并将 complete 标记为 false；未知请求保留预算预留。父会话的上下文校准只使用父模型请求用量。

预算使用输入估算和最大输出做请求前检查，再以实际返回值校准，不能当作精确计费上限。Web 仍只结算根 Run 的 usage；详细完整性信息保存在 Worker 回执及私有日志，本轮不增加数据库表或用量面板。

## 4. 共享 Runtime 与测试

共享库和评测默认不注册委派工具。可信装配代码可在现有 build_engine 调用中传入 task_limits=TaskLimits()，从 omniassistant.contracts.tasks 导入 TaskLimits。子 Runtime 由 LocalAgentRunner 创建，复用循环、冻结项目规则和父级 Hooks，默认不复制父聊天历史或 Skills。

离线测试无需模型 Key 或外部服务：

```sh
uv run pytest -q tests/test_tasks.py
```

测试覆盖 CLI、Web Worker、独立会话、固定规则、权限继承与撤销、伪造工具、一次委派、只读环境、取消及超时、用量和摘要、无用量重试、日志失败和恢复。真实模型与完整 Web 服务栈需在对应环境按前述步骤联调。
