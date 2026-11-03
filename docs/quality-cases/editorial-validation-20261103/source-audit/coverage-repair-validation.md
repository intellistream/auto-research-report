# 测试替代调用事实的覆盖修复

2026-11-03，基于只读源文审计实施。没有联网、模型调用、搜索、commit 或历史档案修改。

## 变更范围

- `contracts/editorial.py`：增加 `TestPathObligation`，`CoverageRequirement.test_path` 默认 `None`，旧数据仍可加载。义务带 source_id、实际测试动作原文、对象及原文/有限中文别名、未调用的函数。
- `editorial/requirements.py`：仅识别完整 `review_comment` 中肯定观察句 `The added/The/These/Unit tests reconstruct [object] independently rather than invoking `callable()`。函数与对象从原文获取，没有 ETP 或 init 函数名特判；未知对象保留原语言。建议、条件句、否定动作、不完整来源不生成此义务。
- `editorial/validation.py`：义务重新按证据句校验，拒绝伪造元数据。验收仅使用调用者传来的 accepted claims 中同字段、同来源、reviewer 角色的 `proposal.text`；完整匹配“测试独立/自行重建[对象]，未/没有[直接]调用[函数]”等有限句式。字段文本、自动复制前提及其它来源不能代替正文。
- `agents/editorial.py`：把最终已保留的 claims 传给 `validate_document`，不加模型调用。
- `agents/prompts/editorial_write.md`：告知 writer 这项新义务及源绑定，不允许拆 PR 建议或分支名替代测试步骤。
- `tests/test_editorial_test_path_coverage.py`：26 项定向测试，包括真实源 fixture、改名函数与对象、否定翻转、只提函数、错误来源、错误字段、前缀冒充、来源角色、建议/条件句、元数据篡改、完整 agent 接线。

其它协作者当时修改的 harness/cli/recording 文件不属于本次提交范围；本任务未编辑这些文件，也未改 claims/render 或默认日报链。

## 验证

- 先添加回归，在未实现元数据/校验前观察到 17 失败、4 通过；失败集中于缺少 test_path 及新验收接口。
- 后续统一使用专用解释器：`F:/博士工作/工作/vllm性能更新日报/research/2026-10-29-architecture-review/venv/Scripts/python.exe`，`PYTHONPATH=src`、`PYTHONIOENCODING=utf-8`。
- 全部 `test_editorial_*.py`：**327 passed in 1.18s**。
- 4 个生产 Python 文件及新测试文件：`ruff check` 通过，`ruff format --check` 通过。
- 无模型离线回放 `docs/quality-cases/editorial-claims-20261103/a7-run2/result.json`：8 条 accepted claims，新增 `missing_test_path_coverage`，requirement_id=`6872c784c93b91123f0f:L1:test-path:0`。
- 同样离线回放 `research/2026-11-03-claim-validation/a7-run1/result.json`：7 条 accepted claims，同一缺口被发现。两份档案均未修改。

## 明确限制

这是闭集覆盖检查，不能证明任意中文转述与原文等价。未列入的正确同义写法可能被保守判为覆盖缺口，需人工检查或明确扩展受测试的语法。完整匹配防止“并非未调用”、建议句或随后矛盾的调用语句通过子串验收。`semantic_status` 始终为 `needs_semantic_review`；覆盖通过不等于来源事实已核实，也不赋予发布资格。
