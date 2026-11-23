# 服务器部署与研究记忆

本版用于课题组内部查询。API 监听服务器的 `127.0.0.1:8765`，通过已授权的 SSH 或私有 Coder 入口访问。设置 `RESEARCH_WEB_DIR` 后由同一个服务提供查询网页，浏览器的页面、接口和报告使用相同来源。

## 运行结构

```mermaid
flowchart TD
    Browser[组内浏览器] --> Access[SSH 隧道或私有 Coder 入口]
    Access --> API[FastAPI 页面与查询接口]
    API --> DB[持久卷 SQLite 任务与报告]
    DB --> Worker[单任务处理线程]
    Worker --> Sources[arXiv 与 GitHub]
    Worker --> Model[已配置的模型服务]
    Worker --> Render[HTML 与中文 PDF]
    Render --> DB
```

HTTP 请求只负责校验与入队，任务写入数据库后才返回任务 ID。工作线程按顺序领取任务，生成完整报告后在同一个事务中保存 JSON、HTML、PDF 和完成状态。数据库启用 WAL，程序使用参数绑定执行查询。数据目录有进程锁，第二个 API 实例会明确启动失败，防止多实例同时恢复任务。

## 研究记忆

记忆保存为可查看、可删除的组内研究档案。

| 保存内容 | 用途 | 保存边界 |
| --- | --- | --- |
| 查询、状态、时间与执行阶段 | 重启后查看或继续尚未执行的任务 | 默认 30 天，最多 1,000 项 |
| 论文与 PR 摘录、URL、时间和状态 | 追溯生成报告时实际看到的材料 | 随对应报告保存 |
| 报告 JSON、HTML、PDF | 下载、核查引用、查看补查与审稿记录 | 随对应任务保存 |
| 模型名称与证据协议版本 | 识别生成来源，决定复用是否有效 | 随对应报告保存 |
| 同日审稿通过报告的一小时缓存 | 减少重复检索和模型调用 | 有来源请求失败或审稿未通过时重新检索 |

Research Gap 始终保留“待验证假设”及其来源。新查询从公开来源重新取材或明确复用带时间的报告。当前组内历史为共享数据，访问权限继承 SSH 或 Coder 的授权范围。删除任务会同时移除该任务的报告及重试键，提交频率计数保留到一小时窗口结束，防止通过删除绕过限额。

被中断的运行任务标为失败并提示重新提交。这样可以由查询者决定是否再次调用模型。已排队任务、已完成报告和历史记录保留。备份包含创建时的历史快照，删除任务后已有备份仍受备份保留策略管理。

## 安装

需要 Python 3.11–3.13、持久目录和中文 TrueType 字体。服务使用单个 Uvicorn worker，查询 API 只安装 `.[api]`，日报相关可选依赖按实际用途另行安装。

本次 Coder 环境为 ARM64 openEuler，`/root` 是持久卷，系统由 Coder agent 管理。采用以下目录布局。

```text
/root/research-query/
    releases/             固定版本的后端源码
    current               指向当前后端版本的软链接
    venv/                 独立 Python 环境
    config/service.json   服务配置与模型凭据，权限 0600
    config/supervisord.conf
    data/research.sqlite3 SQLite 数据库与 WAL
    web/                  固定版本的前端构建
    fonts/                中文字体及其许可
    logs/                 有容量限制的日志
    run/                  Supervisor 本地管理 socket 与进程状态
    backups/              在线一致性备份
```

创建虚拟环境后安装依赖。以下命令在服务器上运行。

```bash
python3 -m venv /root/research-query/venv
/root/research-query/venv/bin/python -m pip install \
    "/root/research-query/current[api]" supervisor==4.3.0
```

openEuler 可以安装 `wqy-zenhei-fonts`。将字体及许可保留在持久目录，并设置 `TOPIC_PDF_FONT` 指向持久字体文件。组内同源部署时，用 `VITE_BASE_PATH=/` 构建前端，`VITE_RESEARCH_API_BASE` 留空，上传 `dist` 的实际内容到 `web`。启动后检查首页和首页引用的 JS、CSS 都可以访问。

在私有 `service.json` 中配置下列字符串。模型密钥通过受保护的部署通道写入此文件，文件归服务账号所有，权限为 0600。

