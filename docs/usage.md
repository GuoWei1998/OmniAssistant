# 使用指南：两种工具执行方式

OmniAssistant 的四个 Coding 工具（`read_file` / `write_file` / `search_code` / `execute_command`）名称和参数完全一致，但**执行位置**由启动配置决定：`local` 在本机文件系统和进程里执行，`sandbox` 在 agent-env 沙箱（Docker 容器或 Kubernetes Pod）里执行。

## 1. 两种方式一览

| | local（v0.1） | sandbox（v0.2） |
| --- | --- | --- |
| 文件读写 | 直接读写 `--workspace` 目录 | 通过 worker 的 `/files` 接口读写**远程工作区** |
| 命令执行 | 本机子进程（进程组管理） | 通过 worker 的 `/execs` 接口在容器里执行 |
| 输入输出 | 工作区就是执行位置 | `--upload` 显式送入，`--export` 显式取回 |
| 审批 | 写文件与命令逐次审批，非交互自动拒绝 | 同左，审批预览标注 `Environment: sandbox` |
| 适用 | 可信的本地仓库 | 需要隔离、可复现或远程执行的场景 |
| 依赖 | 无 | agent-env manager 可达，且 manager 返回的 worker 地址可达 |

## 2. 调度机制

CLI 在启动时组装 `execution_factory`（`src/omniassistant/cli.py`），Runtime 只接收工作区工厂：

```python
# cli.py 中的分派逻辑（简化）
mode = arguments.execution or ("sandbox" if manager_url else "local")
if mode == "sandbox":

    def execution_factory(session, events):
        return AgentEnvWorkspace(
            manager_url, session.workspace, events, uploads, exports, manager_token=token
        )
else:
    execution_factory = None
```

工厂产出的 `ExecutionWorkspace` 注入 `ToolContext.execution`。每个工具在 `execute` 里按这个字段分支：

```python
# 例如 execute_command：
if context.execution:                     # sandbox：远程执行
    output = await context.execution.command(argv, cwd, timeout_s, limit)
else:                                     # local：本机子进程
    process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, ...)
```

因此**切换执行方式不改工具、不改模型提示、不改 Runtime**，只有 CLI 参数不同。Runtime 以 Run 为粒度管理沙箱生命周期：首次文件操作或获批命令时惰性创建，退出路径上始终尝试释放。

## 3. 本地执行

```sh
uv sync --locked
cp .env.example .env   # 填入 OMNIASSISTANT_API_KEY

uv run omniassistant --workspace /path/to/repo --execution local "阅读代码并说明项目入口"
```

写文件与执行命令前，终端会展示 diff 或完整 argv 并要求输入 `y`/`yes`。非交互 stdin（管道、脚本重定向）一律拒绝这两类操作。Ctrl+C 取消任务并清理当前命令的进程组。命令在宿主机运行，只用于可信仓库。

## 4. 沙箱执行

### 4.1 前提

1. 部署 agent-env manager（docker 或 kube 后端），确认 `/healthz` 返回 200；
2. 调用方机器能访问 manager，**并且**能访问 route 返回的 worker 地址——docker 后端返回 manager 主机的回环地址（需同机运行），kube 后端返回 Pod IP（需同 VPC 或 Pod 网段可达）。

### 4.2 运行

```sh
export OMNIASSISTANT_AGENT_ENV_URL='http://127.0.0.1:8080'   # 或写入 .env

uv run omniassistant --execution sandbox --workspace /path/to/repo \
  --upload main.go --export report.txt \
  "定位并修复失败测试，然后运行相关测试并报告"
```

配置了 `OMNIASSISTANT_AGENT_ENV_URL` 后默认就是沙箱模式，`--execution local` 可显式回退。`--upload`/`--export` 是用户显式授权的传输（各最多 64 个文件、合计 64 MiB）；导出在 Run 正常完成后落盘到 `<workspace>/.omniassistant/runs/<run_id>/exports/`，由用户审查后应用到本地。

### 4.3 验收检查

每次 Run 的事件日志在 `<workspace>/.omniassistant/runs/<run_id>/events.jsonl`。沙箱模式应看到完整事件链，且 `tool.started` 的 `environment` 为 `sandbox`：

