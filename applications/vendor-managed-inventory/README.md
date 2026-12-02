# 供应商库存与补货管理模拟应用测试与打包套件

本目录维护 VMI 核心供应链标准模型应用（权威模型位于 `~/dataspace/magicPlatform/apps/models/vendor-managed-inventory/`）的官方编码构建器、分域模拟器及单元测试。合作伙伴与会员积分域已拆分为独立模拟应用 `member-loyalty`。

- [tooling/package_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/package_tool.py) / [tooling/package_codec_test.go.txt](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/package_codec_test.go.txt)：调用 `magicRunner` 官方 `modelpackage.Build/Parse`、`applicationpagecapability.Validate/Inspect`、`FreezeApplicationAuthorization`、`orm.PreflightSchemaChange` 及 `scripteffect.ValidateRuntimeModels` 进行全量离线校验与候选包构建（覆盖 12 实体、`consignmentNote` 4 类内建功能块、`stockMovement.alert` 与 `replenishmentLine.alert` 2 个多文件 Go 功能块）。
- [tooling/simulation_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/simulation_tool.py)：按 **4 个互不相交功能域服务**（`inventory_catalog_service`、`inventory_warehouse_service`、`store_inventory_service`、`replenishment_order_service`）路由 12 类核心实体的 Gateway 写入、支持 `--mode seed|replay|live-stream`、按需 `--domains` 筛选查询、`--service-map` 多服务路由与跨域隔离负例校验、Apps 受控动作执行（`storeInventory.mark-low-stock`、`replenishmentOrder.approve/start-fulfill/complete/cancel`）及 `stockMovement`/`replenishmentLine -> inventoryAlert` 阈值派生回读验证。
- [tooling/test_package_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/test_package_tool.py) 与 [tooling/test_simulation_tool.py](~/codespace/magicTest/applications/vendor-managed-inventory/tooling/test_simulation_tool.py)：离线单测套件（含模拟 4 域 Gateway 服务端隔离与跨仓 `shelfIds` 负例验证）。

```sh
cd ~/codespace/magicTest
python3 -B applications/vendor-managed-inventory/tooling/package_tool.py check
NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 python3 -B -m unittest discover -s applications/vendor-managed-inventory/tooling -p 'test_*.py' -v
python3 -B applications/vendor-managed-inventory/tooling/simulation_tool.py --service-map /path/to/service-map.json --domains warehouse,replenishment inspect
```