| 设置 | 组内实例的取值 |
| --- | --- |
| `RESEARCH_DATA_DIR` | `/root/research-query/data` |
| `RESEARCH_WEB_DIR` | 前端构建所在的绝对目录 |
| `RESEARCH_MODEL_BACKEND` | `opencode-go` |
| `OPENCODE_GO_API_KEY` | 已授权的模型凭据 |
| `GITHUB_TOKEN` | 用于公开仓库检索的凭据 |
| `TOPIC_PDF_FONT` | `/root/research-query/fonts/wqy-zenhei.ttc` |

启动脚本清理继承的环境，只传入允许的服务配置。应用以 `researchquery` 用户运行，其目录权限仅允许读取代码、字体与配置，并写入数据目录。Supervisor 管理 socket 只有管理员可访问，日志轮转为每文件 5 MiB、保留 3 份。

把 `deploy/research/supervisord.conf` 安装为 `config/supervisord.conf`，然后运行。

```bash
bash /root/research-query/current/scripts/start_research_service.sh
/root/research-query/venv/bin/supervisorctl \
    -c /root/research-query/config/supervisord.conf status
curl --fail http://127.0.0.1:8765/readyz
```

## 访问与安全

在已有 SSH 权限的电脑运行以下命令，把主机别名换成已配置的服务器。

```bash
ssh -N -L 127.0.0.1:18765:127.0.0.1:8765 your-coder-host
```

浏览器访问 `http://127.0.0.1:18765/#/research`。通信通过 SSH 加密。服务端的 HTTP 端口仅绑定回环地址。也可使用 Coder 私有端口入口，但需要实测该部署的代理地址和授权范围。跨域来源设置只控制浏览器读取响应，直接 API 访问由 SSH、Coder 或网关的访问控制承担。

查询接口限制请求大小、任务积压和创建频率。来源和模型返回内容作为不可信材料处理，HTML 转义并通过沙箱预览。报告使用独立 CSP，日志保留任务 ID、失败类型和运行状态。

## 公开网站的独立实例

公开查询部署在 `/root/research-query-public`，API 监听 `127.0.0.1:8766`。配置增加 `"RESEARCH_PUBLIC_MODE": "1"`，并将 `RESEARCH_DATA_DIR` 显式设为该目录下的独立数据路径，例如 `/root/research-query-public/live-data`。首次启动在该目录新建数据库。程序在数据库记录内部或公开用途，公开实例拒绝已有未标记或内部数据库，内部实例也拒绝打开公开数据库。

使用 `deploy/research/public-supervisord.conf` 作为公开目录中的 `config/supervisord.conf`。API 以 `researchquerypublic` 运行，模型配置保存于 `config/service.json`，权限为 0600。`current` 指向固定版本，`venv` 保存公开实例依赖，代码、解释器和字体应允许 API 账号读取。启动脚本读取配置中的数据路径，校验它位于公开目录的专用子目录内，再设置数据目录的账号和权限。

公开 HTTPS 入口由独立的 `research-public-tunnel` 进程连接。将经过校验的 cloudflared 2026.11.1 安装在 `bin/cloudflared-2026.11.1`，赋予执行权限。该进程以 `researchquerytunnel` 运行，使用独立的 0700 `tunnel-home`，通过清理后的环境连接 `http://127.0.0.1:8766`。API 和隧道由同一份公开 Supervisor 配置管理，管理 socket 仅 root 可访问，日志按每文件 5 MiB、保留 3 份轮转。

准备好源码、依赖、字体和配置后，在服务器运行。

```bash
bash /root/research-query-public/current/scripts/start_public_research_service.sh
/root/research-query-public/venv/bin/supervisorctl \
    -c /root/research-query-public/config/supervisord.conf status
curl --fail http://127.0.0.1:8766/readyz
grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' \
    /root/research-query-public/logs/tunnel.err.log | tail -n 1
```

日志中的 HTTPS 地址是公开实例的临时入口。将域名根地址写入网站仓库的 Actions 变量 `VITE_RESEARCH_API_BASE`，设置 `RESEARCH_ALLOWED_ORIGINS` 为网站实际的 HTTPS 源，再重建发布网站。先检查临时地址的 `/readyz` 和带网站 Origin 的 OPTIONS 预检，再验收提交、轮询和下载。Quick Tunnel 重启后可能分配新域名，需要重新核对地址、更新该变量并重新构建 Pages。固定入口可后续接入团队管理的网关或命名 Tunnel。

