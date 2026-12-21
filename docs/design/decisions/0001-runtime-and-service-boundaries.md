# 0001 执行主干与 Web 结算边界

状态为当前实现整理，依据代码基线 aaa9c2c。整理日期为 2026-12-21。本文记录已落地结构，历史上未形成逐条评审记录的动机需由负责人复核。

## 背景

CLI、Web 和 SWE-bench 都需要模型与工具循环。Web 还需要用户授权、跨进程投递、审批、文件交付和进程失联恢复。

## 已采用的结构

三类入口使用 QueryEngine/QueryLoop。装配根提供具体日志和会话仓库，工具和模型各自实现协议。Backend 保存全局 Run、审批和文件版本，Worker 持有 attempt 和本地 Receipt。

Session Journal、私有 Trace、公开 run_events 和 Receipt 分别承担会话恢复、调试、页面重放和执行去重。StateStore 只投影当前进度。文件用不可变快照衔接多轮输入，产物按 Run 保留。

## 取舍和后果

共享主干可复用响应校验、模型重试和工具结算测试。额外的宿主边界需要同时检查本地执行结果和后端最终状态。

数据库和工具副作用跨进程发生，日志写入也无法与任意外部操作构成单一事务。恢复时必须保留执行证据，对不确定任务停止自动重放。

当前本地工具仍有执行环境分支，命令系统以 CLI 为主。未来如果要扩展统一工作区、能力快照或多 Agent，应单独说明如何改变这些边界并补测试。

## 代码依据

[bootstrap.py](../../../src/omniassistant/bootstrap.py)、[query_engine.py](../../../src/omniassistant/runtime/query_engine.py)、[Runs.java](../../../backend/src/main/java/com/omniassistant/Runs.java)、[FileVersions.java](../../../backend/src/main/java/com/omniassistant/FileVersions.java)。
