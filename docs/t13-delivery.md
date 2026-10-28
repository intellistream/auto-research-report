# T13 交付说明

日期：2026-10-28。卡片循环已迁移为 SAGE 本地图级反馈；报告级循环保持原实现。
未修改 schemas.py，未执行 Git 写操作。代码与离线验收通过；图的视觉预览受浏览器权限限制，未完成。

## 文件与接口

- `src/sage_vllm_daily/review/graph.py`：新增运行时消息、拆卡、三类 Agent 节点、合流守卫、有状态汇总和资源清理。
- `src/sage_vllm_daily/pipeline.py`：删除 ReviewLoopOperator，接入反馈图，finally 关闭节点；AnalyzeEvents 使用共享 GraphTrace。
- `src/sage_vllm_daily/review/loop.py`：保留纯函数参考执行器；抽取共同守卫、补查、修订、日志终结和安全异常原因函数。两种执行器均将代理异常转 escalated；错误原文不写入日志。
- `tests/test_sage_feedback.py`、`tests/test_review_graph.py`：最小反馈环与图专属测试。
- `tests/test_review_loop.py`、`tests/conftest.py`：同一套原语义断言分别运行参考执行器和真实 SAGE 图。
- `tests/test_pipeline.py`、`tests/test_search_agent.py`：核对实际拓扑、三节点代理/预算/Trace 身份、客户端关闭及零 token 节点 trace。
- `README.md`、`docs/architecture.md`：按实际 env.pipeline 更新图和数据契约，样式类保留 arr 前缀。

新增主要接口：

```python
CardMessage(run_id, card, budget, context, round=1, ...)
ExplodeCards(run_id, guard, demo=False, no_review=False).execute(batch)
MergeRework(guard).execute(message)
ReviewAgentNode(guard, demo=False, config=None, as_of=None, resources=None, agent=None)
SearchAgentNode(guard, demo=False, config=None, as_of=None, resources=None, agent=None)
ResearchAgentNode(guard, demo=False, config=None, as_of=None, resources=None, agent=None)
# 三个节点：execute(CardMessage) -> CardMessage；close() -> None
CollectCards().execute(message)  # 未收齐返回 None；收齐返回原批次 dict
CardGraphResources().close()
build_card_review_graph(env, batches, run_id, guard, *, demo=False,
                        no_review=False, config=None, as_of=None, resources=...)
```

CardMessage 是进程内信封，复用现有 Card / ReviewVerdict / Budget；context 引用
CardBatch(run_id, batch, expected_ids)。守卫状态为 fingerprint_history、unchanged、
seen_content、empty_searches，另含当前 verdict、record、本卡 review_log 和 status。
没有另造 v2 分析/证据模型，没有对其他任务的 schema 或接口请求。

## Merge 与结束语义

接线使用：

```python
future = env.from_future("card_rework")
merged = initial.connect(future).map(MergeRework, guard)
# Review 的终态分支进入 CollectCards；返工分支进入 Search、Research。
revised.fill_future(future)
```

connect + map 对每条输入分别调用 execute，不等待另一条流配对，不需要 comap。
最小测试先于业务改动通过：两个源元素依次经历 0→1→2→3 与 10→11→12→13，
上一元素反馈队列清空后才读取下一元素；autostop 正常结束。源码行为与任务背景一致。

实际 env.pipeline 为 16 个执行算子加一个已填充的 card_rework 占位。
fill_future 将真实回边接到 ResearchAgentNode → MergeRework，input_index=1。
`test_actual_pipeline_feedback_wiring` 核对全部边及并行度，并禁止调用参考循环。

ExplodeCards 在发消息前记录本批次所有唯一 card_id，包含不相关卡。
CollectCards 确认每条消息为终态、ID 属于 expected_ids 且没有重复，收齐后按原顺序
输出 cards 与逐卡逐轮 review_log，仅发一次。零卡发 EmptyBatch 标记。
因此完成判定不依赖 StopSignal，不会在等待源结束时阻塞 BFS。
重复终态（包括已完成 run 的迟到消息）报错。

保守保留参考语义：预算先查；审查通过优先于内容守卫；未通过再依次检查无进展、
振荡、max_rounds。Review 也检查已有枯竭计数；Search 产生第二次空检索后立即升级，
避免额外一次审查和 token 消耗。节点异常转 escalated；round > max_rounds + 1
由 MergeRework 记录 guard_bug 并终止。Search/Research 产生的终态走回边后透传，
不会再次调用审查代理。--no-review 通过独立 review_disabled 标志保持 pending 语义。

