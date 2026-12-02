# 设备管理验证与生命周期套件（`device-management`）

本目录集中维护**设备管理**模拟应用的全部验证夹具、离线校验与构包脚本、安装部署适配、HTTP/MQTT 模拟工具与 E2E 编排入口；权威模型定义、当前设计说明与候选包归档于 [设备管理模型资产](~/dataspace/magicPlatform/apps/models/device-management/README.md)。

- 统一入口：[app_cli.py](~/codespace/magicTest/applications/device-management/app_cli.py) / 声明与适配：[app_spec.py](~/codespace/magicTest/applications/device-management/app_spec.py) / MQTT 场景：[mqtt_scenario.py](~/codespace/magicTest/applications/device-management/mqtt_scenario.py)
- 夹具与工具文档：[fixtures/README.md](~/codespace/magicTest/applications/device-management/fixtures/README.md) · [threshold-v3/README.md](~/codespace/magicTest/applications/device-management/fixtures/threshold-v3/README.md) · [tooling/README.md](~/codespace/magicTest/applications/device-management/tooling/README.md) · [simulator-usage.md](~/codespace/magicTest/applications/device-management/tooling/simulator-usage.md)

## 1. 应用资产与能力概览

- **标识与前缀**：`name="device-management"`、`showName="设备管理"`、`pkgPrefix="deviceManagement"`（UUID `91bc30d3ee955b09b75fdaffc0231e25`）
- **模型规模**：6 实体（75 字段）、`telemetry-threshold` Go `CreateEffect` 派生告警、`todo`/`operationlog` 内建块、6 具名动作、4 类 CAS 模板、11 页 / 14 数据源
- **接入服务**：Gateway 单服务 `device_management_service`；MQTT 接入实体为 `telemetry`、`maintenance`

## 2. 应用定义与打包

```sh
cd ~/codespace/magicTest
python3 -B applications/device-management/app_cli.py info
python3 -B applications/device-management/app_cli.py define check
python3 -B applications/device-management/app_cli.py define auth-check
python3 -B applications/device-management/app_cli.py define build
```

## 3. 安装部署与服务发布

```sh
cd ~/codespace/magicTest
python3 -B applications/device-management/app_cli.py deploy dry-run --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim
python3 -B applications/device-management/app_cli.py deploy all --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim --admin-password-file /path/to/admin.password
```

## 4. 功能验证与离线测试

```sh
cd ~/codespace/magicTest
python3 -B applications/device-management/app_cli.py verify all
python3 -B run_tests.py --target app-device-management-unit
```

## 5. 配套数据模拟工具（HTTP + MQTT）与 E2E 验证

```sh
cd ~/codespace/magicTest
# HTTP Gateway + Apps 模拟器（直通 arguments 至 tooling/simulator.py）
python3 -B applications/device-management/app_cli.py simulate --help

# MQTT 3.1.1 / 5.0 业务数据接入（topic prefix: device-management/deviceManagement/）
python3 -B applications/device-management/app_cli.py mqtt plan
python3 -B applications/device-management/app_cli.py mqtt replay --namespace panel --state-dir ~/.local/state/magic-sim

# 单应用 E2E（离线预检 / Live 执行）
python3 -B applications/device-management/app_cli.py e2e dry-run
```

[返回模拟应用总览](~/codespace/magicTest/applications/README.md)
