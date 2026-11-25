# 第二章优化位置图母版

固定使用 [master.svg](master.svg)，当前只把当天全部已展示工程条目（含待审核）的 A/V 编号填入八个位置，P 论文不填执行图，另存输出图。环节、节点、连线和版式不随日报变化。

母版用 `【A/V/P 编号】` 标出可填写的位置。实际生成时替换占位符，没有编号的位置清空。图内不显示“分离部署时启用”“生成过程中逐步返回文本”等解释性文字。

## 文件

| 文件 | 用途 |
| --- | --- |
| [master.svg](master.svg) / [PNG](master.png) | 可编辑的固定母版和 2200×2100 预览 |
| [numbers.json](numbers.json) | 空白八位置编号清单 |
| [numbers.example.json](numbers.example.json) | 示例编号清单，仅展示格式 |
| [filled.example.svg](filled.example.svg) / [PNG](filled.example.png) | 示例编号生成图 |
| [fill_numbers.py](fill_numbers.py) | 独立填充工具，仅使用 Python 标准库，不是生产算子 |

## 位置键

| 键 | 环节 |
| --- | --- |
| startup | 服务启动与模型准备 |
| scheduling | 请求接入与调度 |
| prefill | Prefill 输入上下文处理 |
| pd_transfer | P/D 分离部署的缓存交接 |
| decode | 常规生成 |
| speculative | 推测解码 |
| output_return | 输出返回与状态更新 |
| resource_reclaim | 资源回收与缓存保留 |

当前最后两个位置分别对应第九章“输出返回与状态更新”和第十章“资源回收与缓存保留”。全部展示工程条目按所在章节单选位置，跨图恰好一次；待审核同样填图，填图不代表审查通过。分类缺失的临时位置按[当前契约](../../../contracts/daily-report.md)显式说明；旧分类由当前接口拒绝。单个位置使用编号数组，需要明确分成两行时使用二维数组。缺失键按空数组处理，未知键和非法编号会被拒绝。

```json
{
  "startup": ["A1", "V1"],
  "prefill": [["V2"], ["A2"]],
  "decode": [],
  "pd_transfer": []
}
```

此片段只说明格式，不是完整日报。通用填图工具只检查数组和区域格式，不承担分类核查。当前报告额外保证全部工程编号唯一、论文无图号。正式清单应从正文冻结编号与位置映射生成，不让模型另行编号。

## 生成 SVG

从仓库根目录运行：

```bash
python docs/templates/daily-report/flow/fill_numbers.py --master docs/templates/daily-report/flow/master.svg --numbers docs/templates/daily-report/flow/numbers.example.json --output outputs/daily-report-template/filled.svg
```

填写最终编号清单后替换 `--numbers` 即可。工具拒绝覆盖母版、输入和既有输出，也拒绝固定区域容纳不了的编号；不会移动节点、缩小字体或截掉条目。

SVG 可直接查看，或用标准 SVG 渲染器转换成 PNG。预览使用微软雅黑；其他系统需提供该字体或相近中文字体。PNG 是导出预览，修改以 SVG 为准。

本母版已由生产日报和独立组装共用，不新增图文语义审查。

运行补充：编号工具现委托 `sage_vllm_daily.daily_report.diagram.fill`，仓库根目录安装项目后运行；独立组装入口自动调用同一实现，并用 resvg 及本机CJK字体导出PNG。固定SVG母版字节不变。