运行时只自动关闭 sink，因此 CardGraphResources 在 run_pipeline 的 finally 中关闭
全部节点。Review 持有自己的 LLMClient；Search/Research 各自持有代理，代理原有的
逐调用 LLMClient 上下文负责关闭连接。预算按卡跨轮共享，Trace 按 run 共享。

## 验证结果

- 全量测试：**859 passed**，包含原测试、三张 T1 fixture 和 demo 逐轮日志对照。
- 五种守卫、token/tool/time 预算、补查后重写放行、多轮放行、代理初始化与执行异常、
  非法返回、guard_bug 真反馈环退出、零卡完整流水线、乱序完成稳定输出、重复终态报错均覆盖。
- T1 correct / overclaim / number_mismatch 与 demo：固定时钟下 cards 和完整逐轮
  review_log **精确相等**；六种代理异常/非法返回场景也与参考实现逐轮相等。
- `sage-daily demo --date 2026-10-24`：一张补查重写后放行，一张 no_progress 升级。
  与迁移前实际输出比较：events.jsonl、cards.jsonl、report.md、report.json 字节相同；
  两类 review_log 排除 usage.seconds 后相同；manifest 排除 run_id/created_at 后相同。
  trace 按要求增加 node 归因与 graph_node 记录；demo 仍零 token、无网络。
- `sage-daily eval --suite examples/eval --mode fixture`：全部评估输出文件与迁移前
  **字节相同**。gold 误报 **1/5**，错误放行 **0/16**，首轮检出 **16/16**。
- Ruff lint：通过。Ruff format：**69 files already formatted**。
- `git diff --check`：通过（只读检查）。

验证产物位于工作目录旁 `../codex-tasks/`：`t13-before/`、`t13-after/`、
`t13-eval-before/`、`t13-eval-final/`、`t13-pipeline.json`。

此 Windows 沙箱中 pytest 的 mkdir(0o700) 创建目录后无法再访问。初次全量测试
因此出现 52 个临时目录 setup 错误；采用仅测试进程使用的目录 ACL 继承包装后，
所有测试通过。复现最终测试：

```powershell
$env:PYTHONPATH = 'src;../codex-tasks/t13-test-support'
$env:PYTEST_ADDOPTS = '-p no:cacheprovider --basetemp=../codex-tasks/t13-acceptance-tests --tb=short'
& ../.venv-scaffold/Scripts/python.exe -m pytest
```

`t13-test-support/sitecustomize.py` 仅将 mkdir 的 0o700 参数改为继承目录权限的 0o777，
不修改测试逻辑或应用代码。普通环境直接运行 python -m pytest 即可。
初次失败留下的 `pytest-cache-files-2znfpput/`、`pytest-of-Administrator/` 无法访问或清理。
默认 Ruff format 扫描它们时返回权限错误；最终检查只排除这两个非源码临时目录：

```powershell
& ../.venv-scaffold/Scripts/python.exe -m ruff check . --extend-exclude pytest-cache-files-2znfpput,pytest-of-Administrator
& ../.venv-scaffold/Scripts/python.exe -m ruff format --check . --exclude pytest-cache-files-2znfpput,pytest-of-Administrator
```

## 已知限制与未完成项

- parallelism>1、远程/分布式后端未验证；消息使用共享进程内引用，GraphTrace 的节点上下文
  仅适用于当前同步本地执行。未实现持久化恢复，完成 run 的去重状态也没有无限流回收策略。
- 保留现有同步工具限制：超时只能在调用返回后检测；不能抢占永不返回的外部工具。
- 未调用真实 LLM 或外部证据服务；真实代理接线由 MockTransport 离线覆盖。
- README 与 architecture 的 Mermaid 源码一致，已与实际全部边核对。**视觉预览未完成**：
  浏览器自动审批拒绝打开本地预览 `http://127.0.0.1:8769/`，返回未授予来源访问权限。
  未绕过该限制；预览 HTML 保存在 `../codex-tasks/t13-preview/`，本地预览服务已停止。
- 上述两个 pytest 临时目录需要由具备相应 Windows 权限的维护者清理；没有改动其外的权限。

无其他业务未完成项，无需其他任务提供接口变更。
