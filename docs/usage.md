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

### Docker 沙箱里的 HTTP 客户端

在 Agent-env Manager 使用的 Docker 主机上，从 OmniAssistant 项目根目录执行以下命令。第一步基于现有 Alpine Python 沙箱保留其工具和入口，第二步检查新镜像能否访问成都天气接口。验证成功后再更新 Manager 已配置的镜像标签。

```sh
docker build --build-arg BASE_IMAGE=agent-env-worker-python:v2 -t agent-env-worker-python:v2-curl - < deploy/Dockerfile.python
docker run --rm --entrypoint curl agent-env-worker-python:v2-curl -fsS --max-time 15 'https://api.open-meteo.com/v1/forecast?latitude=30.57&longitude=104.07&current=temperature_2m&timezone=Asia%2FShanghai'
docker tag agent-env-worker-python:v2-curl agent-env-worker-python:v2
```

在运行工作台的主机更新 OmniAssistant Worker，以启用新的命令启动错误提示，然后在 Web 对话中提交一次新的天气查询。新任务会创建新的沙箱。

```sh
docker compose --env-file .env -f deploy/docker-compose.yml up -d --build --no-deps worker
```

## 2. 调度机制

CLI 在启动时选择执行环境工厂，QueryEngine 为每个 Run 创建一个 Workspace 对象，再通过 ToolContext.execution 交给工具：

```python
# cli.py 中的装配逻辑（简化）
mode = arguments.execution or ("sandbox" if manager_url else "local")
if mode == "sandbox":

    def execution_factory(session, events):
        return AgentEnvWorkspace(
            manager_url, session.workspace, events, uploads, exports, manager_token=token
        )
else:

    def execution_factory(session, events):
        return LocalWorkspace(session.workspace)
```

所有工具使用同一接口，不再按 execution 是否存在分支。例如，命令工具调用：

```python
output = await context.execution.command(argv, cwd, timeout_s, limit)
```

LocalWorkspace 负责本地文件和进程，AgentEnvWorkspace 负责远程沙箱。评测入口注入 EvaluationWorkspace，文件保留在临时检出目录，命令进入挂载该目录的受限 Docker；不需要替换命令工具。

切换环境由入口配置决定，Prompt 根据环境标签补充对应说明。QueryEngine 在普通任务成功后调用导出，在所有结束路径等待关闭；本地不额外导出，沙箱首次使用时惰性创建，远程故障不会自动回落本地。

