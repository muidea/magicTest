# 多应用联合 E2E 验证

[run_dual_apps_e2e.py](~/codespace/magicTest/applications/live_e2e/run_dual_apps_e2e.py) 提供面向全新部署环境的 4 套标准模拟应用（`device-management`、`chess-room-booking`、`vendor-managed-inventory`、`member-loyalty`）离线预检与 Live 执行入口，全部模型与正式发行包从[模型应用资产目录](~/dataspace/magicPlatform/apps/models/README.md)（或 `--platform-root` / `MAGICPLATFORM_ROOT`）解析，凭据仅从本机 `0600` 密钥文件或受管环境变量读取，报告默认写入 `~/codespace/magicTest/reports/applications/` 且拒绝覆盖既有输出。

## 1. 离线发布前核对（`--dry-run`）

校验四套模型定义、正式包 `SHA256SUMS` 与生成计划一致性，不连接任何在线服务：

```bash
python3 -B ~/codespace/magicTest/applications/live_e2e/run_dual_apps_e2e.py --dry-run
```

## 2. 新环境部署后一键冷启动（原始定义导入、安装包导入、开通订阅与造数）

新环境通过 `deployment-health.sh` 就绪后，可使用 [bootstrap_simulated_apps.py](~/codespace/magicTest/applications/live_e2e/bootstrap_simulated_apps.py) 一次性或分步完成原始可编辑应用定义导入（`POST /panel/application/definitions/imports/` + 修订预检）、模型包导入安装、Portal 订阅与 API Key 开通（其中 `vendor-managed-inventory` 按 4 个互不相交功能域服务聚合发布）、最小权限账号与 PKCE Action Token 签发（含 DM / CRB / VMI / Member Loyalty）、模拟器造数（`member-loyalty` 自动接收 VMI 门店编码松耦合联动）及只读回读校验；`--apps` 默认覆盖全部 4 套标准模拟应用（`device-management,chess-room-booking,vendor-managed-inventory,member-loyalty`）：

```bash
# 离线检查与执行计划预览
python3 -B ~/codespace/magicTest/applications/live_e2e/bootstrap_simulated_apps.py \
  all --base-url https://panel.local.vpc --state-dir ~/.local/state/magic-sim --dry-run

# 全流程冷启动（已有 ready 实例时必须显式传 --reuse-existing）
python3 -B ~/codespace/magicTest/applications/live_e2e/bootstrap_simulated_apps.py \
  all \
  --base-url https://panel.local.vpc \
  --admin-password-file ~/.config/magic-sim/admin-password \
  --ca-file ~/dataspace/magicPlatform/services/secret/tls/tls.crt --trust-leaf \
  --state-dir ~/.local/state/magic-sim \
  --reuse-existing
```

跨机器免完整源码携带模型与模拟器工具时，可通过 [export_remote_sim_bundle.py](~/codespace/magicTest/tools/export_remote_sim_bundle.py) 导出只读运行包；全流程操作规范与常见 Live 陷阱见[跨机器部署与验证操作指南](~/dataspace/magicPlatform/docs/technical/cross-machine-deployment-and-verification-guide.md)。

## 3. 相关说明

- [设备管理验证套件](~/codespace/magicTest/applications/device-management/README.md)
- [棋牌室预订验证套件](~/codespace/magicTest/applications/chess-room-booking/README.md)
- [供应商库存与补货管理验证套件](~/codespace/magicTest/applications/vendor-managed-inventory/README.md)
- [渠道会员积分中心验证套件](~/codespace/magicTest/applications/member-loyalty/README.md)
- [跨机器部署与验证操作指南](~/dataspace/magicPlatform/docs/technical/cross-machine-deployment-and-verification-guide.md)
- [测试目录与运行目录说明](~/codespace/magicTest/reports/README.md)

[返回模拟应用目录](~/codespace/magicTest/applications/README.md)
