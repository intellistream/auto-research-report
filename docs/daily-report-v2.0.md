# 日报系统 v2.0 启动与发布

v2.0 面向日常生成与发前复核。系统按北京时间自然日检索 vLLM 与 vLLM Ascend 当天合入的 PR，经过筛选、取材和审查后输出十一章 Word。每条入稿 PR 使用「问题、优化方法、效果与边界」三段。首章根据当天实际入稿内容归纳。

## 安装

需要 Python 3.11 或以上。Windows 可用系统微软雅黑，Linux 安装 Noto CJK 字体（Debian 或 Ubuntu 的 `fonts-noto-cjk`）。私有仓库需要 GitHub 访问权限，首次克隆前用 `gh auth login` 登录。下面以 PowerShell 为例。

```powershell
gh repo clone intellistream/auto-research-report sage-daily-v2
Set-Location sage-daily-v2
git fetch origin tag v2.0
git switch --detach v2.0
python -m venv .venv
& .\.venv\Scripts\python.exe -m pip install '.[report]'
```

在运行终端配置 `OPENCODE_GO_API_KEY`。以下命令从 GitHub CLI 把检索所需的令牌传给当前进程。所用 OpenCode Go 后端为付费 `deepseek-v4.1-flash`，此版本的该后端请求关闭思考。

当前开发分支也把该后端用于普通分析和三栏写作。下面显式设置当前进程的后端，避免终端中遗留的 `longcat` 或 Qwen 配置影响未传 `--backend` 的命令；不修改系统环境。缺少 Go 密钥时会报错，不会改用其他模型。

```powershell
$githubToken = gh auth token --hostname github.com
if ($LASTEXITCODE -ne 0 -or -not $githubToken) { throw '请先登录 GitHub CLI。' }
$env:GITHUB_TOKEN = $githubToken.Trim()
$env:SAGE_DAILY_BACKEND = 'opencode-go'
if (-not $env:OPENCODE_GO_API_KEY) {
    $env:OPENCODE_GO_API_KEY = [Environment]::GetEnvironmentVariable('OPENCODE_GO_API_KEY', 'User')
}
if (-not $env:OPENCODE_GO_API_KEY) { throw '请配置 OPENCODE_GO_API_KEY。' }
```

可用 `sage-daily run --help`、`sage-daily write-entry --help` 和 `sage-daily assemble-report --help` 查看后端选项。复现 `v2.0` 发布标签时，继续使用下方已有的显式 `--backend opencode-go` 参数；开发分支的默认值不改变历史发布版本。

## 生成日报

把日期换成北京时间已经结束的一天。每次运行写到独立目录，保留检索计划、采集归档与输出。

```powershell
$reportDate = '2026-10-22'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
$runRoot = Join-Path $PWD "outputs/daily-$reportDate-$stamp"
$daily = Join-Path $PWD '.venv/Scripts/sage-daily.exe'
$runArgs = @(
    'run', '--collect', '--date', $reportDate,
    '--repository', 'vllm-project/vllm',
    '--repository', 'vllm-project/vllm-ascend',
    '--backend', 'opencode-go', '--daily-report', '--direct-reader-writing',
    '--one-event-per-work', '--screen-input-policy', 'editorial-v2',
    '--shortlist-high-value', '--recheck-archived-evidence',
    '--search-plan-directory', (Join-Path $runRoot 'plan'),
    '--collection-root', (Join-Path $runRoot 'collections'),
    '--output', $runRoot
)
if (Test-Path -LiteralPath 'history.json') {
    $runArgs += @('--screen-history', (Resolve-Path -LiteralPath 'history.json').Path)
}
& $daily @runArgs
```

首次运行可省略往期索引。有往期定稿时，把已报道的 PR、日期和结论整理为 `history.json`，用于判断重复和新增贡献。见 [筛选历史索引格式](operators/input/search-events.md)。

## 交付 Word

命令会打印 `Word draft` 路径，通常在 `<运行根目录>/<日期>/<运行编号>/daily-report/report.docx`。同目录的 `manifest.json` 记录运行状态和入稿覆盖，`candidate-outcomes.json` 与筛选计划可用于追查缺项。

发送前快速核对首章和正文的关键结论，重点看重要 PR 是否漏选、被测版本与指标是否准确。`partial_draft` 需要查看 `semantic_quality` 和诊断，处理待确认的事实或章节后再发送。`completed_program_checks` 表示程序检查通过，仍按发前复核流程交付。

已有归档和卡片时可续跑组稿。保留原运行目录的 `pr-inventory.json`，把下面的两个路径替换成实际的运行目录与采集包目录。

```powershell
$previousRun = '路径到上一轮运行目录'
$sourceCollection = '路径到该次采集包目录'
$resumeArgs = @(
    'assemble-report', '--date', $reportDate,
    '--input', (Join-Path $previousRun 'cards.jsonl'),
    '--source-collection', $sourceCollection,
    '--reader-checkpoint', (Join-Path $previousRun 'daily-report'),
    '--direct-reader-writing', '--model', '--backend', 'opencode-go',
    '--output', (Join-Path $runRoot 'resumed-report')
)
& $daily @resumeArgs
```

## 版本发布

### 当前 main 的 Reader 放行与单次复审

2026-12-07（PR #118）后的 main 在既有直接写作组稿阶段保存 `reader-receipts.json` 和 `publication-decisions.json`，按最终展示和来源独立决定可否入稿。`ReaderReceipt.verified` 或 Card 的历史状态都不能单独授权发表。Python `run_daily_report(..., direct_reader_writing=True, isolate_reader_failures=True)` 可隔离未 ready 项并保留缺项/候选 pending；默认关闭，没有同名 CLI 开关，不改变 SAGE 图或维护职责。

只需处理指定 PR 阻塞项时，使用 [`sage-daily validate-reader-once` / `validate_reader_once(...)`](daily-report-assembly.md#单次-pr-reader-复审)，每目标至多一次最小修订和一次原校验，不重跑整报写作、概览、Word 或图。新目录保存 `validate-reader-once.json` 审计、`publication-decisions.json`、`reader-receipts.json` 等完整检查点；只有整批 ready 退出 0，其余决定或输入错误为 2。原始输入不覆盖，真实审核后仍未 ready 的项保留未决。此处描述当前 main；本页原 `v2.0` 标签安装示例不保证具有这个新命令，应先检查所用版本 `validate-reader-once --help`。正常生成与最终排版仍使用上方原入口。

代码以仓库的 GitHub Release 和 `v2.0` 标签交付，Python 包版本为 `2.0.0`。安装和复现均从标签检出。日报的归档、检查点、诊断及报告产物保存在各自运行目录。

10 月 22 日留出日的验收覆盖两仓 132 条合入 PR，系统筛选、取材并导出 27 条。Word 的章节、条目和来源完成对账。复读仍发现关键漏选及指标归因错误，因此本版本的交付方式保留发前复核。
