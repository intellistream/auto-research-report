# 逐断言环路的全部尝试与重放

本目录是 2026-11-03 的冻结诊断材料，不是合格日报样本。实现及结论见 [报告](../../agent-loop-claims-20261103.md)。

- `a7-run1…5`、`transfer-run1…5`：相同源输入的全部尝试。每个目录有 input、run、result、raw-responses、usage、trace，以及有文案时的 draft。
- `implementation-run1…5`：对应源码与 Prompt；`snapshots.json` 指定映射。同轮两个快照逐字相同后才去重。各 run.json 的实现指纹可复核，不能用当前代码解释旧 schema。
- `review-probes`：8 个构造挑战、两次 HTTP 502；原始标识带 correct/corrupted。
- `review-probes-retry`：同样 8 项改中性标识，两次仍 502；不是独立样本或识别率成绩。两目录保留当时运行脚本与快照，脚本原路径布局只作审计，不作为公共调用入口。
- `final-review`：独立源核对、run4 失效细节及最终服务失败；前期对比报告也保留在 probe 目录中。
- `run-summary.json`：35 次整稿调用尝试与 78,970 个服务报告 token。probe 四次失败另计，未返回 usage 的成本未知。
- `manifest.json`：除自身之外所有文件的 SHA-256；`.gitattributes` 防止 Git 改变冻结文件换行。

在项目已安装的环境运行：

```powershell
python docs/quality-cases/editorial-claims-20261103/replay.py
```

脚本在临时目录复制当前未改变的包依赖代码，再覆盖对应轮次源码快照；不会改工作区，也不会联网。逐项核对 Prompt、请求输入、schema 和整个 result，失败同样重放。可用 `--case transfer-run4` 选单次。它证明归档可复现，不能证明语义质量。

最终 run5 没有新的成功模型响应，所以分句审查与局部修订的真实收益仍待验证。所有结果保持 `needs_semantic_review`。历史 `editorial-facts-tables-20261102` 归档保持原样；其原 replay 对应原实现，不是当前编辑 schema。
