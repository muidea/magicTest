# 供应商库存与补货管理验证与生命周期套件（`vendor-managed-inventory`）

本目录集中维护**供应商库存与补货管理**模拟应用的离线校验与构包脚本、安装部署适配、4 域分域模拟工具、MQTT 场景与 E2E 编排入口；权威模型定义、当前设计说明与候选包归档于 [供应商库存与补货管理模型资产](~/dataspace/magicPlatform/apps/models/vendor-managed-inventory/README.md)。合作伙伴与会员积分域已拆分为独立模拟应用 `member-loyalty`。

- 统一入口：[app_cli.py](~/codespace/magicTest/applications/vendor-managed-inventory/app_cli.py) / 声明与适配：[app_spec.py](~/codespace/magicTest/applications/vendor-managed-inventory/app_spec.py) / MQTT 场景：[mqtt_scenario.py](~/codespace/magicTest/applications/vendor-managed-inventory/mqtt_scenario.py)
- 底层工具：[tooling/package_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/package_tool.py) · [tooling/package_codec_test.go.txt](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/package_codec_test.go.txt) · [tooling/simulation_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/simulation_tool.py)

## 1. 应用资产与能力概览

- **标识与前缀**：`name="vendor-managed-inventory"`、`showName="供应商库存与补货管理"`、`pkgPrefix="inventory"`（UUID `7c4a91e6b2d84f039a5e1d8c6f3b2041`）
- **模型规模**：12 实体（168 字段）、`consignmentNote` 4 类内建功能块与 `supplier` `operationlog`、`movement-alert` + `line-alert` 双 Go `CreateEffect` 派生、`store.shelfIds`/`storeInventory.shelfIds` 同仓断言、25 具名动作、5 类 CAS 模板、24 页 / 37 数据源
- **接入服务**：4 个互不相交功能域 Gateway 服务（`inventory_catalog_service`、`inventory_warehouse_service`、`store_inventory_service`、`replenishment_order_service`）；`replay` 模式覆盖 25/25 动作、调拨单与供应商 `PUT` 更新、派生告警分流（`acknowledge`/`resolve`）、深层回读与 6 项负向探针；MQTT 5.0/3.1.1 接入 `stockMovement` 与 `replenishmentLine` 并核对双源告警派生

## 2. 应用定义与打包

```sh
cd ~/codespace/magicTest
python3 -B applications/vendor-managed-inventory/app_cli.py info
python3 -B applications/vendor-managed-inventory/app_cli.py define check
python3 -B applications/vendor-managed-inventory/app_cli.py define auth-check
python3 -B applications/vendor-managed-inventory/app_cli.py define build
```

## 3. 安装部署与服务发布

```sh
cd ~/codespace/magicTest
python3 -B applications/vendor-managed-inventory/app_cli.py deploy dry-run --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim
python3 -B applications/vendor-managed-inventory/app_cli.py deploy all --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim --admin-password-file /path/to/admin.password
```

## 4. 功能验证与离线测试

```sh
cd ~/codespace/magicTest
python3 -B applications/vendor-managed-inventory/app_cli.py verify all
python3 -B run_tests.py --target app-vendor-managed-inventory-unit
```

## 5. 配套数据模拟工具（HTTP + MQTT）与 E2E 验证

```sh
cd ~/codespace/magicTest
# HTTP 4 域模拟器（支持 --domains catalog,warehouse,inventory,replenishment 与跨域隔离检测）
python3 -B applications/vendor-managed-inventory/app_cli.py simulate --mode replay plan

# MQTT 3.1.1 / 5.0 业务数据接入（topic prefix: vendor-managed-inventory/inventory/）
python3 -B applications/vendor-managed-inventory/app_cli.py mqtt plan
python3 -B applications/vendor-managed-inventory/app_cli.py mqtt replay --namespace panel --state-dir ~/.local/state/magic-sim

# 单应用 E2E（离线预检 / Live 执行）
python3 -B applications/vendor-managed-inventory/app_cli.py e2e dry-run
```

[返回模拟应用总览](~/codespace/magicTest/applications/README.md)
