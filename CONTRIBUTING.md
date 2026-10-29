# 协作规则

1. 使用独立 feature 分支，经 PR 合入 main。提交说明描述行为和验证证据。
2. 三人共用 `schemas.py`；接口变更先更新示例、调用方和文档。
3. 新增数据源必须说明采集范围、时间语义、分页/缺失检测及授权来源。
4. 个人 API key 只放环境变量。不要上传 `.env`、密钥表、群聊、真实用户请求或运行日志。共享 CI 不使用个人推理密钥。
5. 单元测试和默认演示必须离线；真实 API 验证手动运行，记录时间与样本范围，不用短请求宣称性能排名。
6. PR 前运行 `python -m pytest`、`ruff check .`、`ruff format --check .`。
7. 报告默认 needs_review；引用存在并不代表结论正确。未经负责人确认，不增加自动发布行为。
8. README 的“当前算子图”随流水线变更维护：新增、删除或重命名算子，调整连接、输入输出、并行度或产物时，在同一个 PR 中同步修改 Mermaid 图、对应说明与核对日期；同时检查 `docs/architecture.md` 是否需要更新。图只表示已实现并接入的执行链，待开发节点通过 issue 跟踪。修改后须在 Markdown 预览中检查完整图，确认节点、文字及连线无重叠、裁切或错位；Mermaid 样式类使用 `arr` 前缀，避免与宿主页面通用样式冲突。无关变更不需要改图或刷新日期。
9. 算子文档按[统一模板](docs/templates/operator.md)维护；接口、默认值、失败语义或连接变化时，同PR同步[算子手册](docs/operators/README.md)、[公共结构](docs/contracts/README.md)、示例和调用方。每页主责与接收评审方登记[负责人表](docs/contributing/ownership.md)，具体要求见[维护规范](docs/contributing/operator-docs.md)。

横向算子图的标签和连线以 README 第一个 Mermaid 块为准。修改后运行 `python scripts/render_operator_graph.py` 更新 `docs/images/current-operator-graph.svg`，并同步 `docs/architecture.md` 中的 Mermaid 源码。新增或删除节点、调整连接时，渲染脚本会要求同步布局；预览 SVG 和 Mermaid，确认横向主线、旁路及反馈线没有遮挡节点或文字。
