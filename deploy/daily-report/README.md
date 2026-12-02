# 日报的正式控制与部署

这里保留现有 `scheduler.py` 的单 worker、采集、初筛、分析、reader、图和导出流程。程序检查通过仍不等于来源人工审核通过。没有新 controller，也不会自动开启定时任务。

## 从明确的 main commit 部署

在目标 Linux 主机上，以能保留现有文件所有者的部署用户运行。使用仓库已合并 commit 的完整小写 40 位 SHA；分支名、HEAD 和缩写都会拒绝。已有虚拟环境及依赖由主机管理，工具不会安装软件包。

```bash
python scripts/deploy_daily_report.py \
  --repository /root/work/auto-research-report \
  --commit <40hex-merge-commit> \
  --root /root/daily-report
```

默认只暂存和校验。脚本用 `git archive` 读取该 commit 中的固定路径 `src/`、`config/`、`scripts/`、`pyproject.toml`、`README.md` 和 `deploy/daily-report/`，忽略工作区未提交修改。每个归档文件还须匹配对应 Git blob，避免换行转换、`export-subst` 等造成部署字节偏离源码。

新目录为 `/root/daily-report/releases/git-<commit>/generator/`。外层 `entrypoint.py` 与该 commit 的 `deploy/daily-report/entrypoint.py` 字节相同。新的 `release-receipt.json` 记录 `source_commit`、归档 SHA、所有运行文件 SHA 和现有模型/公告日期契约；旧 release 和旧 receipt 不覆盖。重复执行只接受完全相同的已有 release。

新代码目录为 0755，普通文件为 0644，Git 可执行文件为 0755。每次都必须以 `dailyreport` 用户实际运行 `--release-info`、`assemble-report --help` 和源码 import provenance 探针。探针必须从新 `generator/src` 加载模块；只有 root 能读取代码不算通过。探针不读取凭证或运行模型。

激活前由操作员 fetch main，并确认指定 SHA 属于 main 历史；工具可预检其他明确 commit，但不把它说成已验证 main：

```bash
git -C /root/work/auto-research-report fetch origin main
git -C /root/work/auto-research-report merge-base --is-ancestor <40hex-merge-commit> origin/main
```

确认上述结果、探针输出和当前 `scheduler.json` 的 SHA 后，才显式激活：

```bash
sha256sum /root/daily-report/config/scheduler.json
python scripts/deploy_daily_report.py \
  --repository /root/work/auto-research-report \
  --commit <40hex-merge-commit> \
  --root /root/daily-report \
  --activate --expected-config-sha256 <actual-64hex-config-sha>
```

激活读取并持有原有 `state.lock`、`generator.lock`；忙时直接拒绝，不创建或修改日数据锁。先备份 config 和现有控制文件到 `deploy/backups/`，再逐文件原子替换，最后切配置；失败时恢复已替换文件。保留原 uid、gid 和 mode。明确列入控制清单的新文件可原子创建，使用已部署 scheduler 的 owner/group 与归档文件模式；审计记此前不存在，回滚只删除本次创建且 SHA 仍相符的单文件。配置仅更新 `generator_command`、`source_dir`、`generator_commit` 三项，保留数据目录、字体、凭证位置、时区、模型配置和调度参数。不会启动/停止 daemon、服务或 timer，也不修改 secrets、日报归档、model state 或缓存。已有 daemon 不会被本工具重启；操作员应在日任务空闲时切换，并按原运行方式加载新配置。

新 commit 配置须满足对应 release 的 `source_commit`、入口布局、完整文件清单和所有 SHA。旧两个 baseline 仍可读取。schema 1 的 `state.json` 顶层旧 hash 继续作为历史 marker，不迁移；新的 attempt 才记录实际部署 commit。

## 有源恢复

`assemble_current_guidance.py SEED <原 entrypoint 参数>` 保留原接口。`entrypoint` 和 `generator_src` 必须来自同一已校验 release；`placement_guidance`、`request_guidance` 是 **exact task ID → text** 的直接映射，不能再包一层同名对象。注入提示仍要求原 Flash 独立验证。

`reuse_kimi_overview.py` 只复用实际既有 Kimi 响应及其 manifest、state、routing 和来源绑定。允许原 native review 已剔除的例子构成原顺序子集，不能改 lead、正文、引用、新增例子或删除整段。记录原响应及机械派生 SHA，重排仅重绑结构化 source alias。

既有合法 state 总调用可为 1–12，summary 仍最多 2。当前真实计数不得低于绑定的旧 snapshot，也不得超过上限。复用期间不能新增 Kimi 调用或改变计数，仍须真实、非 cache 的 Flash 来源审核，并保留原概览文字。完整 reader checkpoint 继续按原 source hash、正文和来源引用重放；无法重放不代表可以伪写 verified receipt。

一次性的特定 PR/日期取证补丁不在正式工具中。原 `source_evidence_63002` seed flag 明确拒绝。

`prepare_reader_checkpoint.py` 是原有三参数数据操作，把查源修订写入一个新检查点。用本次 active 源码提供同一组字段限制：

```bash
/root/daily-report/venv/bin/python -I -B /root/daily-report/deploy/prepare_reader_checkpoint.py \
  SOURCE_CHECKPOINT NEW_CHECKPOINT CORRECTIONS_JSON \
  --generator-src /root/daily-report/releases/git-<commit>/generator/src
```

只对指定卡片的旧正文回执失效，保留其他卡片和可复用的位置证据，再交原 reader 真正审核。它不生成 verified 回执，不改原目录、预算或筛选范围。

## CPU 校验

```bash
python -m pytest tests/test_daily_report_deployment.py \
  tests/test_daily_report_guidance.py tests/test_kimi_overview_checkpoint.py
```

测试使用临时 Git 仓库与明确标注的 mock native packet，不引用工作区历史运行数据，也不调用远端模型。uid/gid、原子激活及原锁的 Linux 测试应在 Linux 上执行。
