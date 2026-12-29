<div align="center">

# Aria2Deck

**基于 aria2 的多用户下载管理平台**

一套 Web 界面搞定：添加任务、管理文件、多人协作、分享下载

[![Version](https://img.shields.io/badge/version-2.0.0-1e88e5.svg)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Docker](https://img.shields.io/badge/Docker-ghcr.io-blue?logo=docker)](https://github.com/crmmc/aria2deck/pkgs/container/aria2deck)

</div>

<br>

## 功能亮点

**下载任务** — 支持磁力链接、种子文件、HTTP/HTTPS/FTP。可一次粘贴多个链接批量添加；上传种子时能预览完整文件树，勾选其中一部分下载。任务进度、速度曲线与状态变化通过 WebSocket 实时推送，完成或失败可触发浏览器桌面通知。

**任务历史** — 完整保留完成、失败、取消三种终态，按状态筛选、按名称搜索、支持单条重试与批量清理，并按保留天数自动回收。

**文件管理** — 目录结构浏览、文件名搜索、按时间或大小排序，支持重命名、下载、删除与批量操作。多选文件可打包成 ZIP 或 TAR.ZST 下载（格式与压缩级别由管理员在系统设置里指定），打包进度在「打包记录」抽屉里追踪，随时可取消。

**文件分享** — 生成分享链接，支持密码保护、有效期和下载次数上限，可单条撤销或一键失效全部。公开分享页免登录访问，同样支持目录浏览与逐文件下载。

**存储管理** — 管理员视角按内容哈希查看全部存储对象：大小、引用数、磁盘状态、引用用户，可清除无人引用的内容。

**未登记文件** — 扫描下载目录里磁盘上有、库里没登记的对象（升级丢数据、异常中断留下的残留），列出来交管理员决策：加入入库队列，由管理员挑合适时机开始校验入库，下次下载同内容时直接复用；或直接删除腾出空间。队列在后台逐条处理、可随时停止，处理中的条目也能看到当前进度。

**多用户隔离** — 每用户独立的任务列表、文件空间和存储配额，管理员可创建账号、分配配额、调整角色。同一资源被多人下载时自动复用已有内容，不重复占用磁盘和带宽。

**系统设置** — 基础配置、aria2 后端（连通性测试与版本查询）、打包、实时连接、Tracker 列表（支持远程源刷新）、安全与限流（各类接口限流、下载连接数，以及一键作废全部 API Token 与 RPC Secret）。API Token 目前只有 Bearer 认证与全局作废，创建、列出和单条吊销的入口尚未开放，管理员暂时不能自助签发。

**外部客户端** — 内置 aria2 JSON-RPC 兼容端点，可对接 AriaNg、Motrix 等客户端；每用户独立 RPC Secret。

**界面** — 桌面端可折叠侧栏，移动端自动切换为底部导航；`⌘K` / `Ctrl+K` 调出快捷操作面板直接跳转功能与设置项。

<br>

## 界面预览

<table>
  <tr>
    <td align="center"><img src="docs/screenshots/tasks.png" width="400" alt="任务管理"><br><sub>任务管理</sub></td>
    <td align="center"><img src="docs/screenshots/files.png" width="400" alt="文件管理"><br><sub>文件管理</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/screenshots/shares.png" width="400" alt="分享管理"><br><sub>分享管理</sub></td>
    <td align="center"><img src="docs/screenshots/history.png" width="400" alt="任务历史"><br><sub>任务历史</sub></td>
  </tr>
</table>

<br>

## 快速开始

### Docker Compose（推荐，也是唯一的完整部署方式）

先取得程序文件，两种方式任选：

- `git clone https://github.com/crmmc/aria2deck.git` 后进入仓库目录；
- 从 [Releases](https://github.com/crmmc/aria2deck/releases) 下载 `aria2deck-<版本>.tar.gz`，解压后进入 `aria2deck/` 目录。发布包内含 Dockerfile、Compose 文件、`deploy/` 与前后端全部构建输入，首次启动时在本机构建镜像。

然后在仓库目录或解压目录执行：

```bash
export ARIA2DECK_ARIA2_RPC_SECRET="$(openssl rand -hex 32)"
export ARIA2DECK_CREDENTIAL_PEPPER="$(openssl rand -hex 32)"
read -rsp "初始管理员密码（至少 16 个字符）: " ARIA2DECK_INITIAL_ADMIN_PASSWORD
export ARIA2DECK_INITIAL_ADMIN_PASSWORD
printf '\n'
bash deploy/nginx/up.sh
```

git 检出下 `make docker-up` 与 `bash deploy/nginx/up.sh` 完全等价。没有交互终端时必须显式导出 `ARIA2DECK_INITIAL_ADMIN_PASSWORD`，否则脚本拒绝自动生成密码。

浏览器打开 `http://localhost`，使用账号 `admin` 和上面设置的初始密码登录。已有管理员的升级部署可省略 `ARIA2DECK_INITIAL_ADMIN_PASSWORD`。

以上两个 secret 中，`ARIA2DECK_ARIA2_RPC_SECRET` 与 `ARIA2DECK_CREDENTIAL_PEPPER` 缺失时 Compose 会直接拒绝启动；`ARIA2DECK_CREDENTIAL_PEPPER` 至少 32 字节，否则后端启动即报配置错误。

### 应用镜像不能脱离 Compose 单独运行

文件正文由 Compose 里的 Nginx 网关代发，应用本身只做下载授权。非调试模式缺少网关配置（`ARIA2DECK_NGINX_LOCATIONS_FILE`，由 Compose 自动注入）时应用在启动阶段直接报中文配置错误并退出，不会进入健康可服务状态。因此单独启动应用镜像、直接访问 8001 或把应用挂在其他反向代理后面都不是受支持的部署方式。

### 统一入口与文件下载（Nginx）

Compose 默认启动 Nginx，由它统一承接前端页面、API、WebSocket、TLS 和文件正文传输。应用只在内部提供 8001 端口，不向宿主机发布。已有临时下载链接和公开分享 URL 不变。

系统设置里的六档下载连接限制同样由 Nginx 执行：修改后应用原子替换网关配置并热重载，不重启容器。没有 Nginx 就没有文件正文与连接限制，所以非调试模式启动时强制要求 `ARIA2DECK_NGINX_LOCATIONS_FILE` 指向网关的下载 location 配置文件，缺失即拒绝启动。

未开启 TLS 时默认发布 `80` 端口。可通过 `ARIA2DECK_HTTP_PORT` 修改，例如：

```bash
export ARIA2DECK_HTTP_PORT=8080
bash deploy/nginx/up.sh
```

开启 TLS 后只发布 `ARIA2DECK_HTTPS_PORT` 指定的 HTTPS 端口，默认 `443`。开关、域名、证书和私钥缺一不可，缺项时启动会失败并列出所有缺失变量：

```bash
export ARIA2DECK_TLS_ENABLED=true
export ARIA2DECK_DOMAIN=download.example.com
export ARIA2DECK_TLS_CERT_FILE=/absolute/path/fullchain.pem
export ARIA2DECK_TLS_KEY_FILE=/absolute/path/privkey.pem
bash deploy/nginx/up.sh
```

证书与私钥使用宿主机绝对路径，以只读方式挂载。网关以 UID/GID 1000 运行，私钥必须 `chown 1000:1000` 且权限为 `0400` 或 `0600`，否则网关启动时以中文错误指出文件不可读；不要放宽为所有用户可读。需要修改 HTTPS 端口时，再设置 `ARIA2DECK_HTTPS_PORT`。TLS 与自定义端口统一通过 `make docker-up` 或 `deploy/nginx/up.sh` 启动，由脚本选择唯一发布端口。

TLS 入口在同一端口同时支持 HTTP/2 与 HTTP/3（QUIC），并通过 `Alt-Svc` 向客户端宣告。默认桥接模式为该端口同时发布 TCP 与 UDP 映射，host 网络模式由 Nginx 直接监听宿主机端口。除在宿主机防火墙放行同一端口的 TCP 与 UDP 之外，不需要其他应用配置；UDP 未放行时客户端自动继续使用 HTTP/2 或 HTTP/1.1。

生产环境使用 host 网络时，启动命令为：

```bash
bash deploy/nginx/up.sh \
  -f docker-compose.yml \
  -f deploy/nginx/host-network.compose.yaml
```

该覆盖文件会同时调整 gateway、应用和 aria2 的网络及回源地址。host 网络下，覆盖文件会为 aria2 注入 `RPC_LISTEN_ALL=false`，启动脚本据此追加 `--rpc-listen-all=false`，使 RPC 6800 仅监听宿主机回环地址。应用继续通过 `http://127.0.0.1:6800/jsonrpc` 提交、查询和控制下载。仍建议使用宿主机防火墙或云安全组限制 6800，作为第二道防线。

gateway 重启后需要联动重启应用，让数据库中的连接限制重新下发：

```bash
bash deploy/nginx/restart.sh
```

host 模式执行时，在上述脚本后追加同样的两个 `-f` 参数。系统设置中的六档下载连接限制由 Nginx 热重载生效，不重启容器。

升级时 aria2 同时保留旧 `/downloads` 挂载，进行中的任务可以继续使用旧会话里保存的绝对路径。

### 进程用户与所有权迁移

应用与网关都以 UID/GID 1000 运行，共享同一 PID 命名空间，应用保存下载连接限制时向同 UID 的 Nginx master 发送 SIGHUP 热重载，不需要 `CAP_KILL`。两个容器都 `cap_drop: ALL`，网关只额外保留 `NET_BIND_SERVICE` 用于监听 80/443。root 只出现在一次性的 `aria2-init`：它把 `data/app`、网关共享配置卷、Nginx 与 aria2 日志目录和下载目录的属主迁移为 1000 后退出，重复执行幂等，不改文件内容。升级前由 root 持有的数据卷因此可以直接沿用；`aria2-init` 未成功退出时网关不会启动。

网关监控日志由 Nginx 直接写入 `data/logs/nginx/current`，每 5 分钟检查一次，超过 10 MiB 轮转为 `current.0` 到 `current.2` 三份。

<br>

## 使用流程

1. 管理员使用配置的初始密码登录，按页面提示修改密码
2. 粘贴下载链接、批量粘贴多行链接，或上传种子文件后勾选要下载的部分
3. 下载完成后在文件页浏览、重命名、打包或直接下载
4. 需要多人使用时，在用户管理创建账号并分配存储配额
5. 需要对外提供文件时，生成分享链接发给对方

<br>

## 账号状态

每个账号任一时刻只处于一种状态，管理员在「用户管理」页可以看见并操作：

| 状态 | 含义 | 登录结果 | 恢复方式 |
|---|---|---|---|
| 正常 | 可正常使用 | 允许 | — |
| 冻结 | 管理员临时停用 | 403「该用户已冻结，详情请联系管理员」 | 管理员点「解冻」 |
| 锁定 | 从旧版迁移或结构升级后等待重置密码 | 403「该用户已锁定，请联系管理员轮换新的密码」 | 管理员点「重置密码」 |

- 冻结、锁定和重置密码都会立即撤销该账号的全部浏览器会话，并让它已有的 API Token 与 RPC Secret 无法继续使用；解冻不会恢复旧会话，需要重新登录。
- 账号下的文件、公开分享和已经在运行的任务不受影响，也不会被自动取消。
- 「重置密码」由系统生成一次性随机密码，**只显示一次**并提供复制。锁定账号重置后自动恢复为正常；冻结账号重置后仍是冻结，需要先解冻才能登录。
- 用户在「编辑用户」里手动填写新密码，效果与「重置密码」相同：旧的密码和会话失效，锁定账号随之解锁，冻结账号保持冻结。
- 管理员不能冻结自己的账号，也不能冻结最后一名仍可用的管理员。

<br>

## 已有数据库的结构升级

当前结构是 6.1（major.minor）。换镜像启动即升级：应用取到实例锁后先读数据库版本，低于程序版本就自动备份并按步骤升级，升级与结构校验完成之前不对外提供服务。

版本分两段：改表结构（表、列、约束、触发器）升 major，只加索引或可重放的数据修正升 minor。只支持从 5.0 起升级。

启动时的行为：

1. 取不到 `<数据库路径>.lock` 实例锁就退出，所以同一份数据不会有两个实例同时改库。
2. 库版本低于 5.0：拒绝启动，并说明"请先用上一发布版本升级到 5.0，或用备份重建"。
3. 库版本高于程序版本：拒绝启动，并打印数据库版本与程序版本。
4. 库版本等于程序版本：只做完整结构校验。
5. 库版本低于程序版本：用 SQLite 备份 API 生成 `<库名>-pre-upgrade-<升级前版本>-<UTC 时间>.db`（同名已存在时自动换名，不覆盖旧备份），然后按顺序执行未执行的步骤，最后做完整结构校验。

每条升级 SQL 都可重复执行（`CREATE INDEX IF NOT EXISTS`、带 `PRAGMA table_info` 守卫的 `ADD COLUMN`），并且结构改动、版本写入与外键检查在同一个事务里提交。任一步骤失败或进程中断后，重启只会重做那一步。

升级失败时启动直接失败，错误信息包含失败的步骤与描述、执行的操作、SQLite 原始错误、升级前备份路径，以及"修复后重新启动会从该步骤继续；或停止应用并用备份恢复"。升级后的结构校验失败会按"缺少 / 多出 / 定义不同"分组列出具体对象（表、索引、触发器的名称与规范化后的期望 DDL 与实际 DDL），而不是只说一句结构不一致。

### 离线升级命令

应用启动会自动完成升级，这条命令留给离线与手工场景：应用无法启动时单独排查，或在容器里预先升好库再起服务。命令执行即真实升级，没有只预览不写入的模式。执行前先停止应用。

Docker Compose 部署：

```bash
docker compose stop app
docker compose run --rm --no-deps app uv run --no-sync python -m aria2deck.infrastructure.sqlite.upgrade
docker compose up -d app
```

非容器部署，在 `backend/v2` 下执行：

```bash
uv run python -m aria2deck.infrastructure.sqlite.upgrade
```

命令读取 `ARIA2DECK_DATABASE_PATH` 定位数据库，取实例锁后走与启动完全相同的升级流程，输出带小版本号（如 `5.0`、`6.1`）。对已经是最新版本的库重复执行只会校验并报告，不会新建备份，也不会重复执行步骤。

### 回滚

停止应用，把升级前的备份文件复制回 `v2.db`，删除（或改名隔离）同目录下旧的 `v2.db-wal` 与 `v2.db-shm`，再用升级前的镜像启动。新结构的库只能配新版本程序运行，旧版本二进制会因为版本高于自身而拒绝启动；备份文件务必保留，不要覆盖或删除唯一一份。

### 升级后结构校验失败怎么办

所有步骤都提交成功但最终结构校验失败时，版本已经写成最新，重启只会重复同一次校验，不再执行步骤。此时升级前的备份仍然可用，但有两点与「步骤中途失败」不同：只删掉冲突对象并不能让校验通过，必须按错误里列出的期望 DDL 重建那些定义不同的对象（例如删掉同名但定义不同的索引再按期望语句重建）；或者停止应用，用升级前的备份覆盖 `v2.db`（同目录 `v2.db-wal`、`v2.db-shm` 一并删除），再用升级前的镜像启动。

<br>

## 技术栈

| 层 | 技术 |
|----|------|
| 后端 | Python 3.12 + FastAPI + SQLAlchemy Core + aiohttp |
| 前端 | React 18 + Vite 6 + TypeScript |
| 数据库 | SQLite |
| 下载引擎 | aria2（JSON-RPC） |
| 打包 | zipfile / tar + zstandard |
| 部署 | Docker + Docker Compose |

<br>

<details>
<summary><strong>环境变量</strong></summary>

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ARIA2DECK_ARIA2_RPC_URL` | aria2 RPC 地址 | `http://127.0.0.1:6800/jsonrpc` |
| `ARIA2DECK_ARIA2_RPC_SECRET` | aria2 RPC 密钥 | - |
| `ARIA2DECK_DATA_DIR` | 数据根目录 | `~/.local/share/aria2deck` |
| `ARIA2DECK_DATABASE_PATH` | 数据库文件路径 | `<数据根目录>/v2.db` |
| `ARIA2DECK_DOWNLOAD_DIR` | 下载文件存放目录 | `<数据根目录>/downloads` |
| `ARIA2DECK_STATIC_DIR` | 前端静态文件目录 | `static` |
| `ARIA2DECK_NGINX_LOCATIONS_FILE` | Nginx 下载 location 配置文件，应用保存下载连接限制时原子替换并热重载；非调试模式必填，Compose 自动注入 | - |
| `ARIA2DECK_BIND_ADDRESS` | Nginx 对外发布地址，host 网络模式下不起作用 | `0.0.0.0` |
| `ARIA2DECK_HTTP_PORT` | 未开启 TLS 时的对外 HTTP 端口 | `80` |
| `ARIA2DECK_TLS_ENABLED` | 是否由 Nginx 提供 HTTPS，只接受 `true` 或 `false` | `false` |
| `ARIA2DECK_HTTPS_PORT` | 开启 TLS 后的对外 HTTPS 端口 | `443` |
| `ARIA2DECK_DOMAIN` | TLS 域名，开启 TLS 时必填 | - |
| `ARIA2DECK_TLS_CERT_FILE` | 宿主机证书绝对路径，开启 TLS 时必填 | - |
| `ARIA2DECK_TLS_KEY_FILE` | 宿主机私钥绝对路径，开启 TLS 时必填 | - |
| `ARIA2DECK_CREDENTIAL_PEPPER` | API Token 与用户 RPC Secret 摘要 pepper，非调试模式必填，至少 32 字节 | - |
| `ARIA2DECK_INITIAL_ADMIN_PASSWORD` | 首次创建管理员时使用，至少 16 个字符 | - |
| `ARIA2DECK_DEBUG` | 调试模式：允许不配凭证密钥与 Nginx 配置、Cookie 关闭 Secure、首次启动不强制初始管理员密码；生产必须保持 `false` | `false` |
| `ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS` | 应用等待后台 worker 与打包写入者停止的预算，只接受有限正数（秒） | `30` |
| `ARIA2DECK_STOP_GRACE_PERIOD` | Compose 停止 app 容器的最终宽限期，由 Compose 插值，应用不读取 | `45s` |
| `ARIA2DECK_RPC_ALLOW_ALL_ORIGINS` | 允许任意来源跨域访问 `/aria2/jsonrpc`（AriaNg、Motrix 等前端部署在其他域名时需要）；RPC 密钥认证仍必需，响应不带 Cookie 凭据 | `false` |
| `ARIA2DECK_CORS_ORIGINS` | 额外允许的 RPC 跨域来源，逗号分隔精确匹配；留空则不附加 CORS 头 | - |

使用 Compose 时，`ARIA2DECK_RPC_ALLOW_ALL_ORIGINS` 与 `ARIA2DECK_CORS_ORIGINS` 是宿主机配置入口，分别映射为容器内的 `ARIA2C_RPC_ALLOW_ALL_ORIGINS` 与 `ARIA2C_RPC_ALLOWED_ORIGINS`。直接运行（不经 Compose）时，在应用环境中设置后两个 `ARIA2C_*` 变量。

容器内还接受 `ARIA2DECK_HOST` 与 `ARIA2DECK_PORT`，分别控制监听地址与端口，默认 `0.0.0.0:8001`。

`ARIA2DECK_STOP_GRACE_PERIOD` 必须大于 `ARIA2DECK_SHUTDOWN_TIMEOUT_SECONDS`，为应用记录 pending worker、保留恢复现场留出时间。提高应用等待预算时必须同步提高 Compose 停止宽限期。应用等待超时只结束收尾等待，Docker 最终强杀仍按崩溃恢复处理。

</details>

<details>
<summary><strong>aria2 连接测试</strong></summary>

系统设置中的连接测试仅管理员可用。管理员可指定任意符合 HTTP(S) URL 规则的 aria2 地址，包括回环和内网地址。默认回环地址 `http://127.0.0.1:6800/jsonrpc` 是正常配置，该能力用于连接已有 aria2，不套用下载来源的公网预检规则。

</details>

<details>
<summary><strong>健康检查</strong></summary>

- `GET /api/health` 与 `GET /api/health/live` 只表示服务进程存活，不检查依赖。
- `GET /api/health/ready` 检查 SQLite、下载目录和同步、监听、打包、删除等后台 worker；容器 health check 使用此端点，任一 worker 异常时返回 503。

</details>

<details>
<summary><strong>数据持久化</strong></summary>

Docker 部署时需要挂载两个目录：

| 容器路径 | 说明 |
|---------|------|
| `/app/backend/data` | 数据库文件（`v2.db`），**必须备份** |
| `/app/backend/downloads` | 下载文件与打包产物 |

同一数据库文件只允许一个后端实例，启动时会获取 `<数据库路径>.lock` 实例锁，重复启动会直接失败。

</details>

<details>
<summary><strong>安全建议</strong></summary>

- 两个 secret 使用强随机值。`ARIA2DECK_CREDENTIAL_PEPPER` 只保护 API Token 与用户 RPC Secret 摘要。
- 轮换 `ARIA2DECK_CREDENTIAL_PEPPER` 后，旧 API Token / RPC Secret 摘要无法再验证。正确做法：
  1. 备份数据库
  2. 配置新的 `ARIA2DECK_CREDENTIAL_PEPPER`（至少 32 字节）。旧 `data/.deploy/credentials.env` 中的 `ARIA2DECK_SHARE_JWT_SECRET` 行会被忽略，可保留也可手工删除
  3. 启动服务后，管理员在「系统设置 → 安全与限流」点击作废全部 API Token / RPC Secret
  4. 通知用户重新启用外部访问以获取新的 RPC Secret
- API Token 的认证链路和全局作废已可用，但没有任何创建入口：不要把 Bearer 认证可用理解为已经能自助创建 Token，完整的自助管理（创建、分页列出、按 ID 吊销）另行立项。
- 默认桥接 Compose 通过 Nginx 在 `0.0.0.0:80` 提供 Web 服务，且不向宿主机发布应用 8001 或 aria2 RPC 6800 端口。「不发布 6800」仅适用于默认桥接网络。host 网络下 aria2 RPC 6800 仅监听宿主机回环地址，仍建议用防火墙限制该端口。仅本机使用时设置 `ARIA2DECK_BIND_ADDRESS=127.0.0.1`。
- 远程访问必须使用提供 TLS 的反向代理；客户端 PBKDF2 结果仍是可重放的密码等价物，不能替代传输加密。
- 定期备份 `data/` 目录。

</details>

<details>
<summary><strong>本地开发</strong></summary>

依赖 `uv`（Python）与 `bun`（前端）：

```bash
make install          # 安装前后端依赖
```

代码位于 `backend/v2`（后端）与 `frontend/v2`（前端），仓库仅保留 V2。

三个终端分别启动：

```bash
# 终端 1：本地 aria2。两边的 RPC secret 必须是同一个值
export ARIA2DECK_ARIA2_RPC_SECRET="$(openssl rand -hex 32)"
make dev-aria2

# 终端 2：后端（调试模式，跳过 secret 强制校验）
export ARIA2DECK_ARIA2_RPC_SECRET="<与终端 1 相同>"
read -rsp "开发管理员密码（至少 16 个字符）: " ARIA2DECK_INITIAL_ADMIN_PASSWORD
export ARIA2DECK_INITIAL_ADMIN_PASSWORD
make dev-back

# 终端 3：前端
make dev-front
```

后端在 `8001` 提供界面与 API（开发模式），`make run` 与 `make dev-back` 默认仅绑定 `127.0.0.1`。确需局域网调试时，显式指定监听地址：

```bash
make dev-back ARIA2DECK_DEV_HOST=0.0.0.0
make run ARIA2DECK_DEV_HOST=0.0.0.0
```

`make dev-front` 起 Vite 开发服务器（`http://localhost:3000`），它会把 `/api` 与 `/ws` 代理到 `8001` 的后端，改前端代码即时热更新；要看构建后的完整界面请访问 `http://localhost:8001`。开发模式不含文件下载：直连 8001 的下载链接只返回授权头，没有文件正文，响应中的 `X-Accel-Redirect` 会暴露内部相对存储路径；系统设置里的下载连接限制也不生效。文件下载验收必须走 Compose 的 Nginx 入口。

本地运行产生的数据默认落在 `~/.local/share/aria2deck`（`v2.db` 与 `downloads/`），需要放在项目内时用 `ARIA2DECK_DATA_DIR` 指定。

常用命令与测试：

```bash
make run                      # 开发模式启动后端（ARIA2DECK_DEBUG=true，不含文件下载验收）
make build                    # 前端改动后重新构建并部署静态文件到后端
make check                    # lint + 类型检查 + 测试
make verify-v2-standalone     # 临时目录重建并以 Compose 完整部署验收，经 Nginx 真实下载非空文件（需要 Docker）
cd backend/v2 && uv run pytest   # 后端测试
cd frontend/v2 && bun run test   # 前端测试
```

</details>

<br>

## 许可协议

[MIT License](LICENSE)
