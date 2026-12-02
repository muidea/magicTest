# 棋牌室多商户预订验证与生命周期套件（`chess-room-booking`）

本目录集中维护**棋牌室多商户预订**模拟应用的合成夹具、准入合同快照、离线校验与构包脚本、安装部署适配、HTTP/MQTT 模拟工具与 E2E 编排入口；权威模型定义、当前设计说明与候选包归档于 [棋牌室预订模型资产](~/dataspace/magicPlatform/apps/models/chess-room-booking/README.md)。

- 统一入口：[app_cli.py](~/codespace/magicTest/applications/chess-room-booking/app_cli.py) / 声明与适配：[app_spec.py](~/codespace/magicTest/applications/chess-room-booking/app_spec.py) / MQTT 场景：[mqtt_scenario.py](~/codespace/magicTest/applications/chess-room-booking/mqtt_scenario.py)
- 夹具与工具文档：[fixtures/README.md](~/codespace/magicTest/applications/chess-room-booking/fixtures/README.md) · [tooling/README.md](~/codespace/magicTest/applications/chess-room-booking/tooling/README.md)

## 1. 应用资产与能力概览

- **标识与前缀**：`name="chess-room-booking"`、`showName="棋牌室预订管理"`、`pkgPrefix="chessRoomBooking"`（UUID `8e602de43d0f4a6294b531643b304a89`）
- **模型规模**：13 实体（214 字段）、`intake-occupancy` 与 `intake-event` 双 Go `CreateEffect` 派生、`codeGenerator`/`totalizator`/`masking`/`operationlog` 内建块、24 具名动作、5 类 CAS 模板、24 页 / 51 数据源
- **接入服务**：Gateway 服务 `chess_room_booking_simulation`；MQTT 接入实体为 `bookingOrder`、`bookingIntake`

## 2. 应用定义与打包

```sh
cd ~/codespace/magicTest
python3 -B applications/chess-room-booking/app_cli.py info
python3 -B applications/chess-room-booking/app_cli.py define check
python3 -B applications/chess-room-booking/app_cli.py define auth-check
python3 -B applications/chess-room-booking/app_cli.py define build
```

## 3. 安装部署与服务发布

```sh
cd ~/codespace/magicTest
python3 -B applications/chess-room-booking/app_cli.py deploy dry-run --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim
python3 -B applications/chess-room-booking/app_cli.py deploy all --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim --admin-password-file /path/to/admin.password
```

## 4. 功能验证与离线测试

```sh
cd ~/codespace/magicTest
python3 -B applications/chess-room-booking/app_cli.py verify all
python3 -B run_tests.py --target app-chess-room-booking-unit
```

## 5. 配套数据模拟工具（HTTP + MQTT）与 E2E 验证

```sh
cd ~/codespace/magicTest
# HTTP Gateway + Apps 模拟器（直通 arguments 至 tooling/simulation_tool.py）
python3 -B applications/chess-room-booking/app_cli.py simulate --mode replay plan

# MQTT 3.1.1 / 5.0 业务数据接入（topic prefix: chess-room-booking/chessRoomBooking/）
python3 -B applications/chess-room-booking/app_cli.py mqtt plan
python3 -B applications/chess-room-booking/app_cli.py mqtt replay --namespace panel --state-dir ~/.local/state/magic-sim

# 单应用 E2E（离线预检 / Live 执行）
python3 -B applications/chess-room-booking/app_cli.py e2e dry-run
```

[返回模拟应用总览](~/codespace/magicTest/applications/README.md)
