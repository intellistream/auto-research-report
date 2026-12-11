# arXiv 真实检索验收

> 归档分发边界：本页记录历史实验；未被测试或维护脚本使用的原始追踪与实现快照已从当前源码树移除。[当前保留材料](quality-cases/README.md)。

先固定北京时间首次投稿窗口与类别，仅统计 `cs.DC`、`cs.LG`、`cs.PF`，含交叉分类。参考清单独立通过类别查询取得，按题名、摘要和有争议论文的原文作开发标注。固定版本表示 arXiv 查询实际取到的版本。所有结果按该窗口和主题评估。

`--arxiv-inference` 保留原有五组查询，增加两组，分别覆盖少步采样和端侧部署，以及低精度、压缩和动态模型计算。首次分析与独立卡片审查采用同一条论文相关性规则。模型需要指出原文直接改动的推理步骤或资源。只加快训练、通用网页缓存和视觉分类等在本主题下排除。排除卡只保留可审查的理由和来源。

## 预先指定的对照

这三篇在运行新查询之前已指定。前三列对应已有[固定的历史对照](pr68-followup-20261124.md)，实际模型为 OpenCode Go `deepseek-v4.1-flash`，本表属于摘要筛选。

| 日期 | 固定论文 | 预判 | 实际查询与筛选 |
| --- | --- | --- | --- |
| 2024-06-24 | [Mooncake v5](https://arxiv.org/abs/2407.00079v5) | 收录 | 主题查询找回，模型判相关。论文以 KV 缓存为中心调度预填充与解码 |
| 2024-05-26 | [CacheBlend v3](https://arxiv.org/abs/2405.16444v3) | 收录 | 主题查询找回，模型判相关。论文处理预填充时如何复用非前缀 KV 缓存 |
| 2026-10-15 | [Caching Policies based on Object Sizes v1](https://arxiv.org/abs/2610.21035v1) | 排除 | 专门用宽范围 `all:"cache"` 送入同一个模型，判不相关。论文研究通用对象淘汰策略 |

## 查全与成本

| 北京时间 | 类别清单 | 应收 | 旧查询找回／候选 | 新查询找回／候选 |
| --- | ---: | ---: | ---: | ---: |
| 2024-05-14（开发回归） | 119 | 2 | 2／16 | 2／17 |
| 2024-08-13（开发回归） | 93 | 1 | 1／9 | 1／10 |
| 2025-02-11（开发回归） | 244 | 21 | 12／47 | 21／58 |
| 2024-03-12（第二组开发对照） | 169 | 8 | 3／21 | 7／28 |
| 2024-04-16（冻结查询后的新日期） | 131 | 6 | 4／20 | 4／22 |

两组查询在独立日期均找到相同的 4 篇相关论文，包括报告扩散推理实际 GPU 结果的 SparseDM。新查询额外带来两篇无关候选，都被模型排除。仍漏 [Long-form music generation with latent diffusion](https://arxiv.org/abs/2404.10301v2) 和 [Generating Counterfactual Trajectories with Latent Diffusion Models for Concept Discovery](https://arxiv.org/abs/2404.10356v2)。前者用低采样率 latent 支持较长音乐生成，后者正文直接比较生成步骤所需资源。两篇所用描述均未命中本次主题查询。

新预设的发现阶段安排七组查询，相同日期和类别复用有效原始响应。独立日期的五组旧查询是五页、五个实际 arXiv 请求。新查询复用了五页原响应，并增加两页、两个实际请求。查询之间重叠的论文按稳定 ID 合并，保留全部命中依据。耗时、候选数、页面数、缓存复用与各次 manifest 哈希见正式回执。

独立日期 22 篇候选全部筛选完成。进入候选的 4 篇应收论文都被保留，其余 18 篇均排除。共 22 次真实模型请求、55,369 个 token，模型请求合计约 91 秒。两篇检索遗漏未进入模型。数据来自[独立日期逐篇评分](quality-cases/arxiv-topic-acceptance/results.2024-04-16.json)。

原来三个日期合计 24 篇应收论文。新查询找回 24 篇，原查询找回 15 篇。新模型筛选最终留下 18 篇应收和 1 篇误收；原流程留下 10 篇应收和 1 篇误收，另有一次未判定。2025-02-11 的模型阶段实际保留 16／21，五篇筛选遗漏有逐篇理由。该日共 59 次模型请求、148,869 个 token，模型请求合计约 246 秒。[2025-02-11 逐篇评分](quality-cases/arxiv-topic-acceptance/results.2025-02-11.json)

开发回归仍可看到模型判断的变化。Music2Latent 的单步重建在新口径收录，同日光声反演被排除。组套索在旧流程的无关论文描述中触发过数字修补，新版在判不相关后只保留理由和来源，这次正确排除。DCFormer 和 BlobGEN 仍有一漏一误，两篇都涉及改变注意力。此回归只给摘要。DCFormer 的推理实测在表 6，摘要筛选未看到；BlobGEN 的掩码目的是改善布局控制，模型仍把它当成推理执行改动。原文可用于人工复查这样的边界。[2024-08-13 逐篇评分](quality-cases/arxiv-topic-acceptance/results.2024-08-13.json) · [2024-05-14 逐篇评分](quality-cases/arxiv-topic-acceptance/results.2024-05-14.json) · [DCFormer 表 6](https://arxiv.org/html/2405.08553v2#S4.T6)

同日将采集预算限制到一次请求也做了实际运行。请求预算耗尽后保存失败归档和七组查询的状态，终端显示“请求失败，结果未确认”。保存的零条记录不计入召回或空日报。

## 重放

历史采集压缩包已从当前源码树移除。各目录当时的校验值及固定对照保留于[采集回执](quality-cases/arxiv-topic-acceptance/collection-receipts.json)，逐篇标签见[独立日期参考清单](quality-cases/arxiv-topic-acceptance/reference.2024-04-16.json)。可先重新采集，再将实际生成的采集目录传给回放和评估命令；在线采集和模型评估需要单独配置凭据。

```bash
sage-daily collect --date 2024-04-16 --arxiv-inference --output collections
sage-daily replay-collection --input collections/<collect-运行编号>
python scripts/evaluate_arxiv_topic.py \
  --reference docs/quality-cases/arxiv-topic-acceptance/reference.2024-04-16.json \
  --collection collections/<collect-运行编号> \
  --backend opencode-go --max-papers 30 --output outputs/arxiv-topic-2024-04-16
```

独立日期只验证本次窗口、类别和收录口径。参考标签还需同行复核。模型调用失败、完整空结果、限流、归档重放、候选去重、超出分析上限以及不完整采集均有离线覆盖。常规分析的上限由 `--max-events` 控制，超量名单可从 `search-candidates.json` 找回。
