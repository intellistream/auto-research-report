# 一级栏目分类评测归档

[结论与归因](../../report-section-validation-20261103.md)。执行时间跨2026-11-03至11-04；真实Qwen、34个诊断PR及9个跨日期PR，包含全部失败。

生产首次运行43例，只有HTTP429且未取得任何HTTP200或已接受初稿的21例串行恢复；其余回答不重抽。恢复选择和原始运行分别保存在effective-assessment.json与四份运行归档。严格标签保持冻结，#65178、Ascend #20567的标签争议单列于source-review.md。

## 逐条结果（默认生产预算及明确限流恢复）

“匹配”只表示与冻结标签一致；只有confirmed且auto_passed、相关的卡可进入新布局。下表中的空栏目不等于分析失败。

| 日期 | PR | 预期栏目 | 初判 / 环路后栏目 | 结果 |
|---|---|---|---|---|
| 2026-11-02 | [vllm #56492](https://github.com/vllm-project/vllm/pull/56492) | 三 启动准备 | 三 启动准备 / 三 启动准备 | 匹配；未确认 |
| 2026-11-02 | [vllm #63440](https://github.com/vllm-project/vllm/pull/63440) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm #63927](https://github.com/vllm-project/vllm/pull/63927) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-02 | [vllm #63971](https://github.com/vllm-project/vllm/pull/63971) | 六 P/D交接 | 七 Decode / 七 Decode | 不匹配；未确认 |
| 2026-11-02 | [vllm #64659](https://github.com/vllm-project/vllm/pull/64659) | 七 Decode | — / — | 初判失败 |
| 2026-11-02 | [vllm #65004](https://github.com/vllm-project/vllm/pull/65004) | 七 Decode | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm #65007](https://github.com/vllm-project/vllm/pull/65007) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm #65013](https://github.com/vllm-project/vllm/pull/65013) | 五 Prefill | 七 Decode / 七 Decode | 不匹配；未确认 |
| 2026-11-02 | [vllm #65016](https://github.com/vllm-project/vllm/pull/65016) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-02 | [vllm #65026](https://github.com/vllm-project/vllm/pull/65026) | 三 启动准备 | — / — | 初判失败 |
| 2026-11-02 | [vllm #65028](https://github.com/vllm-project/vllm/pull/65028) | 九 输出回收 | — / — | 初判失败 |
| 2026-11-02 | [vllm #65030](https://github.com/vllm-project/vllm/pull/65030) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-02 | [vllm #65037](https://github.com/vllm-project/vllm/pull/65037) | 九 输出回收 | 九 输出回收 / 九 输出回收 | 匹配；未确认 |
| 2026-11-02 | [vllm #65082](https://github.com/vllm-project/vllm/pull/65082) | 四 接入调度 | 七 Decode / 七 Decode | 不匹配；未确认 |
| 2026-11-02 | [vllm #65084](https://github.com/vllm-project/vllm/pull/65084) | 四 接入调度 | 三 启动准备 / 三 启动准备 | 不匹配；未确认 |
| 2026-11-02 | [vllm #65086](https://github.com/vllm-project/vllm/pull/65086) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-02 | [vllm #65102](https://github.com/vllm-project/vllm/pull/65102) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm #65103](https://github.com/vllm-project/vllm/pull/65103) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm #65128](https://github.com/vllm-project/vllm/pull/65128) | 五 Prefill | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm #65166](https://github.com/vllm-project/vllm/pull/65166) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-02 | [vllm #65178](https://github.com/vllm-project/vllm/pull/65178) | 七 Decode | 五 Prefill / 五 Prefill | 不匹配；未确认（标签争议） |
| 2026-11-02 | [vllm #65182](https://github.com/vllm-project/vllm/pull/65182) | 四 接入调度 | 八 推测解码 / 八 推测解码 | 不匹配；未确认 |
| 2026-11-02 | [vllm-ascend #17147](https://github.com/vllm-project/vllm-ascend/pull/17147) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm-ascend #17489](https://github.com/vllm-project/vllm-ascend/pull/17489) | 七 Decode | 七 Decode / 七 Decode | 匹配；未确认 |
| 2026-11-02 | [vllm-ascend #18447](https://github.com/vllm-project/vllm-ascend/pull/18447) | 七 Decode | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm-ascend #18915](https://github.com/vllm-project/vllm-ascend/pull/18915) | 三 启动准备 | — / — | 初判失败 |
| 2026-11-02 | [vllm-ascend #20456](https://github.com/vllm-project/vllm-ascend/pull/20456) | 五 Prefill | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm-ascend #20567](https://github.com/vllm-project/vllm-ascend/pull/20567) | 七 Decode | 五 Prefill / 五 Prefill | 不匹配；未确认（标签争议） |
| 2026-11-02 | [vllm-ascend #20574](https://github.com/vllm-project/vllm-ascend/pull/20574) | 七 Decode | — / — | 初判失败 |
| 2026-11-02 | [vllm-ascend #20613](https://github.com/vllm-project/vllm-ascend/pull/20613) | 四 接入调度 | — / — | 初判失败 |
| 2026-11-02 | [vllm-ascend #20615](https://github.com/vllm-project/vllm-ascend/pull/20615) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-02 | [vllm-ascend #20629](https://github.com/vllm-project/vllm-ascend/pull/20629) | 五 Prefill | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm-ascend #20643](https://github.com/vllm-project/vllm-ascend/pull/20643) | 七 Decode | — / — | 漏栏目；未确认 |
| 2026-11-02 | [vllm-ascend #20668](https://github.com/vllm-project/vllm-ascend/pull/20668) | 七 Decode | 四 接入调度 / 四 接入调度 | 不匹配；未确认 |
| 2026-11-01 | [vllm #60618](https://github.com/vllm-project/vllm/pull/60618) | 五 Prefill | — / — | 漏栏目；未确认 |
| 2026-11-01 | [vllm #63174](https://github.com/vllm-project/vllm/pull/63174) | 三 启动准备 | 三 启动准备 / 三 启动准备 | 匹配；未确认 |
| 2026-11-01 | [vllm #63842](https://github.com/vllm-project/vllm/pull/63842) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-01 | [vllm #64898](https://github.com/vllm-project/vllm/pull/64898) | 五 Prefill | 五 Prefill / 五 Prefill | 匹配；未确认 |
| 2026-11-01 | [vllm #64905](https://github.com/vllm-project/vllm/pull/64905) | 七 Decode | — / — | 初判失败 |
| 2026-11-01 | [vllm #64915](https://github.com/vllm-project/vllm/pull/64915) | 八 推测解码 | — / — | 初判失败 |
| 2026-11-01 | [vllm #64927](https://github.com/vllm-project/vllm/pull/64927) | 四 接入调度 | 四 接入调度 / 四 接入调度 | 匹配；未确认 |
| 2026-11-01 | [vllm #64975](https://github.com/vllm-project/vllm/pull/64975) | 九 输出回收 | — / — | 初判失败 |
| 2026-11-01 | [vllm-ascend #20538](https://github.com/vllm-project/vllm-ascend/pull/20538) | 三 启动准备 | 三 启动准备 / 三 启动准备 | 确认并放行 |

## 归档与复核

- `prepared/`：冻结模型输入、与输入分离的标签、Word与历史来源文件哈希。33个工程条目对应34个PR，另3篇论文未送入当前PR入口。
- `production-artifacts.json.gz`：首次43例；`recovery-artifacts.json.gz`：仅21例HTTP429恢复。
- `budget-diagnostic-artifacts.json.gz`：预选七例宽预算诊断；`budget-recovery-artifacts.json.gz`：其中仅五例HTTP429恢复。初判为独立抽样，不能解释为与默认预算的因果对照。
- 每份gzip是UTF-8 JSON对象，键为运行目录内路径，值为保留原始换行的UTF-8文本。包含初稿/终稿、逐节点变化、模型请求及响应体、真实GitHub响应、trace、清单和对应实现快照。没有保存鉴权头。GitHub HTTP归档只含请求体/响应体，没有完整请求URL；工具调用定位须结合trace，不能宣称是完整网络抓包。
- `manifest.json`中的`artifacts_sha256`验证封存输出；`implementation_sha256`验证运行代码。输入清单的哈希进一步绑定标签和来源交接。原始Word及完整历史来源档案只记录哈希和路径，不重复发布；冻结PreparedInput保留此次实际使用的逐字正文。
- `initial-failure-diagnosis.json`及`diagnose_initial.py`：用MockTransport离线重放初判，禁止网络；请求比较先应用与原归档相同的凭据脱敏逻辑（普通原文“Basic Models”也可能被保守规则遮盖）。
- `source-review.md`：独立原文复核；`sha256.json`：此归档目录的发布校验清单。

读取并检查压缩包（无需模型或密钥）：

```python
import gzip, hashlib, json
from pathlib import Path

path = Path("docs/quality-cases/report-sections-20261103/production-artifacts.json.gz")
files = json.loads(gzip.decompress(path.read_bytes()))
manifest = json.loads(files["manifest.json"])
for relative, expected in manifest["artifacts_sha256"].items():
    assert hashlib.sha256(files[relative].encode("utf-8")).hexdigest() == expected
print(json.loads(files["cases/2026-11-02-vllm-63971/result.json"])["initial"]["report_section"])
```

## 复现实验

仓库根目录运行（`run`会调用模型和GitHub，要求既有个人模型凭据）：

```powershell
python scripts/prepare_section_evaluation.py --help
python scripts/evaluate_report_sections.py run docs/quality-cases/report-sections-20261103/prepared NEW_OUTPUT --workers 1
python scripts/evaluate_report_sections.py score NEW_OUTPUT docs/quality-cases/report-sections-20261103/prepared/evaluator_labels.json
```

脚本拒绝覆盖已有输出。每次运行冻结源代码、输入和标签绑定，评分拒绝未完成/实现变动/产物篡改。当前43例结论只对本次快照及配置成立；重跑是新抽样，需要保留新记录，不能替换旧失败。publish_assessment.py与两个宽预算启动脚本保留本次本地归档路径，独立重用时应调整路径，并保持同一恢复选择规则。