Workspace 接口与架构见[执行环境设计](design/agent-runtime.md#842-执行环境workspace-协议)。离线回归执行 `uv run pytest -q`。Docker 引擎启动后，可单独验证评测工作区：

```sh
OMNI_WORKSPACE_DOCKER_TEST=1 uv run pytest -q tests/test_workspaces.py -k real_docker
```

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

部署验收的完整流程见 [使用指南中的 Web 验收](#v05-web-工作台)，沙箱接入设计见 [沙箱契约](design/contracts.md#agent-env-契约)。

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

用 `--timeout` 指定单题推理秒数，`--retry-errors` 重试已记录的推理错误。`--namespace none` 使用本机构建的官方评分镜像。新模型、适配器或推理环境使用新的输出目录。内置适配器默认用 `python:3.12` 执行 Agent 的命令，可通过 `OMNI_EVAL_IMAGE` 指定其他推理镜像。对于自定义 Agent，`--agent` 接受可执行文件路径，协议见 [系统评测说明](design/overview.md#三种使用入口)。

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

## v0.5 Web 工作台

在项目根目录的 `.env` 填写 [.env.example](../.env.example) 中的四个服务密钥。每个密钥可以用 `openssl rand -hex 32` 单独生成。配置 DeepSeek 凭据和从 Worker 容器可达的 Agent-env Manager 地址。需要初始管理员时设置 `ADMIN_USERNAME` 和 `ADMIN_PASSWORD`（至少 12 个字符）。首次创建账号后可设置 `ALLOW_REGISTRATION=false` 并重新启动 backend。

```sh
docker compose --env-file .env -f deploy/docker-compose.yml up --build -d
```

打开 [本地工作台](http://127.0.0.1:8080)。直接输入问题并按 Enter 发送，首条消息会创建会话。Shift+Enter 换行。可以用加号或拖放添加附件。左侧「新对话」开始普通对话；需要归档到项目时，在「项目」分组创建或打开项目，点「在项目中新建对话」。一个项目可以包含多条对话，原有的自建工作区会显示为项目。点击左栏「项目」或「对话」可分别收起列表。

左下角圆环显示当前对话最近一次任务结束时的上下文占用。悬停、点击或用 Tab 聚焦圆环，可查看估算的 token 数、输入预算和各部分占用，也可手动压缩上下文。

写文件和执行命令默认逐次审批。开启左下角「自动审批」后，服务端会为当前账号所有对话自动批准工具调用，包括尚未过期的待审批请求。设置在刷新或关闭页面后仍然生效，关闭开关后，后续请求恢复人工审批。刷新后仍可查看待办审批、运行状态和已完成的产物。同一会话的下一轮默认使用最近成功的文件版本，新上传的同名文件优先。改动的输入文件会自动导出。通过 API 可使用 `export_paths` 指定新文件的导出路径。取消任务、拒绝审批或导出失败时，会话保留此前版本。

四个 Compose 数据卷类别分别存放业务数据库、中间件数据、快照及产物、Worker 私有日志。Worker 可以在支持跨进程文件锁的共享卷上扩容。管理员在管理页查看用户、Run、模型和用量。每日额度按 UTC 当日已结算用量在提交时检查。模型价格单位为每百万 token，未知用量在报表中单独统计。

### 本机开发与测试

```sh
uv sync --locked
uv run pytest -q
mvn -f backend/pom.xml package
npm --prefix frontend ci
npm --prefix frontend run build
```

隔离集成测试需要 Java 21、Docker Compose、构建好的后端 JAR 和 Python Worker 依赖。测试脚本创建专属 Compose 项目和临时凭据，使用随机回环端口，结束时移除该测试项目的容器与卷。测试使用真实 PostgreSQL、RabbitMQ、Redis 和本机 HTTP 模型及沙箱替身。

```sh
uv pip install --python .venv/bin/python -r src/omniassistant/worker/requirements.txt
.venv/bin/python deploy/test_stack.py
```

Docker Hub 不可用时可通过 `RABBIT_IMAGE` 配置 RabbitMQ 镜像地址。开发时单独启动前端可运行 `BACKEND_URL=http://127.0.0.1:8080 npm --prefix frontend run dev`。前端代理将 `/api` 转交给后端。

如需同时验收浏览器工作台，先构建前端并把 `OMNI_TEST_BROWSER` 设为本机 Chrome 可执行文件路径，再运行同一个测试脚本。浏览器会使用临时配置和测试账号完成注册、上传、刷新后审批及下载。

### macOS 从零启动并完成一次 Web 验收

以下命令在 zsh 执行。如果只想先验证代码，可直接跳到第 6 步。若希望亲自在网页发起任务并使用自己的 DeepSeek 和 Agent-env，请从第 1 步开始。

#### 1. 准备 Docker 和项目目录

启动 Docker Desktop，等待引擎就绪，再打开终端执行：

```sh
cd /Users/guowei/Code/OmniAssistant
docker info --format '{{.ServerVersion}}'
docker compose version
```

第一条 Docker 命令应输出服务端版本。通过 Compose 启动时，Java、Node.js 和 Python 由镜像提供。首次构建需要能下载基础镜像、Maven、npm 和 Python 依赖。

#### 2. 配置根目录的 .env

如果已经用 CLI 跑通过 DeepSeek，保留现有配置。下面的命令只在文件不存在时复制模板：

```sh
test -f .env || (umask 077 && cp .env.example .env)
open -e .env
```

对照下表在文件中补齐或修改同名条目。四个服务密钥各运行一次 `openssl rand -hex 32`，将各自的结果填入对应项。已经初始化过的服务请沿用原值。

| 配置项 | 本机测试怎么填 |
| --- | --- |
| `PGPASSWORD`、`MQ_PASSWORD`、`JWT_KEY`、`WORKER_TOKEN` | 分别用于 PostgreSQL、RabbitMQ、签发登录令牌和 Worker 调用后端。使用四个独立生成的十六进制字符串 |
| `OMNIASSISTANT_API_KEY` | 填已验证的 DeepSeek API Key。已有 `DEEPSEEK_API_KEY` 时也支持沿用 |
| `OMNIASSISTANT_AGENT_ENV_URL` | 填已部署的 Agent-env Manager 基础地址，带协议和端口。若 Manager 在这台 Mac 上，可填 `http://host.docker.internal:实际端口` |
| `OMNIASSISTANT_AGENT_ENV_TOKEN` | Manager 前面的网关要求 Bearer Token 时填写 |
| `WEB_PORT` | 默认 `8080`。若本机 Manager 已占用 8080，可改为 `18080` |
| `ALLOW_REGISTRATION` | 首次手动注册保留 `true` |
| `ADMIN_USERNAME`、`ADMIN_PASSWORD` | 要查看管理页时一起填写，选择独立管理员用户名，密码至少 12 个字符。启动后直接用这组凭据登录 |

这里有两个不同的 Worker。Compose 中的 OmniAssistant Worker 负责接任务；Agent-env 返回的沙箱 Worker 负责读写文件和执行命令。前者必须能访问 Manager **以及 Manager 返回的沙箱地址**。特别是远程 Manager 返回 `127.0.0.1` 时，这个地址在 Compose 容器内会指向它自己，需要在 Agent-env 侧提供可达的路由。

#### 3. 构建并检查工作台

在项目根目录定义一个快捷命令。后续示例沿用它，新开终端时需重新执行前两行：

```sh
cd /Users/guowei/Code/OmniAssistant
omniweb() { docker compose --env-file .env -f deploy/docker-compose.yml "$@"; }
omniweb config --quiet
omniweb up --build -d
omniweb ps
omniweb port frontend 80
```

`config --quiet` 成功时无输出。正常情况下 `postgres`、`redis`、`rabbit`、`backend`、`worker`、`frontend` 六项都在运行，PostgreSQL 和 RabbitMQ 会显示 healthy。端口以最后一条输出为准。等后端启动后，在同一个终端检查：

```sh
web="http://$(omniweb port frontend 80)"
curl -s -o /dev/null -w '首页 HTTP %{http_code}\n' "$web/"
curl -s -o /dev/null -w '未登录访问 API HTTP %{http_code}\n' "$web/api/v1/auth/me"
open "$web"
```

首页预期 **200**，未登录的身份接口预期 **401**。二者同时符合，说明前端静态资源和 Nginx 到后端的代理都已就绪。刚启动时 API 短暂返回 502，可稍等后重试。

#### 4. 在网页完成一个可核对的任务

1. 在终端运行 `mkdir -p ~/Downloads/omni-web-demo`，再运行 `printf 'original\n' > ~/Downloads/omni-web-demo/sample.txt` 准备输入文件。
2. 在登录页点「创建账号」→「注册并登录」，或直接使用第 2 步配置的管理员账号。
3. 把刚准备的 `sample.txt` 拖入输入框，或点「＋ 附件」选择文件，等到显示「已上传」。
4. 修改已有附件时可以直接提交，成功后会自动出现预览和下载按钮。
5. 在「任务」中输入下方提示词并提交。这一步会调用真实 DeepSeek API。

   > 读取 sample.txt，然后使用 write_file 将文件内容改成单独一行 verified。写完后再读取一次确认，最后告诉我确认结果。

6. 当页面展示写文件审批时，检查目标路径和变更内容。可以先刷新页面，确认审批仍在，再点「批准一次」。
7. 等任务完成，在本次回答下方的「本次生成的文件」点「下载 sample.txt」，打开**下载的产物**，确认内容是 `verified`。最初上传的文件仍保留 `original`。在「用量」中查看本次运行的统计。

#### 5. 查看日志、停止和下次启动

```sh
omniweb logs --tail=100 backend worker
omniweb logs -f worker
```

按 Ctrl+C 退出日志跟踪。常见问题可以按发生位置定位：

| 现象 | 从哪里查 |
| --- | --- |
| `config --quiet` 提示变量 required | 检查根目录 .env 中四个服务密钥是否都已填写并保存 |
| 启动提示端口被占用 | 更改 .env 中的 WEB_PORT，重新执行 `omniweb up -d`，再查询前端端口 |
| 首页正常，但 API 持续返回 502 | 查看 `omniweb logs --tail=100 backend postgres rabbit`，确认后端已连上数据库和消息队列 |
| 任务一直排队 | 检查 `omniweb ps` 和 Worker 日志；管理员可在管理页查看在线 Worker 数量 |
| 已登录但任务报告 DeepSeek HTTP 401 | 检查 Worker 使用的模型凭据。修改 .env 后运行 `omniweb up -d worker` 使容器加载新值 |
| 工具调用时出现沙箱连接错误 | 从 OmniAssistant Worker 容器视角检查 Manager 和沙箱 Worker 的地址。浏览器可打开 Manager 只证明宿主机可达 |

结束和恢复使用同一个项目目录及 .env：

```sh
omniweb down       # 停止服务，保留数据库、快照和产物卷
omniweb up -d      # 下次继续使用已有镜像和数据
```

#### 6. 可选：不使用真实模型和沙箱的自动验收

准备 Docker Desktop、uv、JDK 21 和 Maven。先用 `mvn -v` 和 `java -version` 确认都使用 Java 21。在项目根目录执行：

```sh
uv sync --locked
.venv/bin/python -m pytest -q
mvn -f backend/pom.xml package
uv pip install --python .venv/bin/python -r src/omniassistant/worker/requirements.txt
.venv/bin/python deploy/test_stack.py
```

最后一条会独立启动临时 PostgreSQL、RabbitMQ 和 Redis，运行本机后端 JAR 和 Python Worker，并使用测试用的模型和 Agent-env HTTP 服务。预期 pytest 汇总出现 `1 passed`，随后脚本清理临时容器和卷。这个流程可以与第 3 步的工作台并存。

若还要自动走一遍浏览器注册、上传、刷新后审批和下载流程，准备好 Node.js 22.12 或更高的 22.x、npm 和本机 Chrome，然后执行：

```sh
npm --prefix frontend ci
npm --prefix frontend run build
OMNI_TEST_BROWSER='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' \
  .venv/bin/python deploy/test_stack.py
```
