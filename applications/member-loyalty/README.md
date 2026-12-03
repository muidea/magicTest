# 渠道会员积分中心验证与生命周期套件（`member-loyalty`）

本目录集中维护**渠道会员积分中心**模拟应用的离线校验与构包脚本、安装部署适配、HTTP/MQTT 模拟工具与 E2E 编排入口；权威模型定义、当前设计说明与候选包归档于 [渠道会员积分中心模型资产](~/dataspace/magicPlatform/apps/models/member-loyalty/README.md)。本应用与 `vendor-managed-inventory` 仅通过外部业务编码（`externalStoreCode`/`externalOrderNo`）松耦合联动。

- 统一入口：[app_cli.py](~/codespace/magicTest/applications/member-loyalty/app_cli.py) / 声明与适配：[app_spec.py](~/codespace/magicTest/applications/member-loyalty/app_spec.py) / MQTT 场景：[mqtt_scenario.py](~/codespace/magicTest/applications/member-loyalty/mqtt_scenario.py)
- 底层工具：[tooling/package_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/package_tool.py) · [tooling/package_codec_test.go.txt](~/codespace/magicTest/applications/member-loyalty/tooling/package_codec_test.go.txt) · [tooling/simulation_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/simulation_tool.py)

## 1. 应用资产与能力概览

- **标识与前缀**：`name="member-loyalty"`、`showName="渠道会员积分中心"`、`pkgPrefix="memberLoyalty"`（UUID `b411754ba4b45c26bf09d85f4351e43f`）
- **模型规模**：7 实体（83 字段）、`member` `codeGenerator`+`masking`+`operationlog`、`creditLedger` `totalizator`+`operationlog`、`order-reward` Go `CreateEffect` 奖励派生、9 具名动作、4 类 CAS 模板、15 页 / 19 数据源
- **接入服务**：Gateway 单服务 `member_loyalty_service`（`replay` 覆盖 9/9 动作、会员 `editableTransitions` 与标量 `PUT` 更新、派生奖励 `issue`/`void`、全量脱敏/回读与 6 项负向探针）；MQTT 5.0/3.1.1 接入实体 `loyaltyOrderSync` 并核对 `standard`/`bonus` 双档位派生

## 2. 应用定义与打包

```sh
cd ~/codespace/magicTest
python3 -B applications/member-loyalty/app_cli.py info
python3 -B applications/member-loyalty/app_cli.py define check
python3 -B applications/member-loyalty/app_cli.py define auth-check
python3 -B applications/member-loyalty/app_cli.py define build
```

## 3. 安装部署与服务发布

```sh
cd ~/codespace/magicTest
python3 -B applications/member-loyalty/app_cli.py deploy dry-run --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim
python3 -B applications/member-loyalty/app_cli.py deploy all --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim --admin-password-file /path/to/admin.password
```

## 4. 功能验证与离线测试

```sh
cd ~/codespace/magicTest
python3 -B applications/member-loyalty/app_cli.py verify all
python3 -B run_tests.py --target app-member-loyalty-unit
```

## 5. 配套数据模拟工具（HTTP + MQTT）与 E2E 验证

```sh
cd ~/codespace/magicTest
# HTTP 模拟器（支持 --vmi-store-codes 注入外部关联门店编码）
python3 -B applications/member-loyalty/app_cli.py simulate --mode replay --vmi-store-codes VMI-ST-01 plan

# MQTT 3.1.1 / 5.0 业务数据接入（topic prefix: member-loyalty/memberLoyalty/）
python3 -B applications/member-loyalty/app_cli.py mqtt plan
python3 -B applications/member-loyalty/app_cli.py mqtt replay --namespace panel --state-dir ~/.local/state/magic-sim

# 单应用 E2E（离线预检 / Live 执行）
python3 -B applications/member-loyalty/app_cli.py e2e dry-run
```

[返回模拟应用总览](~/codespace/magicTest/applications/README.md)