### 切换固定地址

在管理 `sage.org.ai` 的 Cloudflare 账号中创建专用命名 Tunnel，将选定的固定主机名（例如 `research-api.sage.org.ai`）配置为转发到 `http://127.0.0.1:8766`。通过受保护的部署通道把该 Tunnel 的连接令牌写入 `/root/research-query-public/config/cloudflared-token`，文件归 `researchquerytunnel` 所有，权限为 0600。连接令牌只放在服务器配置文件中。

把包含 `deploy/research/public-named-supervisord.conf` 的固定源码版本安装到公开实例，确认 `current` 指向该版本后执行。

```bash
bash /root/research-query-public/current/scripts/enable_named_research_tunnel.sh
```

脚本检查令牌、配置权限以及已有 Supervisor 配置的一致性，原子安装增加固定隧道的配置，并只更新 `research-public-fixed-tunnel`。固定隧道通过独立进程连接，日志写入 `fixed-tunnel.out.log` 和 `fixed-tunnel.err.log`，沿用每文件 5 MiB、保留 3 份的轮转配置。

先验证固定 HTTPS 地址的 `/readyz`、带官网 Origin 的 OPTIONS 预检、查询提交、旧公开任务 UUID 及 HTML/PDF/JSON 下载。验收通过后把 `VITE_RESEARCH_API_BASE` 改成固定根地址，重新运行网站 `Website` 工作流。最后执行以下重启并再次验证健康检查和旧报告下载，确认地址持续可用。

```bash
/root/research-query-public/venv/bin/supervisorctl \
    -c /root/research-query-public/config/supervisord.conf restart research-public-fixed-tunnel
```

Supervisor 会恢复固定隧道进程，命名 Tunnel 的主机名在进程重启后保持一致。工作区重建后仍需由下文的 Coder 启动入口恢复 Supervisor，连接令牌和配置保留在持久目录。

公开实例关闭历史列表、删除和 OpenAPI 文档，每次提交独立生成任务，最多积压 2 项、全局每小时最多 10 项。随机任务链接允许持有者读取对应报告；入口还可以限制单个来源的提交频率。

上线检查应覆盖 `/readyz`、提交与 UUID 轮询、跨域 HTML/PDF/JSON 下载，确认历史列表、删除和文档路由均为 404，并确认旧内部任务 UUID 在公开实例中返回 404。恢复、备份和回退始终针对各自数据目录，两个实例的模型凭据与持久数据分别管理。

## 进程恢复与工作区重建

Supervisor 会恢复崩溃的 API 进程，SSH 断开后服务继续运行。启动脚本可以重复执行。

Coder 容器重建会保留 `/root` 下的源码、依赖、字体、配置和数据库。应将下面一行加入 Coder 模板的启动脚本或 `coder_script`，在工作区启动时恢复服务。

```bash
bash /root/research-query/current/scripts/start_research_service.sh
```

模板启动脚本属于 Coder 控制面的配置。本次已查到持久环境文件在登录 shell 中加载，因此可以提供登录时的恢复入口。是否实现“重建后首次登录之前自动恢复”，需以模板启动入口的实际配置和重建测试为准。

## 备份与升级

使用 SQLite 在线备份接口取得一致快照，命令执行完成后会校验备份完整性。

```bash
/root/research-query/venv/bin/python \
    /root/research-query/current/scripts/backup_research.py \
    --data-dir /root/research-query/data \
    --output-dir /root/research-query/backups
```

升级前先备份，在 `releases` 下安装新版本并完成依赖检查，再切换 `current`，通过 Supervisor 重启，最后检查 `readyz`、提交查询、下载和历史。只有当前 schema 版本兼容时才直接回退代码，涉及 schema 变化时同时按对应备份恢复。当前 schema 版本为 1。

参考 [Coder 端口访问](https://coder.com/docs/user-guides/workspace-access/port-forwarding)、[Supervisor 配置](https://supervisord.org/configuration.html)和 [SQLite 在线备份](https://www.sqlite.org/backup.html)。
