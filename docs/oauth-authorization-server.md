# CampusRelay OAuth 授权中心开发文档

CampusRelay Server 自带 OAuth 2.1 + OpenID Connect 授权服务器。第三方应用（学校自建系统、小程序、桌面客户端等）不需要接入 GitHub 之类的第三方身份提供方，直接把用户带到 CR 的同意页，用 CR 账号完成授权。

设计取舍与权限模型的完整说明见仓库外的设计文档 `campusrelay-oauth-design.md`；本文档是面向接入方和维护者的实现说明。

## 1. 角色与权限边界

- **授权方**：本服务（`OAUTH_ISSUER`，默认 `https://cr.orlyn.top`）。
- **资源拥有者**：CR 用户。同意页复用现有 Cookie 会话识别身份，不新增第二套登录。
- **客户端**：在 `/oauth/clients` 登记过的应用。三种类型：
  - `confidential`：有后端，能安全保存 `client_secret`；可用授权码流程与服务端 `client_credentials`。
  - `first_party`：CR 自家的前端（如管理端），无 secret，强制 PKCE。
  - `public`：第三方纯前端应用，无 secret，强制 PKCE。
- **scope 上限**来自用户在该校的角色（`owner` / `admin` / `teacher` / `student`），平台管理员另有独立上限。用户能申请到的权限永远不超过自己的角色。

## 2. 授权码 + PKCE 流程

```text
应用                    浏览器                   CR 授权中心
 |  302 /oauth/authorize  |                          |
 |----------------------->|------------------------->|
 |                        |                          | 校验 client / redirect_uri / scope
 |                        |  同意页（已有会话直接放行） |
 |                        |<-------------------------|
 |                        |  POST decision=allow      |
 |                        |------------------------->| 写入 code（60s，一次性）
 |  302 redirect_uri?code=...&state=...             |
 |<-----------------------|<-------------------------|
 |  POST /oauth/token（code + code_verifier + Basic secret）
 |------------------------------------------------->| 校验 PKCE、核销 code
 |  access_token / refresh_token / id_token         |
 |<-------------------------------------------------|
```

要点：

1. `state` 必填，长度 ≥ 8；同意页的 CSRF 令牌与 `session_id + client_id + state` 绑定，换 state 即失效。
2. `redirect_uri` 必须与登记值逐字符相等，否则直接返回 400 HTML，**不做任何重定向**（防开放重定向钓鱼）。
3. `code_challenge_method` 只接受 `S256`；`public` / `first_party` 不给 challenge 就报 `invalid_request`。
4. 授权码 60 秒过期、只能核销一次；已用过的码再出现，按泄露处理，清掉该用户在该客户端的未用码。
5. 授权码与刷新令牌都只存 `sha256`，数据库泄露也拿不到可用凭据。

## 3. 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/oauth/authorize` | 同意页；无会话时 302 到 `OAUTH_LOGIN_URL?next=...`，`prompt=none` 时回 `login_required` |
| POST | `/oauth/authorize/decision` | 表单提交 `decision=allow/deny` + `csrf` |
| POST | `/oauth/token` | `authorization_code` / `refresh_token` / `client_credentials` |
| POST | `/oauth/introspect` | 查询 token 是否有效（需要客户端凭据） |
| POST | `/oauth/revoke` | 撤销 access 或 refresh token |
| GET | `/oauth/userinfo` | 需要 `profile.read` |
| GET | `/oauth/jwks.json` | 公钥集；HS256 模式返回空数组 |
| GET | `/.well-known/openid-configuration` | OIDC 发现文档 |
| GET | `/.well-known/oauth-authorization-server` | RFC 8414 元数据（内容同上） |
| POST | `/oauth/domain-token` | 取域名归属校验 token（服务器管理员） |
| GET/POST | `/oauth/clients` | 列出 / 新建客户端 |
| PATCH/DELETE | `/oauth/clients/{client_id}` | 修改 / 吊销客户端 |
| GET/POST | `/oauth/end_session` | RP 发起的单点登出：清会话 + 撤销该客户端的登录链 |
| POST | `/oauth/register` | 动态客户端注册（RFC 7591 的受限实现） |
| POST | `/oauth/clients/{client_id}/rotate-secret` | 轮换 secret，旧值保留 24 小时 |

`/oauth/token` 支持 `client_secret_basic` 与 `client_secret_post` 两种客户端认证方式，错误按 RFC 6749 §5.2 返回 `{error, error_description}`，并带 `Cache-Control: no-store`。

## 4. scope 与角色映射

| scope | 含义 | owner | admin | teacher | student | 平台管理员 |
| --- | --- | :-: | :-: | :-: | :-: | :-: |
| `profile.read` | 读取本人资料 | ✅ | ✅ | ✅ | ✅ | ✅ |
| `school.read` | 读取学校基本信息 | ✅ | ✅ | ✅ | ✅ | ✅ |
| `school.members.read` | 读取学校成员 | ✅ | ✅ |  |  | ✅ |
| `classroom.read` | 读取班级 | ✅ | ✅ | ✅ | ✅ | ✅ |
| `classroom.write` | 修改班级 | ✅ | ✅ |  |  |  |
| `device.read` | 读取设备 | ✅ | ✅ |  |  | ✅ |
| `device.command` | 下发设备指令 | ✅ |  |  |  |  |
| `message.send` | 发送通知 | ✅ | ✅ | ✅ |  |  |
| `audit.read` | 读取审计日志 | ✅ |  |  |  | ✅ |
| `openid` | OIDC 身份（返回 id_token） | ✅ | ✅ | ✅ | ✅ | ✅ |

