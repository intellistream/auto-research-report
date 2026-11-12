# 协作规则

1. 使用独立 feature 分支，经 PR 合入 main。提交说明描述行为和验证证据。
2. 按[四段职责与负责人表](docs/contributing/ownership.md)认领代码和文档；公共阶段契约以 `contracts/` 为入口，既有领域模型保持兼容。接口变更由提供方与接收方共同评审，同步示例、调用方和文档。
3. 新增数据源必须说明采集范围、时间语义、分页/缺失检测及授权来源。
4. 个人 API key 只放环境变量。不要上传 `.env`、密钥表、群聊、真实用户请求或运行日志。共享 CI 不使用个人推理密钥。
5. 单元测试和默认演示必须离线；真实 API 验证手动运行，记录时间与样本范围，不用短请求宣称性能排名。
6. PR 前运行 `python -m pytest`、`ruff check .`、`ruff format --check .`。
7. 报告默认 needs_review；引用存在并不代表结论正确。未经负责人确认，不增加自动发布行为。
8. README 的生产日报图和兼容快照算子图随各自流水线变更维护：新增、删除或重命名算子，调整连接、输入输出、并行度或产物时，在同一个 PR 中同步修改 Mermaid 图、对应说明与核对日期；同时检查 `docs/architecture.md` 是否需要更新。图只表示已实现并接入的执行链，待开发节点通过 issue 跟踪。修改后须在 Markdown 预览中检查完整图，确认节点、文字及连线无重叠、裁切或错位；Mermaid 样式类使用 `arr` 前缀，避免与宿主页面通用样式冲突。无关变更不需要改图或刷新日期。
9. 每次修改必须按README的[强制同步要求](README.md#接口文档与示例同步强制)完整核对接口文档和示例；具体必改文件与核对清单见[维护规范](docs/operators/maintenance.md)。

生产日报图的 Mermaid 源码在 README 与 `docs/architecture.md` 同步维护。兼容快照链的横向 SVG 从 README“当前算子图”一节生成；变更该节的 Mermaid 后，运行 `python scripts/render_operator_graph.py` 更新 `docs/images/current-operator-graph.svg`。修改节点或连接时，兼容图渲染脚本会检查布局，预览对应图确认文字和连线清晰。

## 子流程开发

新增代码按[项目目录与依赖边界](docs/contributing/project-layout.md)放置。`workflow/`、`pipeline.py`、`review/graph.py` 只作旧导入兼容，不在其中新增业务实现；仓库内部调用使用规范路径。

顶层 `orchestration/daily.py` 负责构图和环境生命周期，子图只接流并返回流，实际节点在 `operators/`。CLI 负责参数、调用与退出码，业务契约不导入 SAGE 节点或 CLI。旧 `pipeline.py`、`review/graph.py` 为兼容导出入口，新增实现写到对应职责模块。

每个子流程必须可用标准输入独立离线验收，并由全链测试验证连接。离线替身只替换外部模型和网络，不跳过守卫、完整性检查、反馈边与保存逻辑。单节点示例用来解释接口，不能替代整图验证。完整交接步骤见[协作开发指南](docs/contributing/workflows.md)。
