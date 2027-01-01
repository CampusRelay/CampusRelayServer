# CampusRelay Server

CampusRelay 后端服务，基于 **FastAPI + SQLAlchemy + Alembic + PostgreSQL**。

## 当前功能

- FastAPI 应用入口：`app.main:app`；健康检查 `GET /health`、数据库检查 `GET /health/database`
- 账号登录、14 天服务端会话、多校切换：`/auth/*`；最高管理员、服务器管理员可进入任一启用学校的学校工作台
- 三级管理员（最高管理员、服务器管理员、学校管理员）及学校普通成员（教师、学生）
- 学校管理、学校注册申请审核、学校注册码（`schools.code`）与教师注册
- 班级、成员、入班申请、班级创建申请与审核
- 一次性设备安装码 + `device_secret` 设备认证；设备配置、绑定、消息、诊断、WebSocket
- 消息中心：普通/重要/紧急通知，送达回执与客户端确认；超过 45 天的消息记录自动清理
- 设备在线状态：WebSocket 连接状态、`last_seen_at`、`ping`/`pong` 心跳（设备列表返回 `online`）
- 操作审计日志（`/api/audit-logs`）、设备诊断日志（`/school/device-diagnostics`）
- 插件体系：平台登记插件、学校签发绑定码、插件换取绑定令牌并心跳保活（`/plugins*`、`/school/plugins*`）
- 平台账号管理与学校成员管理
- Alembic 数据库迁移；GitHub Actions 使用 PostgreSQL 16 执行自动化测试

```text
生产管理端  https://cr.orlyn.top
下载中心    https://download.orlyn.top（自动同步最新客户端 Release）
文档中心    https://docs.orlyn.top
```

当前发布版本：**v1.2.2**。下载站和文档中心的部署 workflow 也维护在本仓库的 `.github/workflows/`。

## 管理员与注册规则

- **最高管理员**：拥有服务器管理员和学校管理员的全部权限，负责添加、移除服务器管理员；最多只能有一个处于启用状态的最高管理员。
- **服务器管理员**：拥有学校管理员在全部学校的权限，可以审核学校注册申请、操作所有学校，但不能新增或移除服务器管理员。
- **学校管理员**：只管理本校教师、班级、设备、消息和成员。
- **学校注册**：`POST /auth/school-register` 提交申请，经服务器管理员审核通过后才创建学校、管理员账号并授予学校管理员身份；拒绝不会创建账号或学校。
- **学校注册码**：每所学校的 `schools.code` 是唯一的学校注册码，不再另设独立邀请码。教师注册只填写 `school_code` 定位学校，不再填写学校名称。
- 空库首次运行 `python -m app.create_admin` 会创建最高管理员；已存在最高管理员后，该脚本创建的是服务器管理员。

## 设备接入安全

- 旧的公开学校列表与“学校密码”/序列号接入方式已移除；`GET /devices/schools` 和旧 setup_token 不再可用。
- 学校管理员及有效学校成员可通过 `POST /school/devices/enrollment-codes` 生成一次性设备安装码：**6 位字母数字混合**、不区分大小写、网页端大写显示，15 分钟内有效且只能使用一次。
- 客户端通过 `POST /devices/provision` 提交 `{enrollment_code, class_name}` 注册并绑定班级；`device_secret` 仅在注册成功响应中返回，数据库只保存哈希。
- 设备配置、消息、确认、诊断和 WebSocket 统一使用 `Authorization: Bearer <device_secret>` 认证；无效安装码统一返回 400，同一 IP 15 分钟内 5 次失败后锁定 15 分钟（429）。
- 同名班级匹配忽略大小写；一个班级仅允许一台有效绑定设备，更新到原班级是幂等操作，改绑到其他已占用班级返回 409。
- 学校成员可生成安装码，但设备列表、绑定/解绑、删除和诊断仍仅学校管理员可用；设备被删除/停用后客户端会显示重新绑定提示。
- 删除学校前必须先删除全部未删除班级；仅剩软删除班级时，删除学校会清理残留的消息、投递和设备绑定（审计日志保留）。
- 启动及每小时运行的清理任务会处理无 `secret_hash` 的旧匿名未绑定设备。

