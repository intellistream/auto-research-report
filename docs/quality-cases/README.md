# 离线回归材料

当前源码树只保留回归测试、维护脚本所需的冻结材料和小型技术总结。未被使用的历史原始追踪、压缩归档和实现快照已移除；历史实验结论不因此升级为通过。

以下文件由测试或维护脚本直接读取。三个压缩夹具移除了含本机路径的无用字节码缓存，并清理了清单中的对应记录及本地限速器位置；其余内嵌输入、源码、模型回复和运行记录均保持原字节。相应 `sha256.json`、标签来源摘要及测试夹具哈希已同步更新。标签中的历史文档位置使用相对标识，文档内容哈希和裁定内容保留。

| 保留文件 | 使用方 |
| --- | --- |
| [a7-auto-20370/records/bounded-entry-assisted.json](a7-auto-20370/records/bounded-entry-assisted.json) | `tests/test_editorial_contracts.py` |
| [editorial-contracts-20261102/a7-final/result.json](editorial-contracts-20261102/a7-final/result.json) | `tests/test_editorial_facts.py` |
| [editorial-contracts-20261102/a7-input.json](editorial-contracts-20261102/a7-input.json) | `tests/test_editorial_facts.py; tests/test_editorial_assembly.py` |
| [editorial-contracts-20261102/transfer-input.json](editorial-contracts-20261102/transfer-input.json) | `tests/test_editorial_facts.py; tests/test_editorial_assembly.py; tests/test_editorial_tables.py; tests/test_editorial_compiled_path.py` |
| [editorial-facts-tables-20261102/a7-input.json](editorial-facts-tables-20261102/a7-input.json) | `tests/test_editorial_test_path_coverage.py` |
| [editorial-facts-tables-20261102/a7-run3/input.json](editorial-facts-tables-20261102/a7-run3/input.json) | `tests/test_editorial_claims.py` |
| [editorial-facts-tables-20261102/transfer-run3/input.json](editorial-facts-tables-20261102/transfer-run3/input.json) | `tests/test_editorial_claims.py` |
| [section-feedback-20261124/historical-labels.json](section-feedback-20261124/historical-labels.json) | `scripts/evaluate_section_feedback.py` |
| [section-feedback-20261124/prose-artifacts.json.gz](section-feedback-20261124/prose-artifacts.json.gz) | `tests/test_section_failure_checkpoint.py` |
| [section-primary-role-20261104/adjudications.json](section-primary-role-20261104/adjudications.json) | `scripts/evaluate_section_feedback.py` |
| [section-primary-role-20261104/approval-artifacts.json.gz](section-primary-role-20261104/approval-artifacts.json.gz) | `scripts/evaluate_section_feedback.py` |
| [section-primary-role-20261104/evaluator-labels.json](section-primary-role-20261104/evaluator-labels.json) | `scripts/evaluate_section_feedback.py` |
| [section-primary-role-20261104/preservation-artifacts.json.gz](section-primary-role-20261104/preservation-artifacts.json.gz) | `tests/test_section_classifier.py` |
