# Hooks 使用与验证

Hooks 由 Runtime 在固定节点调用。首版支持可信宿主注册的异步回调，内置路径检查和执行记录两个处理器；不加载项目脚本，不执行额外命令。

## 1. 配置内置处理器

CLI 从指定的 .env 或进程环境读取 OMNIASSISTANT_HOOKS，环境变量优先。Web 在 Worker 环境中配置，修改后重建 Worker。没有配置时集合为空，保持原有行为。

```sh
export OMNIASSISTANT_HOOKS='[
  {"name":"protect-notes","event":"before_tool","handler":"protect_paths","tools":["write_file"],"options":{"paths":["notes"]}},
  {"name":"record-tools","event":"after_tool","handler":"observe"},
  {"name":"record-finish","event":"after_run","handler":"observe"}
]'
uv run omniassistant --execution local --workspace ./ '使用 write_file 创建 notes/result.txt，内容为 verified。若被阻止，说明原因。'
```

实际任务仍需模型凭据。预期看到 `[hook] protect-notes blocked (hook_blocked)`，工具返回 denied，文件不创建，也不请求这次写入的审批。最终 Run 可以正常结束：工具被拒绝与任务执行失败是两种结果。

| 处理器 | 支持的节点 | 参数及作用 |
| --- | --- | --- |
| protect_paths | before_tool | options.paths 为非空相对路径列表；检查 write_file 的目标及其子路径，阻止命中项和含上级目录的路径 |
| observe | 全部节点 | options 为空；通过 HookRunner 记录节点、耗时与完成状态，不执行外部操作 |

protect_paths 按请求中的路径检查，不解析符号链接别名，也不拦截 execute_command 或 MCP 服务内部的文件访问。它是补充检查，不是完整的文件 ACL。若需禁止所有修改，继续使用 Plan 或工具权限；不能仅配置此处理器后就放开任意命令。

## 2. 节点与限制

配置中的事件名为 before_run、before_tool、after_tool、before_compact、after_compact、after_run。前两项可阻止操作，其余只接收通知。手动压缩与自动摘要共用压缩节点；只清理旧工具输出、无需摘要时不触发。CLI 查询命令不创建 Run，不触发 Hooks。

tools 可省略，表示匹配该节点的全部普通工具；填写时使用完整工具名，例如 mcp__weather__get_current_weather，不支持通配符。工具筛选只用于 before_tool 和 after_tool。EnterPlanMode、ExitPlanMode 及批次中未调度的后续调用不触发工具 Hooks。

默认单项超时 1 秒、单次触发总预算 5 秒，按注册顺序执行。单项可通过 timeout_s 调整，最大 30 秒；共享 Runtime 的注册接口可调整总预算，最大 30 秒。最多注册 32 项，单项 options 的 JSON 最多 8 KiB，宿主配置最多 64 KiB。

权限拒绝和 Plan 限制先于前置 Hook；Hook 检查通过后仍要走预检、审批和执行前复核。自动审批不能放行被 Hook 阻止的工具。回调错误不公开原始异常；不自动重试回调或已执行的工具。

## 3. 注册自定义回调

自定义处理器通过可信 Python 装配代码注册，不通过环境变量导入模块。

```python
from omniassistant.contracts.hooks import HookHandlerSpec, HookResult, HookSpec
from omniassistant.hooks import HookRegistry


async def require_task_description(context, options):
    if len(context.data["task"].strip()) < options["min_chars"]:
        return HookResult("block", "task_too_short")
    return HookResult()


hooks = HookRegistry(
    specs=(
        HookSpec(
            name="check-task",
            event="before_run",
            handler="require_description",
            options_json='{"min_chars": 8}',
        ),
    ),
    handlers=(HookHandlerSpec("require_description", "v1", require_task_description),),
)
# 在现有 build_engine(...) 装配调用中增加 hooks=hooks。
```

回调接收独立输入副本和配置字典，返回 HookResult。action 为 continue 或 block，reason 为最多 64 字节的小写字母、数字、下划线或连字符组成的原因码，必须以字母开头。通知型返回 block 属于非法结果，只记录失败。

处理器在 Runtime 进程内运行，必须配合异步取消，不得阻塞事件循环、直接写文件或绕过工具链路。这个接口不隔离不可信代码。修改实现时须更新处理器版本；版本、顺序、参数、工具匹配和超时共同生成配置指纹。活动 Run 禁止替换注册表。

## 4. 记录与验收

CLI 展示 hook.finished；Web 的执行记录展示开始和完成事件。私有 run.started 保存 Hook 清单及指纹，hook.started／hook.finished 记录关联调用、状态和耗时，不重复保存输入。原始参数及异常不进入公开 Hook 事件。

恢复会话只重放已提交事实，不补做回调。计划保存 Hook 指纹；确认时发现配置变化，返回 plan_stale，原因是 hooks_changed，需重新规划。没有配置 Hooks 时，旧计划和旧会话保持兼容。

离线测试无需模型 Key、Agent-env 或天气网络：

```sh
uv run pytest -q tests/test_hooks.py
```

Web 验证可使用第 1 节配置，更新 Worker 后新建对话提交同一任务，检查 Hook 事件、拒绝原因及无产物写入。整套 Web 服务与真实模型的联调需在对应部署环境完成。