## 插件体系

第三方服务（文档站、班级工具等）通过「登记 → 签发绑定码 → 换令牌 → 心跳」接入，平台能实时看到哪些学校的哪个插件在线。

**三段流程**

1. **平台登记插件**（服务器管理员）：`POST /plugins`，`slug` 唯一，例如 `docs-site`；`PATCH /plugins/{id}` 改名称、主页或 `active`/`disabled`。
2. **学校签发绑定码**（学校管理员）：`POST /school/plugins/bind-codes` 传 `plugin_id`，返回 **6 位字母数字混合**绑定码，15 分钟有效、只能换一次令牌；同一码被反复使用超过 5 次作废。
3. **插件绑定并保活**：`POST /plugins/bind` 提交 `{code, instance_id, version, classroom_id?}`，换回 `crp_` 开头的令牌；之后每 30 秒 `POST /plugins/heartbeat`。

**绑定即获得客户端身份**

绑定成功的同时会创建（或复用）一条 `devices` 记录：`device_type='plugin'`、`serial_number='plugin:<slug>:<instance 摘要>'`、`enrollment_school_id` 指向该学校，令牌摘要与 `devices.secret_hash` 一致。因此这个令牌既是插件令牌，也是客户端凭证，可以直接调客户端接口：

```bash
curl -H "Authorization: Bearer crp_…" https://cr.orlyn.top/devices/{device_id}/messages
# 也可以连 WebSocket
wss://cr.orlyn.top/devices/{device_id}/ws   # Header: Authorization: Bearer crp_…
```

- `classroom_id` 可选：给了就把实例接到这个班级，插件能像客户端一样收班级消息、确认已读；不给就只是学校级在线实例。
- 一个班级只允许一台有效客户端（`uq_device_one_active_classroom_binding`），班里已有显示设备时返回 409，插件无法抢占。
- 心跳会同步刷新 `devices.last_seen_at`，所以设备列表里同样显示在线；解绑会把这条客户端身份置为 `inactive` 并清空 `secret_hash`，旧令牌对插件接口和客户端接口同时失效（401）。

**设备列表里的插件分组**

`GET /school/devices` 每台设备多了 `kind`（`device` / `plugin`）和 `plugin` 字段（插件 slug、名称、实例、版本、心跳状态、`last_heartbeat_at`）；带 `kind=plugin` 或 `kind=device` 只返回对应分组，方便学校在后台把「显示客户端」和「插件实例」分开看：

```bash
curl -H "Authorization: Bearer <会话令牌>" "https://cr.orlyn.top/school/devices?kind=plugin"
```

插件实例同时有两套在线信号：`online` 表示 WebSocket 是否连着，`plugin.status` 来自心跳，后台按后者判断插件是否失联。

**心跳与在线判定**

- `heartbeat_interval = 30` 秒，`heartbeat_timeout = 90` 秒；`last_heartbeat_at` 超过 90 秒没更新即判定 `offline`，状态在查询时实时计算，不依赖后台任务。
- 绑定、心跳返回同一个 `heartbeat_interval` / `heartbeat_timeout`，插件按响应里的值调整节奏即可，不用写死。
- 三个状态：`online`（90 秒内有心跳）、`offline`（超过 90 秒）、`revoked`（学校解绑）。

**接口一览**

