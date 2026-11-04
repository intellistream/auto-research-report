# 材料盘点与表格编译：全部实际运行

本目录保留本轮全部 **6 次运行、18 次真实 Qwen/Qwen3.5-35B-A3B 调用、64,855 token**，包括失败与语义退步。输入复用上一轮原始附件，没有将手工事实包或参考改稿交给模型，也没有重新采集。A7 仍是已存档的历史 Search 附件；transfer 是上一轮取到的 vLLM #65030 正文，不是新独立保留集。

| 目录 | 调用数 | 服务报告 token | 结构结果 |
| --- | ---: | ---: | --- |
| a7-run1 | 4 | 12,325 | 不通过：协议标签误识别、跨行覆盖，以及非作者表诊断误阻断 |
| transfer-run1 | 2 | 9,086 | 通过；仅指结构 |
| a7-run2 | 4 | 12,437 | 通过；仍需语义与编辑评阅 |
| transfer-run2 | 2 | 9,262 | 通过，但生成解释出现语义退步 |
| a7-run3 | 4 | 12,477 | 通过，归档可完整加载；文案仍漏一项触发条件 |
| transfer-run3 | 2 | 9,268 | 通过，归档可完整加载；措辞与编辑质量仍需改进 |

每次保存 input、result、run（参数与源码 SHA-256）、draft、raw-responses、trace、usage。`implementation-run1/2/3` 是三轮逐字源码快照；同轮两例源码一致。`manifest.json` 对除自身外所有文件计算 SHA-256；目录的 `.gitattributes` 防止归档字节被换行转换。源码快照按精确路径排除 lint，生产代码、测试和重放脚本仍检查。

第1/2轮保存存在已发现的缺陷：表格字段 `headers` 被通用脱敏器误替换成 `[redacted]`，运行时列头与单元格仍在，但这些 result 不能直接完整反序列化。保留旧文件和输入，不伪造历史记录。第3轮改为 `column_paths`，保持原 HTTP 脱敏规则，新增真实保存往返测试并重新跑两例。第3轮之后另修正“性能 prompts 被要求写入正确性”和默认配置角色对齐；这不改变本目录两例输入与输出，已通过下述完整离线重放验证，没有为无关修复重复付费调用模型。

在仓库根目录执行 `python docs/quality-cases/editorial-facts-tables-20261102/replay.py`，用第三轮已保存提议重放当前完整结构结果（包括 Prompt、输入、schema、输出逐项一致）。不会调用模型，不证明检索或语义质量。较早快照对应修复前实现，不能拿其提议与后续 Prompt 混跑。

运行命令为 `sage-daily write-entry --input <a7-input.json 或 transfer-input.json> --output <新的目录> --backend a100`。参数：temperature 0.1、top_p 0.8、响应上限 3,200 token、总预算 36,000 token / 150 秒、JSON 重试 0。原输入文件 SHA-256 写在 run.json，标准化 input.json 的字节不同但对象一致。

语义评阅见 [review.md](review.md)，[实施报告](../../agent-loop-facts-tables-20261102.md)。评阅者为参与开发的 Codex及独立代码审查代理，是模型辅助评阅，不是独立人工盲评；人工编辑时间未测量。程序通过仍保持 `needs_semantic_review`，没有自动发布。
