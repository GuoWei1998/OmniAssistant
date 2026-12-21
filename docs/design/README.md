# 设计文档导航

本目录按系统总览和模块组织设计文档。各文档在内部解释相关术语。

## 阅读顺序

| 顺序 | 文档 | 读完应能回答 |
| --- | --- | --- |
| 1 | [系统总览](overview.md) | 一条问题经过哪些进程，谁负责模型、工具和任务结算？ |
| 2 | [数据模型](data-model.md) | 用户、项目、会话和 Run 如何关联，数据存在哪里？ |
| 3 | [接口契约](contracts.md) | HTTP、MQ、事件及 Python 调用如何交接？ |
| 4 | [Agent Runtime](agent-runtime.md) | 一个 Run 怎样循环、审批、压缩和恢复？ |
| 5 | [后端](backend.md) | 谁授权、排队、续租、记审批和推进文件版本？ |
| 6 | [前端](frontend.md) | 页面如何提交、恢复、显示状态和下载文件？ |

## 相关文档

- [架构决策](decisions/0001-runtime-and-service-boundaries.md)：模块边界及设计取舍。
- [使用指南](../usage.md)：部署与使用步骤。
- [开发规范](../ai-development-workflow.md)：设计、开发与评审流程。
- [arc42 中文模板](../arc42-template/ZH/arc42-template.adoc)：设计文档的结构参考。
