# A7 写作开发样本

用途与结论见[实验报告](../../editorial-pilot-a7-20261102.md)。这是一个开发样本，数据结构是实验协议，尚非生产公共契约。

| 文件 | 用途 |
| --- | --- |
| `evidence-packet.json` | 12 个版本化来源片段，含作者报告、评审意见、局部代码与截止边界 |
| `source-manifest.json` | 历史归档与补充读取的来源记录和哈希 |
| `fact-provenance.json` | 首版事实与来源映射、独立实验、未知项 |
| `writing-facts.json` | 最新给模型的事实视图与必须保留的部分；F02 的定位在迭代中变得明确 |
| `prompt.md`、`schema.json` | 最新写作实验的指令与结构，同一调用输出完整条目 |
| `reference.md` | Codex 编辑参照；未提供给模型 |
| `qwen-candidate.md` | 模型候选原文，未人工改写 |
| `acceptance.md` | 九项事实要求与表达要求，含评估边界 |
| `review-summary.json` | 全部 14 次尝试的输出、逐句评阅及判定 |
| `run-records.json` | 原始响应、调用设置、schema、哈希、usage、局部修订保持性；不含服务地址和密钥 |
| `experiment-inputs.json` | 按原相对路径保存各次输入与 Prompt 的完整文本；与 run-records 的 SHA256 对应 |

每次只有一通模型调用，没有自动 JSON 重试。复现时依据 run-records 选择对应输入、Prompt 和 schema，不能用最新版去验证旧输出再改写历史判定。模型具体运行环境/服务端版本未固定，重新调用不保证逐字一致。

候选条目仍需编辑评阅；事实包是 Codex 核对后的输入，不是 SearchEvents/AnalyzeEvents 自动生成结果。不得把这里的 2/3 当作生产通过率。数字、源码和评审的支持链见 evidence-packet 与 fact-provenance；原始报告仅用于写作参考。
