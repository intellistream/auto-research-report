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

### PR 中文总结与证据修复

在线查询的 PR 作者说明按每条最多 6,000 字符选取，先保留问题与完整机制，再选取带条件的测量结果。选中的表格行必须同时保留本表列头、临近测试配置和相关脚注；预算不足时省略整行，不截断单元格。数字校验识别表头和指标行中的单位、共享单位及等价单位换算，同时保留同一 PR、同一指标的绑定，不能从其他 PR、代码补丁或无单位的裸数字补证。

某个字段未通过数字或完整性检查时，先定向修复数值；仍不可用且时间预算允许时，再尝试不含量化结论的中文总结，说明实际测试、观察和适用边界。两步共用该批次预算，随后仍须经过独立证据审查。来源只描述新增支持时，问题段可以写明确的适配目标，不能推断未说明的历史故障。无法准确引用某组数字时，不把整段替换成“见原 PR”。程序占位句不计入已总结，即使模型审稿误判通过，也会继续要求修订或保留为未完成。

PR 审稿修订最多两轮，仍受整份查询的 220 秒上限约束，只重写被拒绝、尚未处理或新取得的 PR。再次审查只检查改变或尚未通过的内容；正文、分类及整份证据均未变化的既有通过记录会保留，明确的否定意见不能被覆盖。补查重新排序论文时保留既有正文引用的证据。报告 JSON 保留字段修复、分批处理和审稿复用记录，供定位失败原因。

分类字段与正文分开返回时，也会按同一 `sourceId` 恢复已生成的三段正文，再执行相同核验，避免丢弃合法输出后重新生成。审稿意见由服务器标记 PR 或研究假设的范围；假设缺乏证据时删除或修订该假设，不会仅因其引用某条 PR 而撤销该 PR 已通过的正文。

事实审查每次只处理一条 PR，最多同时执行三项，避免批量阅读时混用同一 PR 的不同测试条件。各项独立计时、纠错和失败，报告按原有来源顺序合并，研究假设单独审查。共享调用记录使用锁保护，确保并行调用的状态与实际请求对应，并保持凭据脱敏。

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

查询接口将 JSON 请求限制为 2 KiB，整个请求体读取最多 10 秒，超时返回 408。来源和模型返回内容作为不可信材料处理，HTML 转义并通过沙箱预览。模型调研没有 shell、文件操作或浏览器执行工具，检索只请求固定的公开来源。报告使用独立 CSP，日志保留任务 ID、失败类型和运行状态。

## 公开网站的独立实例

公开查询部署在 `/root/research-query-public`。API、cloudflared 和入口地址发布进程运行在独立的 user、mount 和 network namespace 中，API 仅监听该隔离网络中的 `127.0.0.1:8766`，宿主工作区不再监听公开实例的 8766。配置增加 `"RESEARCH_PUBLIC_MODE": "1"`，并将 `RESEARCH_DATA_DIR` 显式设为该目录下的独立数据路径，例如 `/root/research-query-public/live-data`。首次启动在该目录新建数据库。程序在数据库记录内部或公开用途，公开实例拒绝已有未标记或内部数据库，内部实例也拒绝打开公开数据库。

使用 `deploy/research/public-supervisord.conf` 作为公开目录中的 `config/supervisord.conf`。API 以 `researchquerypublic` 运行，模型配置保存于 `config/service.json`，权限为 0600。`current` 指向固定版本，`venv` 保存公开实例依赖，代码、解释器和字体应允许 API 账号读取。启动脚本读取配置中的数据路径，校验它位于公开目录的专用子目录内，再设置数据目录的账号和权限。

公开 HTTPS 入口由独立的 `research-public-tunnel` 进程连接。将经过校验的 cloudflared 2026.11.1 安装在 `bin/cloudflared-2026.11.1`，赋予执行权限。该进程以 `researchquerytunnel` 运行，使用独立的 0700 `tunnel-home`，通过清理后的环境连接同一隔离网络中的 `http://127.0.0.1:8766`。

openEuler 需先安装 `slirp4netns`、`nftables` 和 `iproute`。启动脚本校验 TUN 设备，根监护进程创建独立 namespace，并通过 slirp 提供出网。namespace 内的过滤规则禁止访问宿主网卡地址、私网、链路本地、保留地址和非回环 IPv6，只允许 slirp 内置 DNS 的 UDP 53 例外，以及公网 Web、Git SSH 443 和隧道 7844 所需 TCP 端口。配置失败会停止启动，不能回退到宿主网络。