| 接口 | 权限 | 说明 |
| --- | --- | --- |
| `POST /plugins` / `GET /plugins` / `PATCH /plugins/{id}` | 服务器管理员 | 登记、列表（带绑定数/在线数）、改状态 |
| `POST /school/plugins/bind-codes` | 学校管理员 | 签发一次性绑定码 |
| `GET /school/plugins` | 学校管理员 | 本校绑定列表，含 `online` 统计 |
| `POST /school/plugins/bindings/{id}/revoke` | 学校管理员 | 解绑，令牌立即失效 |
| `POST /plugins/bind` | 无需登录，凭绑定码 | 换取令牌（仅返回一次），返回 `device_id` 与可选的 `classroom_id` |
| `POST /plugins/heartbeat` | 绑定令牌 | 上报版本、刷新在线状态 |
| `GET /plugins/me` | 绑定令牌 | 自查绑定信息、学校名、插件信息 |

**安全约定**

- 绑定码只存 HMAC 摘要（带 `JOIN_CODE_PEPPER`）；令牌按 `devices.secret_hash` 的约定存 sha256 摘要（令牌本身是 32 字节随机串），库里没有明文，列表只展示 `crp_AbCd…` 形式的提示串。
- 同一个 `plugin_id + instance_id` 只允许一条有效绑定：重复换令牌返回 409，需先解绑；解绑后同一实例可重新绑定，旧令牌立即 401。
- 凭令牌调用遇到 `403`（插件被停用或绑定被解除）应停止重试并提示重新绑定，不要继续按间隔请求。
- 绑定、解绑、登记、签发绑定码都写审计（分类「插件」），绑定记录里有实例标识与版本号。
- 目前凭证是插件令牌；等 OAuth 客户端（`/oauth/clients` + `client_credentials`）合并后，插件可以改用 OAuth access token，服务端在 `get_plugin_binding` 一处同时认两种令牌即可，不需要改表。

**Python 客户端示例**

```python
import time

import httpx

BASE = "https://cr.orlyn.top"


def bind(code: str, instance_id: str, version: str = "1.0.0") -> str:
    response = httpx.post(
        f"{BASE}/plugins/bind",
        json={"code": code, "instance_id": instance_id, "version": version},
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    return payload["token"], payload["heartbeat_interval"]


def heartbeat_loop(token: str, interval: int, version: str = "1.0.0") -> None:
    while True:
        try:
            response = httpx.post(
                f"{BASE}/plugins/heartbeat",
                json={"version": version},
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            )
        except httpx.HTTPError:
            time.sleep(interval)
            continue
        if response.status_code in (401, 403):
            raise SystemExit("绑定已失效，需要重新绑定：" + response.text)
        if response.ok:
            interval = response.json().get("heartbeat_interval", interval)
        time.sleep(interval)
```

## 技术要求

- Python 3.14
- PostgreSQL 16（推荐；测试 CI 使用 PostgreSQL 16）
- Linux 部署环境可运行 systemd
- 生产服务监听 `127.0.0.1:8101`，由 Nginx 反向代理

## 本地开发（Windows PowerShell）

在仓库根目录执行：

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

设置数据库连接环境变量。数据库必须使用 PostgreSQL + psycopg：

```powershell
$env:DATABASE_URL = "postgresql+psycopg://用户名:密码@127.0.0.1:5432/campusrelay"
```

启动开发服务器：

