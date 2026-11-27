# OmniAssistant 开发与使用

v0.1 已实现单 Agent Coding CLI。CLI 负责交互与组装，Runtime 负责任务循环，模型适配和工具执行各自独立。设计依据见 [v0.1 设计](v0.1-design.md)。

v0.2 可通过 `--execution sandbox` 接入 Agent-env。配置 `OMNIASSISTANT_AGENT_ENV_URL` 后，CLI 默认使用沙箱，可以通过 `--execution local` 显式选择本机。沙箱的文件输入和输出使用 `--upload` 与 `--export`。配置和部署验收见 [v0.2 设计](v0.2-design.md)及 [v0.2 验证指南](v0.2-verification.md)。

## 启动

需要 Python 3.12+、uv，以及本地 POSIX 系统（macOS / Linux）。

```sh
uv sync --locked
cp .env.example .env
```

在 `.env` 中填写 `OMNIASSISTANT_API_KEY`，也可以通过进程环境设置 `DEEPSEEK_API_KEY`。已有环境变量优先于 `.env`。CLI 默认只读取启动目录的 `.env`；使用 `--env-file` 可指定其他文件，不自动读取目标仓库的配置。

```sh
# 单次任务；任务文本需要引号
uv run omniassistant --workspace /path/to/repository "定位并修复失败测试，然后运行相关测试"

# 内存会话；/new 清空会话，/exit 退出
uv run omniassistant --workspace /path/to/repository

# 限制执行预算，并将 RunResult 以 JSON 写到 stdout
uv run omniassistant --workspace /path/to/repository --max-steps 10 --tool-timeout 30 \
  --max-output-tokens 8192 --json "阅读 README，说明项目的入口"
```

写文件和执行命令前，终端会显示 diff 或完整 argv 与 cwd。输入 `y` / `yes` 只批准本次调用，其他回答拒绝。非交互 stdin 自动拒绝这些操作。Ctrl+C 取消任务并清理当前命令的进程组，不会回滚已经发生的修改。使用可信的本地仓库；命令在宿主机运行，尚无 Sandbox。

进度、工具结果摘要与日志位置写到 stderr，最终文本或 `--json` 结果写到 stdout。退出码：完成 `0`，失败 `1`，达到预算 `2`，取消 `130`。完成只代表模型正常结束，应同时检查测试证据和代码差异。

## 配置

| 环境变量 | 默认值与含义 |
|---|---|
| `OMNIASSISTANT_API_KEY` | 必填；为空时使用 `DEEPSEEK_API_KEY` |
| `OMNIASSISTANT_BASE_URL` | `https://api.deepseek.com`；可包含 `/v1`，不追加第二个 `/v1` |
| `OMNIASSISTANT_MODEL` | `deepseek-flash`；可由 `--model` 覆盖 |
| `OMNIASSISTANT_CONTEXT_WINDOW` | `1000000`；输入加输出预留的窗口大小 |
| `OMNIASSISTANT_THINKING` | `false`；设为 `true` 开启思考模式 |

首个适配器使用 HTTPX 直接调用 Chat Completions，不使用 SDK 的隐式重试。当前显式支持 `deepseek-flash`、`deepseek-v4-pro` 和 `deepseek-v4-flash` 别名；后续模型需核对能力后补入适配器声明。默认模型与能力依据 [DeepSeek 官方接入文档](https://api-docs.deepseek.com/)和[模型说明](https://api-docs.deepseek.com/quick_start/pricing/)，后续以服务端变化为准。

思考模式下，适配器保留并回传 `reasoning_content`，包括同一会话先前轮次的内容，遵循 [DeepSeek Tool Calling 与思考模式约定](https://api-docs.deepseek.com/guides/thinking_mode/)。Runtime 只保存适配器状态，不解释其内容。

模型超时默认每次请求 60 秒，临时错误最多额外重试 2 次。重试使用同一步的请求快照，不重新执行工具。`--model-timeout` 可调整单次请求超时。

上下文估算按规范化请求的 UTF-8 字节数计入输入预算，再加输出预留及 1024 安全余量；这是保守估算，可能先于模型真实窗口触发限制。首版不压缩或自动丢弃历史，达到限制后使用 `/new`。

## 代码结构

```text
src/omniassistant/
├── cli.py                  # 参数、终端审批、进度展示及依赖组装
├── config.py               # 显式 dotenv 与环境变量配置
├── models.py               # 消息、调用、结果、会话与模型接口
├── errors.py               # 跨模块错误分类
├── runtime.py              # Agent Loop、重试、状态与历史提交
├── context.py              # 系统提示、请求快照与上下文预算
├── events.py               # JSONL 存储与进度观察回调
├── providers/
│   └── deepseek.py          # HTTP 协议、reasoning 回传及响应映射
└── tools/
    ├── base.py             # 工具契约、预检与注册表
    ├── executor.py         # 串行执行、审批、超时及结果限长
    ├── workspace.py        # 路径限制、常规文件读取、SHA-256
    ├── files.py            # read_file / write_file / search_code
    └── command.py          # execute_command、输出排空与进程组清理
```

扩展工具时实现 `Tool` 的 schema 和 `execute`，需要审批的工具设置 `requires_approval` 并实现 `prepare`。预检返回操作预览和可比较的前置状态，审批后复检，状态变化则拒绝本次操作。工具在 `coding_tools()` 中显式注册；Runtime 创建后冻结注册表。

Runtime 接口使用 `run(session, task, config)`，由 Session 持有工作目录与历史，对应设计草图中的 RunInput。`RunConfig` 还可配置 `max_retries`、`max_file_bytes`、`max_result_bytes`。文件操作采用有界同步 I/O，避免在原子文件提交中途取消；搜索在文件之间检查取消，子进程采用异步 I/O。

## 日志与故障定位

每个任务记录到目标仓库的 `.omniassistant/runs/<run_id>/events.jsonl`，逐行 flush，文件权限为 `0600`。事件带顺序号、UTC 时间和 Run / Step ID。`tool.called` 表示收到调用，`tool.started` 表示通过审批且即将执行，`tool.finished` 才是已记录的结果。

日志记录模型历史、工具参数和结果，用量缺失保留为 `null`。程序不会主动将认证 Header、配置中的 API Key 或完整环境变量写入日志；任务和工具输出本身可能含敏感内容，应按本地代码资料保管。日志已被 Git 忽略，不保证断电持久、事务或自动恢复。

工具有副作用但结果写入失败时，Run 失败，Session 不可继续；使用 `/new` 前先检查实际文件或进程状态。工具失败、拒绝或超时通常作为结果交给模型继续，达到步数上限则不增加额外总结请求。

## 开发验证

```sh
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv build
```

默认测试完全离线，覆盖模拟 HTTP 协议、完整编码流程、权限与冲突、日志失败、超时和取消。真实 API 测试默认跳过；配置凭据后可以主动运行（会产生模型费用）：

```sh
OMNIASSISTANT_LIVE_TEST=1 uv run pytest -m live -q
```

真实 API 测试分别验证普通与思考模式的 `read_file` 往返；真实 CLI 用例在临时 Git 仓库中通过 PTY 驱动交互，只逐次批准指定函数修改与固定 unittest 命令，验证失败测试被修复。测试不会修改项目源码。当前实现未包含持久会话、流式文本、后台任务和 Windows 本机命令执行。
