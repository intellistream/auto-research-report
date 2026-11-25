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

代码以仓库的 GitHub Release 和 `v2.0` 标签交付，Python 包版本为 `2.0.0`。安装和复现均从标签检出。日报的归档、检查点、诊断及报告产物保存在各自运行目录。

10 月 22 日留出日的验收覆盖两仓 132 条合入 PR，系统筛选、取材并导出 27 条。Word 的章节、条目和来源完成对账。复读仍发现关键漏选及指标归因错误，因此本版本的交付方式保留发前复核。
