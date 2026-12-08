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

在项目根目录准备两个环境。应用环境负责运行 OmniAssistant，评测环境单独安装 SWE-bench。需有 Git、Docker CLI、运行中的本地 Docker Engine，以及可访问 Hugging Face、GitHub、镜像仓库和模型 API 的网络。配置项目 `.env` 中的 DeepSeek 凭据和模型。全量推理会发起多轮计费请求，评分会下载或构建大量镜像；建议使用有充足磁盘的 Linux x86-64 机器。

```sh
uv sync --locked
uv venv --python 3.12 evaluation/.venv
uv pip install --python evaluation/.venv/bin/python -r evaluation/swe_bench/requirements.txt
evaluation/.venv/bin/python -m evaluation.run swe-bench --output .omniassistant/evals/full-01
```

默认对全部 2,294 题依次推理，再以两个评分 worker 运行官方 harness。同一目录复用数据快照、仓库缓存和已落盘的预测。可以按阶段执行，或恢复中断的实验：

```sh
evaluation/.venv/bin/python -m evaluation.run swe-bench --phase predict --output .omniassistant/evals/full-01
evaluation/.venv/bin/python -m evaluation.run swe-bench --phase grade --workers 4 --output .omniassistant/evals/full-01
```

快速试跑可用 `--sample-ratio` 指定比例，范围为 `0 < 比例 ≤ 1`，题数向上取整。例如随机抽取 1%（23 题）：

```sh
evaluation/.venv/bin/python -m evaluation.run swe-bench --sample-ratio 0.01 --seed 42 --output .omniassistant/evals/sample-01
```

新实验省略 `--seed` 会随机抽题；相同数据快照和种子可复现实验选题。样本 ID 保存在 `manifest.json`，同目录续跑或单独评分可省略抽样参数。抽样报告的解决率以实际抽中题数为分母。

用 `--timeout` 指定单题推理秒数，`--retry-errors` 重试已记录的推理错误。`--namespace none` 使用本机构建的官方评分镜像。新模型、适配器或推理环境使用新的输出目录。内置适配器默认用 `python:3.12` 执行 Agent 的命令，可通过 `OMNI_EVAL_IMAGE` 指定其他推理镜像。对于自定义 Agent，`--agent` 接受可执行文件路径，协议见 [v0.3 设计](v0.3-design.md)。

完成后查看 `summary.json` 的 `resolved_rate`、`agent_errors` 和 `errors`，沿 `official_report` 查看官方逐题 ID 清单。存在推理或评分错误时全流程返回非零，并保留已生成的结果。

## v0.4 会话与上下文

在工作区根目录的 `AGENTS.md` 中填写项目约定，例如测试命令。交互会话还会读取
`~/.omniassistant/AGENTS.md`；单次任务采用相同规则，SWE-bench 只加载题目工作区的文件。
会话开始时固定这些指令，使用 `/new` 或恢复会话时重新加载。

```sh
uv run omniassistant --workspace .
uv run omniassistant --workspace . --resume last
uv run omniassistant --workspace . --resume "$SESSION_ID" "继续验证上一次的修复"
```

交互时用 `/context` 查看输入估算、校准量、触发线、硬上限和最近一次普通模型请求的缓存命中率；
`/compact 保留失败测试和已经尝试的方法` 会发起一次带重点的摘要。自动清理和摘要的开关及阈值见
[.env.example](../.env.example)。清理或摘要事件可在终端和 Run 的 `events.jsonl` 查看。

会话 ID 是 `.omniassistant/sessions/` 中 JSONL 文件的文件名（去掉扩展名）。恢复会话后，
工具从新任务继续执行；若上个 Run 异常退出，应先检查工作区和已发生的改动。沙箱每个 Run
重新创建，按需要重新指定上传文件。