私有 mount namespace 中仅挂载运行库、固定公开版本、公开服务配置、证书和字体，并对程序与配置做只读绑定。公开报告数据、三个账号各自的工作目录、受保护的日志和管理目录按需绑定为可写。随后执行 chroot 并重置工作目录，不挂载宿主 `/proc`、其他工作目录、Coder 配置、SSH 根密钥或平台令牌。三个服务分别降为独立账号，清空附加组和 capabilities、设置 no_new_privs，并禁用 core dump。根监护进程及内部 Supervisor 是受信任控制面，不接受公开 HTTP 请求。

外层 Supervisor 仅管理 `research-public-isolated`；内层 `config/inner-supervisord.conf` 管理 API、隧道和地址发布。隔离环境中的 root 映射为宿主非 root 专用账号 `researchquerysandbox`，三个服务再各自降权。外层管理 socket 仅宿主 root 可访问，内层 socket 位于专用 0700 `run/inner`，仅控制账号及宿主 root 可访问。日志按每文件 5 MiB、保留 3 份轮转。

slirp 是受信任的出网代理，保留宿主网络以转发公网流量，但使用另一份独立的只读 chroot，只提供系统运行库、DNS 配置、TUN 和目标网络 namespace 文件，不挂载公开服务配置、模型密钥、发布密钥、数据库或工作区。当前 AppArmor 不允许其内置 mount 流程，启动器通过系统 mount 工具显式构建这份文件隔离，并保留 slirp 的 seccomp 过滤；不放宽平台 AppArmor。slirp 初始化只保留其目标 namespace 所需的网络与管理能力，宿主身份仍为非 root 控制账号。调研输入只能作为文本送入受限检索与生成流程。

### 自动发布当前入口

运行配置仓库启用 GitHub Pages，从 main 根目录发布 JSON。公开入口保存到专用的公开运行配置仓库 `intellistream/auto-research-report-runtime`。该仓库只保存当前 API 地址、更新时间和必要的格式字段。为它创建单独的 SSH 写入 Deploy Key，私钥放在 `config/runtime_publish_key`，GitHub 主机公钥放在 `config/github_known_hosts`。Deploy Key 的写入范围覆盖一个仓库，因此使用独立运行配置仓库。

地址发布进程以 `researchquerypublisher` 运行，工作目录为 `/root/research-query-public/publisher`，权限为 0700。配置 `config/runtime-publisher.json`、私钥和主机公钥文件均归该账号所有、权限为 0600。配置包含以下字段。

```json
{
  "repository": "ssh://git@ssh.github.com:443/intellistream/auto-research-report-runtime.git",
  "branch": "main",
  "file": "research-api.json",
  "work_dir": "/root/research-query-public/publisher/repository",
  "ssh_key": "/root/research-query-public/config/runtime_publish_key",
  "known_hosts": "/root/research-query-public/config/github_known_hosts",
  "log_path": "/root/research-query-public/logs/tunnel/tunnel.err.log"
}
```

发布进程按周期读取隧道日志，只接受固定 cloudflared 版本产生的完整四行启动回执，同一时间戳、固定标题和边框中的独立地址才可成为候选。HTTP 错误、请求 URL、普通日志行和无来源标记的旧候选状态均不能改变官网入口。日志轮转后可回退到此前已验证来源的候选；升级 cloudflared 时应一并验收回执格式。

发布进程先探测新地址的 `/readyz`，确认可用后才提交运行配置。它使用专用 Deploy Key，以普通快进方式推送到运行配置仓库，并等待官网静态 JSON 确认新地址可见。Pages 构建或 CDN 更新期间会继续等待，持续不可见时按受限间隔重新触发发布。隧道日志放在单独的受保护目录，只有发布账号拥有继承的读取 ACL，轮转后的日志仍可读取。API 日志和模型配置由各自原有权限管理。

准备好源码、依赖、字体和配置后，在服务器运行。

```bash
bash /root/research-query-public/current/scripts/start_public_research_service.sh
/root/research-query-public/venv/bin/supervisorctl \
    -c /root/research-query-public/config/supervisord.conf status
/root/research-query-public/venv/bin/supervisorctl \
    -c /root/research-query-public/config/inner-supervisord.conf status
grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' \
    /root/research-query-public/logs/tunnel/tunnel.err.log | tail -n 1
```