```powershell
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

访问：

- API 根路径：<http://127.0.0.1:8000/>
- 健康检查：<http://127.0.0.1:8000/health>
- Swagger UI：<http://127.0.0.1:8000/docs>

## 数据库迁移

配置好 `DATABASE_URL` 后：

```powershell
alembic upgrade head
```

查看当前迁移版本：

```powershell
alembic current
```

创建新迁移（模型变更后）：

```powershell
alembic revision --autogenerate -m "describe your change"
alembic upgrade head
```

不要在生产环境使用 `Base.metadata.create_all()` 代替 Alembic 迁移。

## 测试

测试会使用名称固定为 `campusrelay_test` 的专用 PostgreSQL 数据库，并在测试结束时回退迁移、清理测试结构。**不要把生产数据库连接字符串用于测试**。

```powershell
$env:DATABASE_URL = "postgresql+psycopg://postgres:密码@127.0.0.1:5432/campusrelay"
pytest -q
```

GitHub Actions 的 CI 使用临时 PostgreSQL 16 服务，不依赖开发者本机数据库。

### 静态检查

CI 的 `Static checks` job 会跑 Ruff 和 mypy，两者都必须通过才能合并：

```powershell
pip install -r requirements-dev.txt
ruff check app tests migrations verify_database.py
mypy
```

配置在 `pyproject.toml`：Ruff 只启用 `E4/E7/E9/F`（真实错误，不含格式类规则），mypy 以 Python 3.14 为目标、只检查 `app/`。

### 依赖锁定

`requirements.txt` 是带范围的上游声明，`requirements.lock` 是实际安装的精确版本，CI 与生产部署都装 lock。改动 `requirements.txt` 后必须重新生成，否则 `Static checks` 会失败：

```powershell
uv pip compile requirements.txt --python-version 3.14 --python-platform x86_64-manylinux_2_28 --no-header --no-annotate -o requirements.lock
```

## 生产部署架构

生产环境与现有网站/监控服务隔离：

| 项目 | 配置 |
|---|---|
| 应用目录 | `/opt/campus-relay` |
| 上传暂存目录 | `/opt/campus-relay/incoming` |
| 版本目录 | `/opt/campus-relay/releases/<commit-sha>` |
| 当前版本软链接 | `/opt/campus-relay/current` |
| 依赖环境 | `/opt/campus-relay/venvs/<requirements.lock 哈希>` |
| 迁移前备份 | `/opt/campus-relay/backups/pre-<sha>-<时间>.dump` |
| 环境变量文件 | `/etc/campus-relay/server.env` |
| systemd 服务 | `campusrelay-api.service` |
| Uvicorn 监听 | `127.0.0.1:8101` |
| 健康检查 | `http://127.0.0.1:8101/health` |
| 公网入口 | `https://cr.orlyn.top`（CI 部署后会额外验证一次） |
| Web 发布目录 | `/opt/campus-relay/frontend/releases/<web-sha>`（保留最近数个版本） |
| Web 当前版本 | `/opt/campus-relay/frontend/dist`（原子切换的软链接） |
| Web 手动发布 | GitHub Actions 的 `Deploy Website` 工作流 |

部署通过 GitHub Actions、`cloudflared access ssh` 和 `rsync` 传输文件。SSH 主机沿用 `ssh.orlyn.top`，不会要求 Cloudflare Service Token。

登录、教师注册、学校注册接入 Cloudflare Turnstile（托管模式，主机名 `cr.orlyn.top`）。服务端密钥保存在 GitHub Actions Secret `TURNSTILE_SECRET_KEY`，部署时写入新版本的 `.env`（权限 600），不会进入 Git；未配置该变量时后端跳过校验（仅用于本地测试）。

Web 管理端与后端分开发布：在 Actions 中手动运行 `Deploy Website`，工作流会拉取 CampusRelayWeb 最新 `main`、构建并打包，再执行 `deploy/activate-web.sh`
把产物发布到带提交号的新目录，验证 Nginx 本机和公网入口后切换 `/opt/campus-relay/frontend/dist`；任何一步失败都会自动恢复上一个版本。无需改动 Nginx 或 Cloudflare 配置。

### 首次服务器准备

先确认服务器已经安装 Python 3、venv、rsync、curl、PostgreSQL，并且 `user` 账户能够通过原有 Cloudflare SSH 方式登录。不要在未确认 PostgreSQL 状态前重复安装或覆盖配置。

把仓库文件传到服务器后，在仓库根目录执行一次：

```bash
sudo bash deploy/server-setup.sh
```

该脚本只创建 CampusRelay 独立目录、安装独立 systemd unit，并为 `user` 配置仅限 CampusRelay 服务 restart/stop/is-active 的免密码 sudo 权限；不会修改现有 Nginx 站点、Cloudflare Tunnel、8000 端口服务或 `/var/www/filehub`。

创建生产环境文件：