```sh
jq -r .type "$run_dir/events.jsonl" | grep sandbox
# sandbox.created / sandbox.ready / sandbox.exported / sandbox.closed
```

同时确认资源回收：向 manager 查询创建事件里的 sandbox ID 应返回 404，或由部署方检查对应容器 / Pod 已消失。

### 4.4 故障速查

| 现象 | 排查 |
| --- | --- |
| 启动即报 `sandbox_startup` | manager 地址错误或 worker 一直 pending（镜像拉取失败） |
| `sandbox_connection` | 数据面不可达：检查 manager 返回的 worker 地址与调用方网络位置 |
| 命令结果 `sandbox_command_unknown` | 提交或读取结果不确定，已尝试取消执行；保守失败，不自动重放、不回退本机 |
| 导出失败 | 报告的 `--export` 文件未生成；导出目录不会只写一部分 |
| `Manager 不可达`（`--agent-env-url` 指向错误端口） | 工具报沙箱错误，绝不会静默回退到本机执行 |

## 5. 示例代码

`examples/` 下提供可运行示例：

```sh
# 不需要模型的工具级演示：同一套工具分别在本机和沙箱执行
uv run python examples/workspace_demo.py local  /tmp/demo-workspace
uv run python examples/workspace_demo.py sandbox /tmp/demo-workspace \
  --manager http://127.0.0.1:8080 --upload message.txt --export message.txt

# 完整 Agent 端到端（需要模型凭据与交互审批）
bash examples/run_local.sh /tmp/demo-workspace
bash examples/run_sandbox.sh /tmp/demo-workspace
```

部署验收的完整流程见 [v0.2 验证指南](v0.2-verification.md)，沙箱接入设计见 [v0.2 设计](v0.2-design.md)。

## 运行 v0.3 评测

在项目根目录执行。默认的 `offline` 模式使用固定的模型响应和真实 Agent Loop，适合在提交代码前检查工具、审批和评分器。每次执行都会新建实验目录，进度写到 stderr，结束时显示分类通过数和报告路径。

```sh
uv sync --locked
uv run omni-eval run --suite coding-smoke --profile offline
```

评估模型实际完成任务的能力时，沿用 v0.2 的 `OMNIASSISTANT_API_KEY`、`OMNIASSISTANT_AGENT_ENV_URL` 和可选 Manager token。Worker 镜像需要提供 `python3` 和支持 `-print0` 的 `find`。下例会对 5 道能力题各调用模型 3 次独立完成任务，每次任务可发起多轮模型请求并产生 API 费用。单独的审批回归题由离线模式执行。`--environment-id` 可填部署中实际使用的 Worker 镜像摘要，便于识别环境变化。

```sh
uv run omni-eval run --profile deepseek-sandbox --repeat 3
```

每次尝试使用新会话和新工作区。代码修复题会在另一个新沙箱中加载导出文件、调用待测函数，评测进程逐项核对返回值。只允许写入题目指定文件。允许执行公开测试的题目会在任务中给出固定命令。用 `--model` 切换 DeepSeek 模型，用 `--max-steps`、`--trial-timeout` 和 `--grader-timeout` 设置步数、单次任务和评分时限（秒）。运行退出码为 0 表示全部通过，1 表示有失败、错误或配置问题，130 表示取消。

默认实验目录为 `.omniassistant/evals/<experiment_id>/`。先看 `report.json` 的 `by_category` 和 `per_case`。再按题号、尝试序号在 `trials.jsonl` 查 `verdict`、逐项断言 `checks` 以及相对于实验目录的 `log`、`artifacts`。其中 `fail` 表示任务未达到要求，`error` 表示运行环境或评分过程出错。`manifest.json` 保存任务集摘要、模型、预算与执行环境。原始 Run 日志留在每次尝试的独立工作区，程序评分沙箱的生命周期日志保存在对应尝试下的 `grading-events.jsonl`。

把两次运行打印的实验目录传给 `compare`，即可按题和尝试序号查看通过状态、步数、Token 和耗时变化。任务集或环境有差异时会显示两份汇总。`run` 和 `compare` 都支持 `--json`。

```sh
uv run omni-eval compare "$BASELINE_DIR" "$CANDIDATE_DIR"
```
