# A7 自动来源实验材料

**状态：未通过日报验收，不可发布。** 这是一个已被开发者反复查看的样本；不是盲评、生产放行或独立测试集。

- [实验说明及下一步契约](../../agent-loop-auto-research-20261102.md)
- [逐项评阅](review.md)、[总用量与运行清单](summary.json)
- [整条写作失败稿](selected-candidate.md)、[分段首稿](bounded-candidate.md)、[经 Codex 评阅后的修订稿，仍失败](assisted-candidate.md)
- [自动来源包](records/improved-source.json)、[最终写作输入及原文引用](records/selected-writing-input.json)
- [REST 采集包](capture/collection.json)、[GraphQL 正文版本观测](capture/body-history.json)
- [所有文件校验和](manifest.json)

`records/` 保留 17 个计费阶段记录及其他中间状态，共 26 次模型调用。既有提示词的每次实际内容、schema、模型响应保存在相应记录中；早期代码被修改后，不用当前脚本倒推过去的 Prompt。模型服务地址与密钥字段不进入共享包。原始 GitHub 响应是公开来源，按采集包摘要核对。

`experiment-code/` 是本地诊断脚本快照，不是稳定 CLI，不受生产 API 兼容承诺保护。它们依赖仓库安装及环境模型配置；原始布局为工作区下并列的 `auto-research-report/` 和 `research/2026-11-02-a7-auto-research/`，脚本从此相对定位仓库。重跑时使用新的实验目录，保留已有试验，不能覆盖后只计算最好一次。

主要顺序：`run_baseline.py` → `run_improved.py prepare` → 自动底稿原型 → `select_and_write.py prepare/write` → `write_bounded.py` → `repair_bounded.py`。基线依赖保存在 `records/prepared-baseline.json` 的冻结输入；重跑最新代码不等同于历史基线。`auto_brief_v2.py` 是函数库，两个实际调用的输入/Prompt/schema 已保存在 `records/brief-v2-*.json`。GraphQL 响应通过 GitHub CLI 独立获取后归档，生产 SearchAgent 不会自行获取。

辅助修订反馈由 Codex 给出，不能算作 Qwen ReviewAgent 自动发现的问题。修订稿为模型原样输出后按字段拼接，没有人工润色；仍未解决的缺陷见评阅页。`manifest.json` 校验共享副本字节，不用其摘要替代采集包对原 HTTP 响应的摘要。

本目录保留原始 CRLF/LF 字节，局部 `.gitattributes` 禁止 Git 自动改行尾并识别 CR 行尾；其余代码仍按仓库格式检查。这样来源与脚本快照不会因跨平台检出而悄悄改变摘要。
