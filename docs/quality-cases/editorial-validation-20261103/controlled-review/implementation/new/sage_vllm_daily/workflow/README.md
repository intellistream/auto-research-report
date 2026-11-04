# 旧导入兼容入口

本目录没有工作流实现，不在这里增加算子、数据模型或执行逻辑。它只导出以下规范模块中的同一对象：

| 旧模块 | 当前实现 |
| --- | --- |
| contracts | contracts/research.py |
| improvement | contracts/improvement.py |
| tasks | retrieval/tasks.py |
| routing | review/decision.py |
| export | devtools/export_contracts.py |

实际日报构图在 `orchestration/`，算子在 `operators/`。完整说明和移除兼容入口的要求见[项目结构](../../../docs/contributing/project-layout.md)。