```bash
sudo install -d -m 750 -o root -g user /etc/campus-relay
sudo install -m 640 -o root -g user /dev/null /etc/campus-relay/server.env
sudo nano /etc/campus-relay/server.env
```

文件内容示例（请替换为真实数据库账号和密码，不要提交到 Git）：

```dotenv
DATABASE_URL=postgresql+psycopg://campusrelay_app:替换密码@127.0.0.1:5432/campusrelay
```

生产数据库和数据库角色需要单独创建。完成后确认 `user` 可读该文件：

```bash
sudo -u user test -r /etc/campus-relay/server.env && echo "env readable"
```

### 手动部署/验证

从 GitHub Actions 上传仓库内容到：

```text
user@ssh.orlyn.top:/opt/campus-relay/incoming/
```

rsync 时至少排除：

```text
.git/
.github/
.venv/
.pytest_cache/
.env
.env.*
```

随后通过原来的 SSH ProxyCommand 执行：

```bash
bash /opt/campus-relay/incoming/deploy/activate.sh <完整的40位Git提交SHA>
```

部署脚本会：

1. 验证提交 SHA 和上传目录结构；
2. 将代码复制到独立 release 目录；
3. 按 `requirements.lock` 的内容哈希复用依赖环境，缺失时才创建并安装；
4. 从 `/etc/campus-relay/server.env` 读取生产环境变量；
5. 用 `pg_dump` 把数据库备份到 `BACKUP_DIR`（保留最近 `KEEP_BACKUPS=10` 份；找不到 `pg_dump` 时告警跳过，备份失败则中止部署）；
6. 执行 `alembic upgrade head`；
7. 原子切换 `current` 软链接并重启 `campusrelay-api.service`；
8. 轮询本机 `/health`；失败时恢复上一个版本并重启服务；
9. 成功后清理旧版本与旧依赖环境（保留当前、上一个，以及最近 `KEEP_RELEASES=5` 个版本和 `KEEP_VENVS=3` 个未被引用的环境）。

部署 job 结束后还会从 CI 侧请求一次 `https://cr.orlyn.top/health` 和 `/health/database`，覆盖隧道与反向代理这一层——本机健康检查通过但公网入口不可用时，这次部署会被标记为失败。

数据库迁移本身不会自动反向回滚。新增迁移应保持向后兼容；涉及破坏性结构变更时，必须单独设计迁移与回滚方案。

### Nginx

本仓库的部署脚本不会自动改写 Nginx。确认后再为 `cr.orlyn.top` 单独配置 `/api/` 反向代理到 `http://127.0.0.1:8101`。不要修改现有站点配置来复用旧服务目录。

## 安全约定

- `.env`、生产数据库密码和 SSH 私钥不得提交到仓库。
- SSH 私钥只放在 GitHub Actions Repository Secret `SSH_PRIVATE_KEY`。
- 部署环境变量只保存在服务器 `/etc/campus-relay/server.env`。
- 部署目标是 `/opt/campus-relay`，不触碰旧站点 `/var/www/filehub`。
- 服务仅绑定 `127.0.0.1:8101`，不直接暴露公网端口。

## 更新日志发布约定

网页端更新日志页（`https://cr.orlyn.top/changelog`）会自动汇总 CampusRelayClient、CampusRelayServer、CampusRelayWeb 三个仓库的 GitHub Releases。

- 每次功能或修复上线后，都必须为对应仓库创建或更新 GitHub Release，不能只发客户端。
- 后端、网页端也使用各自的 `vX.Y.Z` 标签，标题分别写「CampusRelay 后端 vX.Y.Z」「CampusRelay 网页端 vX.Y.Z」。
- Release Notes 写用户能理解的变更；已发布版本可编辑 Notes，网页端会自动读取。
- 示例：`gh release create vX.Y.Z -R CampusRelay/CampusRelayServer --target main --title "CampusRelay 后端 vX.Y.Z" --notes-file notes.md`。
