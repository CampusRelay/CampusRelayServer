# 设备协议 v1（冻结与增量）

本文记录 CampusRelay 设备协议 v1 的兼容约束。旧接口与旧字段保持原语义，只做增量。

## 冻结的 v1 接口

### POST /devices/provision

- 入参保留：`enrollment_code`、`class_name`。
- 新增可选入参：`client_type`，取值 `campusrelay_client`（旧客户端缺省）或 `classwidgets_plugin`，其他值返回 422。
- 安装码仍为一次性、15 分钟有效；设备仍自动绑定/创建班级。
- 响应保留旧字段：`device_id`、`configured`、`school_id`、`school_name`、`school_address`、`classroom_id`、`classroom_name`、`bound_at`、`serial_number`、`name`、`device_secret`（仅此一次）。
- 响应新增：`client_type`、`registration_source`（安装码注册为 `enrollment_code`）。

### GET /devices/{id}/configuration

设备 Bearer 鉴权。响应字段与旧版一致；自动接入且未认领的设备返回 `configured: false`。

### PUT /devices/{id}/configuration

设备 Bearer 鉴权。旧版安装码注册的设备仍可创建/切换班级；`registration_source=auto` 的设备返回 403，只能由学校管理员在管理网页绑定。

## 设备新字段（devices 表 / 学校设备列表）

- `client_type`：默认 `campusrelay_client`
- `registration_source`：`enrollment_code` 或 `auto`
- `auto_enrollment_token_id`：自动接入令牌 ID（可空）
- `reported_name`：设备上报名称（可空）
- `claimed_at` / `claimed_by_user_id`：管理员认领绑定时间与用户
- `GET /school/devices` 每个设备新增：`pending_claim`、`latest_telemetry`（无则 null）、`policy`（无则 {}）、`policy_revision`（无则 0）

`pending_claim` 为真当且仅当设备为 auto 注册且当前没有有效绑定。列表包含本校从未绑定过的 auto 设备。

## 新增设备端接口（Bearer 设备密钥）

### POST /devices/{id}/telemetry

字段：`app_version`(≤30)、`os_version`(≤50)、`uptime_seconds`(≥0)、`ws_connected`、`notifications_received`(≥0)、`notifications_failed`(≥0)、`update_status`(≤30)、`pending_version`(≤30，可空)、`policy_revision`(≥0)。每次上报追加一条历史记录，响应 `{"status":"ok","report":{...}}`。

### GET /devices/{id}/policy

响应 `{"status":"ok","revision":N,"policy":{...}}`；无策略时 `revision=0`、`policy={}`。

## 新增管理端接口（学校管理员）

- `GET /school/device-telemetry?limit=100`：本校设备遥测历史（新到旧，limit 1–200），含 `device_name`、`classroom_name`、`online`。
- `GET /school/devices/{id}/policy`、`PUT /school/devices/{id}/policy`：PUT 请求体 `{"policy": {...}}`。允许字段：`telemetry_interval_minutes`(1–60)、`auto_update_enabled`(bool)、`update_channel`(仅 `stable`)、`target_version`(语义版本字符串)、`auto_install_enabled`(bool)、`install_window_start`/`install_window_end`(HH:MM)、`log_level`(`info`/`debug`)、`diagnostics_upload_enabled`(bool)。未知字段/非法值返回 422；保存后 revision 递增并写审计。
- `POST /school/devices/auto-enrollment-tokens`：生成 6 位字母数字自动接入令牌（至少包含一个字母和一个数字、不区分大小写，字符集与设备安装码一致），默认 7 天有效、每天 10 台，原文只在本次响应返回；可选 `name`、`daily_limit`、`expires_in_days`。
- `GET /school/devices/auto-enrollment-tokens`：列出令牌（不返回原文），含 `expired`、`revoked`、`status`。
- `DELETE /school/devices/auto-enrollment-tokens/{id}`：吊销。

## POST /devices/auto-provision（无需设备密钥）

入参：`enrollment_token`、可选 `client_type`、`reported_name`。校验令牌未吊销/未过期；按北京时间统计本校当日 `registration_source=auto` 设备数（含已软删除行），达到 `daily_limit` 返回 429（带 `Retry-After`）。失败令牌尝试按 IP 限流。

成功返回 201：`configured=false`、`device_id`、`serial_number`、`name`（含“待认领”标记）、`device_secret`（仅此一次）、`school_id`、`school_name`、`client_type`、`registration_source=auto`、`pending_claim=true`。不会创建 DeviceBinding，也不返回任何已有设备的密钥。

## 推送与清理

- 管理员绑定成功：`{"type":"configuration_changed"}`。
- 策略更新：`{"type":"policy_changed","revision":N}`。
- 定期清理：auto 注册、无有效绑定、创建超过 72 小时的设备软删除（status=deleted）；注册行保留以计入每日配额。

## 迁移

新增迁移 `c3d4e5f6a7b8`：为 devices 增加上述列并回填（旧设备 `client_type=campusrelay_client`、`registration_source=enrollment_code`），新建 `device_telemetry`、`device_policies`、`school_auto_enrollment_tokens` 表。
