# 可运行的日报交付样例

全部是合成离线材料，不代表真实采集、性能结果或完整论文 Card。`input.json` 是完整目标批次：7 个工程条目保留 v1 event/analysis，论文用现有 v2 origin 的最小身份投影；各项增加暂定 report_content。接口假设见[契约](../../docs/contracts/daily-report.md)。

`responses.json` 是手工构造的离线模型替身，故意倒置组序和成员序，程序必须恢复稳定身份顺序；不作为固定类别目录或语义标准答案。8 项恰好一次；启动2项、调度2项、Prefill1项、输出/回收2项、论文1项。Prefill 只映射到自身位置，论文不填执行图；返回与回收分别一项，各占唯一位置。其他空章仍保留并显示空章说明；多图位置不再向其他正文章节追加引用列表。各非空章的 intro 与 chapter_summary 分别是动态导语和一句问题总结的合成测试替身，不是永久章节文案。

```bash
python -m pip install -e ".[dev,report]"
sage-daily assemble-report --input examples/daily-report/input.json --responses examples/daily-report/responses.json --output outputs/daily-report-example
python -m pytest tests/test_daily_report.py
```

期望：退出码0，manifest.status=completed_program_checks、semantic_quality=not_assessed，生成十一章、24段正文、A1—A3/V1—V4/P1、flow.svg/png 和 report.md/docx。五个非空工程章的分组响应同时带章首导语；论文章另一次取导语及问题总结，仍直接列 P 条目。默认示例完全离线，不读取密钥。

各 *.schema.json 从同名 Pydantic 类型导出；测试核对源码与 Schema 同步。新增入口不是 SAGE 算子类，因此不冒充 examples/operators/CASES 的额外节点；20个已有节点案例另行完整运行。

真实模型运行将 --responses 改为 --model，密钥来自已配置环境；网络需要时显式 --model-proxy。已完成运行的 responses.json 可在同输入下显式重放到新目录，输入哈希变化则拒绝；不覆盖旧目录，不永久缓存单张 Card 的组名。

[report.expected.md](report.expected.md) 与 [flow.example.png](flow.example.png) 是本离线响应的实际示例产物；[numbers.expected.json](numbers.expected.json) 是统一编号清单。它们只描述这一批冻结输入，不是固定分类标准。示例Markdown的图片路径指向同目录flow.example.png；运行输出仍使用flow.png。

当前响应文件版本daily-report-responses/0.3：summary为完整正文字符串，不含支持身份；报告版本daily-report/0.4。分章响应新增 intro，输入为0.2；旧0.1/0.2响应不作自动迁移。

Word 导出统一使用 Microsoft YaHei（微软雅黑），标题、正文与来源链接不继承主题字体；manifest.checks.word_font_settings=passed 表示字体声明检查通过，阅读端仍需安装该字体。这不等于实际页面渲染已检查。

Word中的流程图与图题均在正文区域水平居中，manifest.checks.word_figure_alignment记录机械检查结果。冻结响应保持原样，用于程序回归；修改生成提示词不会改变重放文本，不能用重放声称新版导语或归纳已变短。

当前真实实测输出已于2026-11-03被用户确认为初版：26项、17组、6条导语，第一章315字符，Word12页。其输入与原始回复留在本地，不复制进本目录。这里的8项合成输入、冻结响应和预期Markdown已于2026-11-06同步新版章节与唯一图号，继续用于程序回归，与确认初版的真实模型结果明确区分。

实时组稿会核对章首导语与归纳，有原始证据的待核查条目另做来源事实提取与字段核对。当前冻结响应 daily-report-responses/0.3 的可选 pending_prose 保存最终字段替换，重放时按本批输入哈希恢复展示修正。此目录的合成样例用于验证当前格式的组稿和导出。

## 待审核条目共同填图的离线样例

`pending-input.json` 和 `pending-responses.json` 是固定合成输入及模型替身，不调用网络或真实模型：

```bash
sage-daily assemble-report --input examples/daily-report/pending-input.json --responses examples/daily-report/pending-responses.json --output outputs/pending-display-offline
```

四项分别为一项普通工程、一项按标题暂列启动章的待核查工程、一项缺少分类与标题线索而暂列调度章的待核查工程，以及一项待核查论文。三个工程编号全部恰好填图一次，论文 P1 不填图；三项待核查正文均保留末尾核查标记。图下明确说明两项临时位置，不把填图当作分类确认或审查放行。正文不再追加环节定位第四行。冻结响应只验证程序交接及排版，不验证语义质量。

## 章节问题总结的兼容示例（2026-11-14）

本目录冻结响应在九个内容章的每个非空章增加 `chapter_summary`，在 `front_matter_summaries` 保存第一章 `overview_chapter_summary` 与第二章 `flow_chapter_summary`；通过 `chapter_summary_policy=chapter-summary/0.1` 表明新生成报告需检查缺项。这里的输入仍只有六个非空章，其他三章为空，既不生成总结也不补造关注点。完整九个内容章的受控模型链路另见 `tests/test_chapter_summaries.py`。

运行产生的 `report.json` 将内容章句子保存在 `chapters[i].chapter_summary`，前两章两个字段在顶层；Word/Markdown 在各章标题后新增同文的“问题总结：”段落。`intro`、完整 `summary`、条目正文和来源不被替换。全部例句为合成确定性夹具，不代表真实模型生成质量。

新模型生成句子目标25—45字符，硬上限60字符，超长修正一次后仍不合规则省略；本目录冻结响应及旧报告仍按180字符读取上限保真重放。

同版本旧报告和旧冻结响应缺少这些可选字段时仍可读，不从旧导语生成默认值。新生成缺项则是 `partial_draft`，冻结重放保留这一状态。`sage-daily export-workflow-contracts --output <新目录>` 同时导出同源 Schema 与独立索引 `daily-report-schemas.json`；算子索引不增加伪造节点。详细规则见[契约](../../docs/contracts/daily-report.md#每章一句问题总结)。
