# 2026-11-04 独立分类复核归档

[结论、逐项指标与归因](../../report-section-validation-20261104.md)。本轮仍未通过分类效果验收。

## 可直接核对

- `paired-assessment.json`：同初稿 28 例，旧／新标签分别计分。旧确认没有新 receipt，因此 `confirmed_correct=0` 是新记录校验口径；旧控制器正确确认数 1 另见 `legacy_confirmed_status`，不可当成旧版没有确认。
- `production-assessment.json`：9 个跨日期来源重新生成初稿并进入生产节点，非同初稿因果对照。
- `postrun-audit.json`：逐例类别、确认、完整终态、失败检查点、累计用量及正文／证据哈希。`pending_whole_cards` 在评分器中表示未放行，不是严格 `final_status=pending`；精确状态见本文件。
- `evaluator-labels.json`、`adjudications.json`：评分端标签；模型输入不加载它们。
- `production-launch-failure.json`、`production-launch-error.txt`、`preservation-launch-failure.json`：模型请求前的启动失败记录，修复后另开目录，没有覆盖在线失败。

## 完整原始运行

三个压缩包保存各自 `manifest.json` 及全部封存文件：冻结生产源码／Prompt、执行驱动、初稿、终稿、模型请求与原始响应、Trace、用量、哈希。保留字节而非读取后统一换行；二进制缓存文件也按原清单保留。

| 归档 | 内容 | 文件数（含 manifest） |
|---|---|---:|
| `paired-artifacts.json.gz` | 28 例；35 个模型响应 | 439 |
| `production-r2-artifacts.json.gz` | 9 例；41 个模型响应 | 261 |
| `preservation-r2-artifacts.json.gz` | 3 张非空装配正文卡片；3 个模型响应，均未确认分类 | 171 |

`sha256.json` 是压缩包哈希。解压格式为 `{"format":"file-bytes-base64-v1","files":{"相对路径":"base64原始字节"}}`，可这样恢复单个包并逐文件核验：

```python
import base64, gzip, hashlib, json
from pathlib import Path

archive = Path("paired-artifacts.json.gz")
output = Path("restored-paired").resolve()
payload = json.loads(gzip.decompress(archive.read_bytes()))
assert payload["format"] == "file-bytes-base64-v1"
for relative, encoded in payload["files"].items():
    path = (output / relative).resolve()
    assert path.is_relative_to(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(encoded, validate=True))
manifest = json.loads((output / "manifest.json").read_text("utf-8"))
for relative, expected in manifest["artifacts_sha256"].items():
    assert hashlib.sha256((output / relative).read_bytes()).hexdigest() == expected
```

离线重算：从仓库根目录执行 `python scripts/evaluate_section_repair.py score 恢复目录 docs/quality-cases/report-sections-20261104/evaluator-labels.json docs/quality-cases/report-sections-20261104/adjudications.json`。评分器在冻结实现的子进程中重算 receipt；不要用模型声明的 `confirmed` 直接算成功。

`postrun_audit.py`、`run_preservation_probes.py`、`publish_artifacts.py` 保留执行时的工作目录约定，用于追踪实验，不属于生产算子。只有显式运行在线驱动才会访问模型。前三份评分／审计 JSON 和压缩包无需联网即可检查。配对时恢复旧初稿预算；独立正文保护探针因缺原生成用量采用新预算，不纳入同预算比较。

短输入是挑选出的原文片段，不保证完整覆盖；全部 Card 原始证据仍保留。源码快照按调用时字节封存；交付版仅整理了审稿 Prompt 末尾空行，不改变其文字或请求逻辑。
