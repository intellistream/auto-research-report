# 同材料分句审查复测

这是 2026-11-03 冻结诊断记录，不是已合格日报。结论与整稿评测边界见[报告](../../agent-loop-validation-20261103.md)。

- `a7-run1/2`、`transfer-run1/2` 保存同源四次写作的输入、结果、全部尝试、HTTP 响应、用量与稿件。run2 另有保留信息的阅读布局。
- `implementation-run1/2` 与 `snapshots.json` 保存每轮源码/Prompt；同轮两个快照逐字相同才去重。
- `controlled-review` 保存 8 条固定断言的新旧对照，预先标签、4 次请求与所有响应；包括构造变体，不是独立泛化验证。
- `json-mode-restore` 保存一次相同请求加 JSON object 的重新审阅；不是对旧输出的字节级修复。
- `source-audit` 区分已存在但遗漏的事实、未接入附件的作者文档与尚缺的历史生产代码；检索请求未执行。
- `final-review` 为独立模型辅助源核对，不是人工盲评。
- `manifest.json` 逐文件锁定 SHA-256；`.gitattributes` 保留冻结换行。

运行 `python docs/quality-cases/editorial-validation-20261103/replay.py` 可用每轮冻结源码离线重放四份完整结果、Prompt、schema 与请求，零模型请求。冻结脚本中的研究目录路径仅作当时执行记录。原有历史档案保持原样。
