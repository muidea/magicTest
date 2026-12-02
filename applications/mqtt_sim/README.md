# 模拟应用标准 MQTT 业务数据接入模拟器

`mqtt_sim` 作为平台四款标准模拟应用（`device-management`、`vendor-managed-inventory`、`chess-room-booking`、`member-loyalty`）的标准 MQTT（3.1.1 与 5.0）业务数据接入验证工具，采用零第三方依赖的纯 Python 3 标准库实现（支持 `wss://<mqttHost>/mqtt` 与 `mqtt://<host>:<port>`），直接复用平台 `magicDataHub -> magicGateway -> magicBase` 链路与订阅管理凭据（`<namespace>:<clientId>` + `API Key`）实时鉴权。

## 1. 应用 MQTT 业务数据对接矩阵

根据各应用实体写规则、`CreateEffect` 派生链路与服务暴露能力，HTTP 与 MQTT 分工如下（基础主数据建档与树形配置继续走 HTTP，高频只追加采集事实与实时事件推送走 MQTT）：

| 应用 | 入站写 Topic（客户端免租户前缀） | 业务语义 | 出站事件 & 派生闭环 | 安全反例探针 |
| --- | --- | --- | --- | --- |
| `device-management` | `device-management/deviceManagement/telemetry/create`<br>`device-management/deviceManagement/maintenance/create` | 传感器遥测曲线/越限尖峰上报（MQTT 5.0 + 3.1.1）；移动巡检维保记录补传 | `telemetry/created`、`maintenance/created`；触发 `telemetry-threshold-alarms` 派生 `alarm`（`alarm/query` 回读确认） | `alarm/create` 被拒、`device/action/retire` 无动作权限被拒 |
| `vendor-managed-inventory` | `vendor-managed-inventory/vendorManagedInventory/stockMovement/create`<br>`vendor-managed-inventory/vendorManagedInventory/replenishmentLine/create` | 仓库 PDA / RFID 扫码出入库流水（`store_inventory_service`）；门店补货行流（`replenishment_order_service`） | `stockMovement/created`、`replenishmentLine/created`；大额异动分别触发 `movement-alert` 与 `line-alert` 派生 `inventoryAlert` | `inventoryAlert/create` 被拒 |
| `chess-room-booking` | `chess-room-booking/chessRoomBooking/bookingOrder/create`<br>`chess-room-booking/chessRoomBooking/bookingIntake/create` | 自助机 / 多渠道预约单创建与核销接入中继 | `bookingIntake/created`；单条消息双派生 `roomOccupancy` 与 `orderEvent`（`effectCount == 2`） | `roomOccupancy/create` 被拒 |
| `member-loyalty` | `member-loyalty/memberLoyalty/loyaltyOrderSync/create` | POS / 全渠道订单消费回传流水 | `loyaltyOrderSync/created`；消费 >= 100 触发 `loyalty.calculateReward` 派生 `creditReward` | `creditReward/create` 被拒 |

## 2. 常用命令

### 2.1 离线计划预检（`app-mqtt-sim-live` 默认目标）

```bash
python3 -B ~/codespace/magicTest/applications/mqtt_sim/run_mqtt_sim.py plan --namespace panel
```

### 2.2 控制面一键开启租户 MQTT 域名与服务通道

前提：已完成模拟应用冷启动（见[双应用联合 E2E 说明](~/codespace/magicTest/applications/live_e2e/README.md) 的 `bootstrap_simulated_apps.py`）并部署 `magicDataHub`：

```bash
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u all_proxy \
  python3 -B ~/codespace/magicTest/applications/mqtt_sim/run_mqtt_sim.py \
  bootstrap-mqtt \
  --base-url https://panel.local.vpc \
  --namespace panel \
  --mqtt-host panel.local.vpc \
  --admin-account platform-admin \
  --admin-password-file ~/.config/magic-sim/admin-password \
  --ca-file ~/dataspace/magicPlatform/services/secret/tls/ca.crt \
  --state-dir ~/.local/state/magic-sim
```

### 2.3 确定性回放验收（`replay`）

覆盖 MQTT 5.0 `Response Topic` / `Correlation Data` 幂等重放、MQTT 3.1.1 协议对等、`created` 事件监听、派生实体回读与权限反例探测：

```bash
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u all_proxy \
  python3 -B ~/codespace/magicTest/applications/mqtt_sim/run_mqtt_sim.py \
  replay \
  --namespace panel \
  --mqtt-url wss://panel.local.vpc/mqtt \
  --ca-file ~/dataspace/magicPlatform/services/secret/tls/ca.crt \
  --state-dir ~/.local/state/magic-sim
```

### 2.4 拟真周期推流（`live-stream`）

```bash
env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u all_proxy \
  python3 -B ~/codespace/magicTest/applications/mqtt_sim/run_mqtt_sim.py \
  live-stream \
  --namespace panel \
  --mqtt-url wss://panel.local.vpc/mqtt \
  --duration-seconds 1800 \
  --interval-seconds 5 \
  --spike-every 6 \
  --ca-file ~/dataspace/magicPlatform/services/secret/tls/ca.crt \
  --state-dir ~/.local/state/magic-sim
```

> 可用 `--cycles <N>` 指定固定轮次，或用 `--duration-seconds <秒>` 按挂钟时长并发持续推流（`--duration-seconds > 0` 时覆盖 `--cycles`）。

## 3. 报告与单元测试

- 默认输出目录：`~/codespace/magicTest/reports/applications/mqtt-sim-<mode>-<runId>/`（含 `summary.json` 与脱敏 `ledger.jsonl`，仅保留本地，不提交 Git）。
- 单元测试与测试目录登记：见[测试项目首页](~/codespace/magicTest/README.md) 的 `app-mqtt-sim-unit` 与 `app-mqtt-sim-live` 目标。

[返回模拟应用目录](~/codespace/magicTest/applications/README.md)