官网从固定的运行配置文件发现当前 API 地址。初次接入时将网站 Actions 变量 `VITE_RESEARCH_API_CONFIG_URL` 设为 `https://lab.sage.org.ai/auto-research-report-runtime/research-api.json`，`VITE_RESEARCH_API_BASE` 留空，设置 `RESEARCH_ALLOWED_ORIGINS` 为网站实际的 HTTPS 源，再构建发布网站。之后隧道重启会触发地址发布，网页重新读取配置并连接新入口。任务 UUID 和报告保存在同一公开数据目录，官网中的任务链接继续使用原 UUID。

运行配置提交后，GitHub Pages 发布和 CDN 刷新通常还需要几十秒。网页会在恢复窗口内继续重试。

未来切换固定域名时，先清空 `VITE_RESEARCH_API_CONFIG_URL`，再把 `VITE_RESEARCH_API_BASE` 改成已验收的固定根地址，并重新构建发布网站。

上线时检查新入口 `/readyz` 和带网站 Origin 的 OPTIONS 预检，再验收提交、轮询和下载。随后有计划地重启一次隧道，确认运行配置更新，官网能恢复既有任务并下载原报告。仅重启入口发布进程时，同样应检查配置同步和日志读取。

公开实例关闭历史列表、删除和 OpenAPI 文档，每次提交独立生成任务，最多积压 2 项、全局每小时最多 10 项。带 Origin 的请求只接受明确配置的网站来源，重复或未获准的 Origin 直接返回 403。无 Origin 的机器客户端仍可使用公开接口；来源校验不是登录认证。随机任务链接允许持有者读取对应报告；入口还可以限制单个来源的提交频率。

上线检查应覆盖 `/readyz`、提交与 UUID 轮询、跨域 HTML/PDF/JSON 下载，确认历史列表、删除和文档路由均为 404，并确认旧内部任务 UUID 在公开实例中返回 404。恢复、备份和回退始终针对各自数据目录，两个实例的模型凭据与持久数据分别管理。

## 进程恢复与工作区重建

Supervisor 会恢复崩溃的 API 进程，SSH 断开后服务继续运行。启动脚本可以重复执行。

公开实例的 Supervisor 同时恢复隧道和地址发布进程。其启动失败重试上限为 30 次，发布进程还会周期重试网络或 Git 同步。恢复入口始终读取原来的 `service.json` 和公开 SQLite 数据目录。

Coder 容器重建会保留 `/root` 下的源码、依赖、字体、配置和数据库。应将下面一行加入 Coder 模板的启动脚本或 `coder_script`，在工作区启动时恢复服务。

```bash
bash /root/research-query/current/scripts/start_research_service.sh
bash /root/research-query-public/current/scripts/start_public_research_service.sh
```

当前工作区的 `ttl_ms` 为空，模板默认空闲停止时间为零。登录恢复入口可放在本工作区持久环境文件 `/root/.config/workspace/environment` 中，以 root 身份执行公开启动脚本。Coder 模板当前没有公开服务启动命令，工作区所有者拥有工作区设置权限，模板修改权限由平台管理员管理。若工作区整个停止，需要先启动工作区。首次登录之前的自动恢复需要平台配置该工作区的启动入口并实际重建验收。

公开服务准备完成后，可在服务器以 root 执行下面的幂等追加，安装当前工作区的登录恢复入口。两个环境标记用于阻止 Bash 在加载持久环境时重复调用启动脚本。恢复命令在后台启动，外层非阻塞锁会跳过并行登录产生的重复请求。`--close` 使长期运行的子进程继承不到登录锁。

```bash
recovery_env=/root/.config/workspace/environment
if ! grep -Fxq '# research-query-public service recovery' "$recovery_env"; then
    cat >>"$recovery_env" <<'PUBLIC_RECOVERY'

# research-query-public service recovery
if [ "$(id -u)" = "0" ] && [ "${RESEARCH_PUBLIC_BOOTSTRAP_ACTIVE:-}" != "1" ] && [ -f /root/research-query-public/current/scripts/start_public_research_service.sh ]; then
    RESEARCH_PUBLIC_BOOTSTRAP_ACTIVE=1 RESEARCH_BOOTSTRAP_ACTIVE=1 \
        nohup /usr/bin/flock -n --close /root/research-query-public/run/login-recovery.lock \
        /bin/bash /root/research-query-public/current/scripts/start_public_research_service.sh \
        </dev/null >/dev/null 2>&1 &
fi
PUBLIC_RECOVERY
fi
```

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
