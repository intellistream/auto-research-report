# SearchEvents 日期范围与性能筛选

`run --collect` 的 GitHub 默认入口先调用 `SearchEvents.prepare_collection`，再补齐选中 PR 的详细材料，最后进入原有 SearchEvents 事件选择、AnalyzeEvents、Agent 环路、写作和报告组稿。不是先完整下载全部候选后才筛选。

1. 搜索两个仓库的 created、merged、closed、updated 候选。窗口为北京时间报告日；updated 扫描到固定发现截止点，用来找回当天活动候选，不直接证明当天发生了哪种事件。
2. 用 created/merged/closed/updated 的明确时间确认范围，报告结束时刻及之后新建的 PR 排除。仅有晚于窗口的 updated 时间时，补查轻量 timeline；提交作者时间不当作 PR 推送时间。仍不能确认的记录标为 uncertain，不伪装成确认或不存在。
3. 按标题、标签与有长度上限的 PR 描述做模型相关性判断，保留相关和不确定项，明确无关项不进入详细取材。判断不是最终性能收益结论，也不是最终日报准入。无固定前 24 条截断。
4. 详细取材只请求选中 PR 缺失的响应。已有响应核对 SHA-256 和长度，保留 captured_at，并新增 origin=cache、reused_at；不把缓存命中计作网络请求。原始归档不修改，新的归档自行包含复用字节，离线回放不依赖旧目录。

日期确认、相关性结果与选择列表保存在 search plan 目录。模型使用短 ID，程序还原 PR 标识并核对判断覆盖；缺失或重复判断会将该批拆成小批复核，最多拆分一次。仍失败的候选全部标为不确定并保留，不能默认为无关，也不会因此重新搜索。分批结果带输入摘要落盘。

搜索分页不一致时不能宣称清单完整；小区间搜索减少可变分页影响。旧归档中已经观察到、但当前可变索引不再返回的候选也会保留，并验证旧搜索的仓库和时间边界。GitHub 索引与历史可见性限制仍存在。

## 使用

```powershell
sage-daily run --collect --repository vllm-project/vllm --repository vllm-project/vllm-ascend --date 2026-11-04 --reuse-collection PATH_TO_ARCHIVE --search-plan-directory PATH_TO_PLAN --max-events 10000 --one-event-per-work --continue-on-analysis-error --backend a100 --daily-report --max-tokens-per-card 200000 --max-seconds-per-card 900
```

归档可以是带 `raw/index.jsonl` 的中断目录，已有内容不会重新下载；损坏字节不会默默当成可复用数据。缺失端点、尚未完成的下一页或不一致搜索清单需要网络补齐。采用固定 discovery_cutoff 后，后续补材不会扩大此次发现扫描的截止点。

`--screen-only` 在写完 selection plan 后停止，打印候选数、排除数、复核请求与 token 消耗，不进入取材、分析或成稿；它用于验收筛选本身，避免为了看一次判断而支付后续全部成本。`--search-scope all` 显式恢复无相关性预筛选；旧 `--performance-candidates N` 保留标题/标签限额策略作为兼容选项。`run --collection` 回放现成采集包，不隐式重新调用模型筛选。`collect` 独立兼容命令的默认范围不变。

当前相关性筛选使用截断标记与三态判断，可能有误判；计划文件保留理由供核对。后续正常分析、审查及报告门禁全部保留。此变更不负责将事实账本改写为三段正文，也不声称新的日报质量验收已完成。
