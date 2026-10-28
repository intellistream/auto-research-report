# GitHub 采集基础：2026-10-28 验证记录

本记录对应首批实现。验证不使用模型服务，也不生成性能结论。原始响应仅保留在本地忽略目录，不自动提交第三方完整正文。

## 真实执行

两次运行均使用真实 SAGE SourceRetrieval → PersistCollectionCheckpoint → CollectionReceipt，访问 GitHub REST API。

目标窗口是北京时间 2026-10-28 09:00–10:00，即 UTC `[01:00,02:00)`。两次均为人为限定记录数的采样，不是完整日报采集验收。

| 运行目录末段 | 请求数 | 标准化记录 | 事件/候选 | 结果 |
|---|---:|---:|---:|---|
| collect-a985ab4bd038 | 35 | 4 | 2 | partial：查询总数变化、页数预算、记录预算 |
| collect-e26815c8eb46 | 24 | 2 | 12 | partial：查询总数变化、记录预算 |

目录位于 `collections/live-smoke/2026-10-28/`。首批采样时目录 ID 与包内 run_id 分开生成；后续实现已统一为同一 ID，不改写已有证据包。

第二次采样优先核实生命周期命中的候选，并在仓库间交替处理：

| 来源 | 原始页面 | PR 创建时间（UTC） | 北京时间 |
|---|---|---|---|
| vLLM | [PR #64180](https://github.com/vllm-project/vllm/pull/64180) | 2026-10-28 01:59:59 | 09:59:59 |
| vLLM-Ascend | [PR #20018](https://github.com/vllm-project/vllm-ascend/pull/20018) | 2026-10-28 01:54:24 | 09:54:24 |

两条记录均可由归档的 PR 详情 `/created_at` 核对，页面身份已另行打开核对。12 项中有 9 项确定窗口内事件、3 项 commit 时间候选；后者明确标记 uncertain，不作为准确 PR 推送时间。材料包括评论、评审、review comments 及提交消息。

该采样不筛除文档 PR，不证明这两项带来性能收益。相关性判断留给研究阶段。

## 真实运行发现的问题与处理

1. 两个 updated 查询在分页时出现 total_count 变化。程序保存 `search_count_changed`，保留已有结果并将整包标为 partial，没有假装完整。
2. 早期按 PR 编号升序处理会优先访问旧 PR，较长的时间线消耗预算。已增加离线回归测试，改为优先生命周期候选、仓库间交替取记录。
3. max_records=2 的采样会明确记下其他候选的 record_budget 失败范围。CLI 退出码为 2，不能作为完整采集的成功信号。
4. GitHub PR commits 端点有数量限制；达到 250 项时保守标记 `commit_history_limit`，不宣称全部历史已获取。依据：[GitHub PR commits API](https://docs.github.com/en/rest/pulls/pulls#list-commits-on-a-pull-request)。

## 离线回放

两份归档均已运行 replay-collection：文件哈希验证通过，从原始响应重新生成的 records、events、materials、discoveries 与已保存结果一致。因为原采集为 partial，回放命令也返回 2；这与“回放不一致”是不同情况。

可复核命令：

```bash
sage-daily replay-collection --input collections/live-smoke/2026-10-28/collect-e26815c8eb46
```

## 尚未完成的验收

本地离线检查：85 项测试通过，Ruff lint 与格式检查通过，`git diff --check` 通过。README 已在本地 Markdown + Mermaid 预览中检查采集图，节点、文字与连线无重叠或裁切。现有 v1 演示与 v2 证据校验保持可执行。

- 两个仓库完整一天、足额预算的真实采集；当前采样不能满足这一条。
- arXiv #3 负责人对公共契约的外部确认与实际适配器联调；本次未代替负责人作确认。
- 模型研究、语义核验、定向补查、统一 daily 命令和自动策略更新。
- 搜索索引延迟、已删除对象、历史正文恢复及分页漂移的绝对完整性无法由本采集器保证。
