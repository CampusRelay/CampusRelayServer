# 更新清单签名（releases.json → releases.json.sig）

官方客户端即将改为**只信任签名更新清单**。下载站每次部署生成 `download-site/releases.json` 后，会对其**原始字节**签名，并把签名作为独立文件 `download-site/releases.json.sig` 与清单一起发布。

## 签名格式

| 项目 | 值 |
|---|---|
| 被签名数据 | `download-site/releases.json` 文件的原始字节（不重新序列化 JSON） |
| 算法 | RSA-PSS + SHA-256 |
| MGF1 | SHA-256 |
| PSS salt 长度 | 等于 SHA-256 摘要长度（32 字节） |
| 输出 | `download-site/releases.json.sig`，单行 Base64，无换行 |
| 密钥 | 未加密 PEM 私钥（PKCS#8 `BEGIN PRIVATE KEY` 或兼容的 PKCS#1 `BEGIN RSA PRIVATE KEY`），至少 3072 位 |

签名与 .NET 的以下调用兼容（`RSASignaturePadding.Pss` 的默认 salt 长度就是 hash 长度）：

```csharp
RSA.VerifyData(manifestBytes, signatureBytes, HashAlgorithmName.SHA256, RSASignaturePadding.Pss)
```

`releases.json` 的字段与语义不做任何改变；旧客户端继续只读取 `releases.json`，会忽略 `releases.json.sig`。

## 密钥管理

- **私钥只保存在 GitHub Actions Repository Secret `UPDATE_MANIFEST_PRIVATE_KEY`** 和负责人的离线安全位置。不得提交进仓库、写入下载站产物、贴到 issue/日志或发送到聊天工具。
- 生成密钥对（示例；请在受控环境执行，不要把生成的私钥放入仓库）：

  ```bash
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out update-manifest-private.pem
  chmod 600 update-manifest-private.pem
  openssl pkey -in update-manifest-private.pem -pubout -out update-manifest-public.pem
  gh secret set UPDATE_MANIFEST_PRIVATE_KEY -R CampusRelay/CampusRelayServer < update-manifest-private.pem
  ```

- 同一密钥对的**公钥由主代理生成并内置到官方客户端**（客户端只信任内置公钥）。下载站不提供公钥，客户端也不从网络获取。轮换密钥时必须先发布内置新公钥的客户端，再切换 Secret 与签名，否则旧客户端会无法验证新清单。
- 可选：把公钥配置为仓库 Variable `UPDATE_MANIFEST_PUBLIC_KEY`（PEM 内容，可用 `gh variable set UPDATE_MANIFEST_PUBLIC_KEY -R CampusRelay/CampusRelayServer < update-manifest-public.pem`），部署后的 CI 验证步骤会额外用 `openssl` 做密码学验签。**不要求配置**；未配置时只校验签名文件存在、非空、为单行合法 Base64 且长度合理。
- Secret 缺失或为空时，workflow 的 `Sign update manifest` 步骤会明确失败（`UPDATE_MANIFEST_PRIVATE_KEY is not configured; refusing to publish an unsigned releases.json`），不会上传未签名清单；`deploy/activate-download.sh` 也会拒绝缺少、为空或非法 Base64 签名的归档。
- 私钥必须是不带口令的 PEM：CI 无法交互输入口令；带口令的私钥会被拒绝。

## 签名脚本

`scripts/sign-update-manifest.sh` 可本地和 CI 复用：

```bash
# CI 方式：从环境变量读取 PEM
UPDATE_MANIFEST_PRIVATE_KEY="$(cat /secure/path/update-manifest-private.pem)" \
  scripts/sign-update-manifest.sh download-site/releases.json

# 本地方式：从文件读取，显式指定输出
scripts/sign-update-manifest.sh --key-file /secure/path/update-manifest-private.pem \
  download-site/releases.json download-site/releases.json.sig
```

- 默认输出为 `<manifest>.sig`；manifest 只按原始字节读取。
- 脚本会：检查 `openssl`/`base64` 可用；拒绝缺失/空清单、缺失私钥、非 PEM、加密私钥、非 RSA 密钥、小于 3072 位的 RSA 密钥；签名后用临时目录中由私钥导出的公钥自验证，再输出单行 Base64。
- 私钥内容会被写入权限为 0700 的临时目录中的临时文件，脚本退出（包括失败）时删除；脚本不会打印私钥。CI 中密钥来自 Secret，GitHub 会对日志做掩码。
- 兼容 Secret 粘贴时把换行变成字面量 `\n` 的情况，以及 CRLF 换行。
- 本地签名生成的 `download-site/releases.json.sig` 已被 `download-site/.gitignore` 忽略，不要提交。

## 部署流程

`.github/workflows/download-site.yml` 中：

1. `Build download manifest` 生成 `download-site/releases.json`（字段与原来完全一致）。
2. `Sign update manifest` 读取 `secrets.UPDATE_MANIFEST_PRIVATE_KEY`；缺失则失败；否则调用 `scripts/sign-update-manifest.sh` 生成 `download-site/releases.json.sig`。
3. `Package download site archive` 确认签名非空后打包，并检查 tar 中包含 `./releases.json.sig`。
4. `deploy/activate-download.sh` 校验归档包含非空且为合法 Base64 的 `releases.json.sig`，把它复制进新 release 目录；nginx 为 `location = /releases.json.sig` 配置 `Cache-Control: no-cache, no-store, must-revalidate`（与 `/releases.json` 一致）。
5. `Verify download site, asset SHA-256, and manifest signature` 从公网下载 `releases.json.sig`，校验存在、非空、单行 Base64、可解码且长度合理；若配置了 `UPDATE_MANIFEST_PUBLIC_KEY` 则用 `openssl` 验签；随后继续原来的页面与客户端 zip SHA-256 校验。
6. push 触发路径新增 `scripts/**`，签名脚本变更也会重新部署。schedule 的同步判断仅在远端清单 tag/sha 一致**且** `releases.json.sig` 存在非空时才跳过部署；因此首次上线或签名缺失时会重新部署并签名（此时 Secret 必须已配置）。

## 本地验证

```bash
# 用公钥验证签名（应输出 Verified OK）
base64 -d download-site/releases.json.sig > /tmp/releases.json.sig.bin
openssl dgst -sha256 \
  -sigopt rsa_padding_mode:pss \
  -sigopt rsa_pss_saltlen:digest \
  -sigopt rsa_mgf1_md:sha256 \
  -verify update-manifest-public.pem \
  -signature /tmp/releases.json.sig.bin \
  download-site/releases.json
```

> macOS 的 `base64` 解码参数可能是 `-D`；`openssl` 需为 1.1.1+/3.x。CI 使用 `ubuntu-latest` 自带 OpenSSL。

## 上线顺序与注意事项

1. 生成密钥对，配置 `UPDATE_MANIFEST_PRIVATE_KEY` Secret（可选同时配置 `UPDATE_MANIFEST_PUBLIC_KEY` Variable）。
2. 主代理把同一密钥对的公钥内置到官方客户端（客户端发布方可先发版或与本改动同批发布）。
3. 合并本改动：push 触发下载站部署，生成并发布签名清单；之后的 schedule 在签名存在后不再重复部署。
4. **Secret 未配置时**，合并后的 push 部署以及任何 `changed=true` 的部署都会在签名步骤失败（预期行为，避免静默发布未签名清单）；即使只依赖 schedule，站上缺少 `.sig` 也会使同步判断转为需要部署并失败。
5. 目前签名只覆盖 `releases.json` 的完整性/来源；客户端仍须正确内置公钥并严格按 RSA-PSS/SHA-256 验证。