- 申请了角色没有的 scope：同意页会提示「本次不会授予」，签发时再按当前权限裁剪一次；如果一条都不剩，直接拒绝并回 `access_denied`。
- `client_credentials` 只允许 `school.read`，用于没有用户上下文的服务端健康检查式调用。

## 5. OIDC

- 申请 scope 含 `openid` 时，`/oauth/token` 额外返回 `id_token`。`nonce` 随授权请求写入授权码记录，签发时原样回填。
- `id_token` 的 `sub` 是 CR 用户 ID 的字符串形式，`aud` 是 `client_id`，另带 `school_id`、`role`、`username`。
- 签名算法由环境决定：配置 `OAUTH_RSA_PRIVATE_KEY_PATH` 用长期私钥；没配时启动阶段自动生成临时 RSA 密钥（0600，进程退出即失效），`kid` 为公钥模数的 sha256 前缀，`/oauth/jwks.json` 始终可用。只有显式 `OAUTH_SIGNING_ALG=HS256` 才退回对称签名，此时 JWKS 为空数组、只能走 introspection。
- 已实现 `end_session_endpoint`：`GET/POST /oauth/end_session`，支持 `client_id`、`post_logout_redirect_uri`（必须等于登记的回调地址）与 `state`；会撤销 CR 浏览器会话，并撤销该用户在该客户端下的登录链。
- 已实现动态客户端注册：`POST /oauth/register` 接受 RFC 7591 风格的 JSON，匿名只能注册 `public`（强制 PKCE + 域名归属校验，scope 限 5 项），`confidential` 仍需平台管理员登记并发放 secret。

## 6. 令牌生命周期

| 凭据 | 有效期 | 备注 |
| --- | --- | --- |
| 授权码 | 60 秒 | 一次性 |
| access token | 15 分钟 | JWT，含 `jti` 与 `sid` |
| refresh token | 30 天 | 每次刷新轮换 |
| consent 记录 | 180 天 | 期内同 scope 静默放行 |
| 旧 client_secret | 轮换后 24 小时 | 宽限期便于平滑替换 |

- 刷新令牌被重放：撤销整条登录链（`family_id`），并把 `sid:<family>` 写入撤销表，使该链上未过期的 access token 立即失效。
- 撤销、用户被停用、客户端被吊销、成员被移除或学校被停用，都会让对应 token 在下次校验时失效。
- 启动时与每小时清理会删除过期的授权码、撤销记录与刷新令牌（挂在原有 `message_retention_loop` 上，不新增进程）。

## 7. 客户端登记

```bash
# 1) 取域名校验 token（服务器管理员）
curl -s -b cookies.txt -X POST https://cr.orlyn.top/oauth/domain-token \
  -H 'Content-Type: application/json' -d '{"domain":"app.example.com"}'
# 2) 把返回的 token 写到 https://app.example.com/.well-known/campusrelay-oauth-verify.txt
# 3) 登记客户端
curl -s -b cookies.txt -X POST https://cr.orlyn.top/oauth/clients \
  -H 'Content-Type: application/json' -d '{
    "name": "校园应用",
    "client_type": "confidential",
    "redirect_uris": ["https://app.example.com/callback"],
    "allowed_scopes": ["profile.read", "school.read", "classroom.read"]
  }'
```

- 响应里的 `client_secret` 只出现这一次；丢失只能走 `rotate-secret`。
- 同一域名的多个回调地址共用一个校验 token；改回调地址需要重新校验。
- `skip_domain_check` 只有最高管理员能用，且会写审计。

## 8. 接入方对接示例

```bash
# 换 token
curl -s -u "$CLIENT_ID:$CLIENT_SECRET" -X POST https://cr.orlyn.top/oauth/token \
  -d grant_type=authorization_code -d code=$CODE \
  -d redirect_uri=https://app.example.com/callback -d code_verifier=$VERIFIER

# 取用户信息
curl -s -H "Authorization: Bearer $ACCESS_TOKEN" https://cr.orlyn.top/oauth/userinfo
```

业务接口逐步支持「Cookie 或 Bearer」双鉴权：新增接口用 `Depends(require_oauth_scope("..."))` 声明所需 scope，老接口保持 Cookie 语义不变。

## 9. 测试

```bash
DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/campusrelay_test \
  python -m pytest tests/test_oauth.py -q
```

`tests/test_oauth.py` 覆盖：发现文档与 JWKS（含未配私钥时自动密钥）、客户端登记权限、secret 轮换宽限、授权码 + PKCE 全流程、授权码重放、PKCE 校验失败、未登记回调不重定向、scope 按角色裁剪、无会话跳登录、`prompt=none`、已授权静默放行、刷新轮换与重放撤销整链、revoke / introspect、缺 scope 403、错误 secret、public 客户端强制 PKCE、OIDC id_token 与 nonce、单点登出撤销会话与令牌、登出回调地址校验、动态注册（匿名 public / 越权 scope / 未验证域名 / 机密需管理员）。

## 10. 安全清单

- 回调地址逐字符比对，失败即就地报错，绝不重定向。
- 同意页 CSRF 令牌与 `session_id + client_id + state` 绑定。
- 授权码、refresh token、client secret 只存哈希。
- 客户端登记、密钥轮换、授权、签发、刷新、撤销全部写审计（`category = oauth`）。
- access token 校验时复核用户状态、客户端状态、学校状态与成员角色，降权立即生效。
- 签名私钥放在 `/etc/campus-relay/oauth-private.pem`（`root:user 640`），不随代码分发；`OAUTH_TOKEN_SECRET` 仅在使用 HS256 时需要，与数据库密码同级保管。
- 登出会把 CR 会话和该客户端的登录链一起撤销；动态注册对匿名应用强制域名归属校验，避免任何人冒充回调地址。
