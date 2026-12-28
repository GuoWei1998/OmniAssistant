# MCP 天气服务使用与验证

MCP Client 在 OmniAssistant 内运行，天气 Server 在相邻的 omni-mcp-services 仓库独立部署。需要两个仓库均执行 uv sync。Agent-env 保留原部署；查询天气本身不创建沙箱，只有任务调用文件或命令工具时才使用 Workspace。

## 1. 本机或 SSH 登录服务器后测试

在两个终端中设置同一份随机服务凭据，不要提交到 Git。可用 `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` 生成，分别保存到两个进程的环境。

服务端，在 omni-mcp-services 目录执行：

```sh
export OMNI_MCP_WEATHER_TOKEN='替换为你的随机凭据'
export MCP_HOST=127.0.0.1
export MCP_PORT=18090
uv sync
uv run omni-mcp-weather
```

客户端，在 OmniAssistant 目录执行：

```sh
export OMNI_MCP_WEATHER_TOKEN='替换为同一份凭据'
export OMNIASSISTANT_MCP_SERVERS='[{"name":"weather","url":"http://127.0.0.1:18090/mcp","tools":["get_current_weather"],"read_only":["get_current_weather"],"token_env":"OMNI_MCP_WEATHER_TOKEN","timeout_s":15}]'
uv sync
uv run omniassistant --execution local /mcp
uv run omniassistant --execution local '通过天气工具查询成都当前天气，使用纬度30.57、经度104.07和Asia/Shanghai时区，说明观测时间和数据来源。'
```

/mcp 不需要模型 API Key，结果应包含 mcp__weather__get_current_weather。提交天气任务仍需配置模型凭据。read_only 是宿主对自有工具的声明；移除该列表后，调用需要审批。

## 2. 同机 Docker 与 Web

Server 独立构建镜像，Worker 通过容器服务名访问。OmniAssistant 的 deploy/docker-compose.mcp.yml 提供相邻仓库构建示例。执行前，在部署环境文件中加入以下配置及现有 Web 必填变量：

```dotenv
OMNI_MCP_WEATHER_TOKEN=替换为随机凭据
OMNIASSISTANT_MCP_SERVERS=[{"name":"weather","url":"http://mcp-weather:8000/mcp","tools":["get_current_weather"],"read_only":["get_current_weather"],"token_env":"OMNI_MCP_WEATHER_TOKEN","timeout_s":15}]
```

```sh
docker compose --env-file .env -f deploy/docker-compose.yml -f deploy/docker-compose.mcp.yml up -d --build
```

.env 的路径相对于执行目录；使用已有部署环境文件时替换为对应路径。构建目录要求两个仓库同级，可按实际位置调整 override 中的 context。Server 端口只映射到服务器回环地址；Worker 使用内部服务名，不使用容器内的 127.0.0.1。

在 Web 新建对话，提交与 CLI 相同的天气问题。应看到 mcp__weather__get_current_weather 的调用事件及结果。Web 不解析 /mcp，也不提供用户自填 MCP URL 或密钥的界面；服务配置由 Worker 环境管理，修改后重建 Worker。

## 3. 验收与故障定位

- 发现：/mcp 展示工具及定义指纹，不包含令牌。
- 调用：私有 events.jsonl 中出现同名 tool.called／tool.finished；最终回答含天气 API 的观测时间与来源。
- 权限：设置 OMNIASSISTANT_PERMISSION_RULES 为 `[{"tool":"mcp__weather__get_current_weather","decision":"deny"}]`，重启后调用被拒绝，不请求天气 API。
- 审批：从 MCP 配置移除 read_only，重新启动；调用须先批准。
- 认证：配置错误的服务凭据时发现失败，不交给模型猜测天气。
- 断连：停止 Server 后工具调用明确失败，不自动重发；Server 恢复后下一次显式调用可重新连接。
- 定义变化：修改工具定义并重启 Server，旧 Runtime 拒绝调用；重启 CLI 或让 Web 创建新的 Runtime 后重新发现。

MCP 调用超时由 timeout_s 和 Run 的工具超时共同约束，先到者生效。天气 Server 的上游请求超时为 8 秒；服务可连通不代表它能访问 Open-Meteo。工具结果为 mcp_tool_error 时，可检查 Server 日志中的 weather_upstream 原因，在 Server 所在网络排查。

本轮使用 SDK 1.x 的 Streamable HTTP。服务凭据仅用于受控内网或自有客户端；没有实现面向第三方客户端的 OAuth 授权流程。不要把此内部鉴权方式当作多用户业务授权。
