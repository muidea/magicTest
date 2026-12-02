# 模拟应用验证与全生命周期管理套件

本目录按**单应用自包含、公共引擎复用**结构组织平台 4 套标准模拟应用的完整验证资产；权威模型定义、当前设计说明与正式候选包统一维护于[模型应用资产目录](~/dataspace/magicPlatform/apps/models/README.md)。

## 目录结构

```text
applications/
├── manage_apps.py                 # 多应用统一 CLI（支持 --apps all|<k1,k2>）
├── common/                        # 跨应用复用的公共引擎与离线单测
│   ├── app_registry.py            # 动态发现 4 个应用的 app_spec.py 与 mqtt_scenario.py
│   ├── app_cli.py                 # 统一 5 阶段 CLI 分发引擎
│   ├── deploy_runtime.py          # 原型导入、安装审批、Portal 订阅、PKCE 授权与造数回读引擎
│   ├── e2e_runtime.py             # 离线包预检与多应用 Live E2E 编排引擎
│   ├── mqtt_transport.py          # 纯标准库 MQTT 3.1.1 / 5.0 (WSS/TCP) 客户端
│   ├── mqtt_runtime.py            # MQTT 租户 DataHub 接入配置、计划与并发调度引擎
│   ├── platform_paths.py          # magicPlatform / 工作区路径解析
│   └── tests/                     # 公共引擎与 CLI 单测（app-common-unit）
├── device-management/             # 设备管理完整单应用套件（app_cli.py / app_spec.py / mqtt_scenario.py / fixtures / tooling）
├── chess-room-booking/            # 棋牌室预订完整单应用套件
├── vendor-managed-inventory/      # 供应商库存与补货管理完整单应用套件
└── member-loyalty/                # 渠道会员积分中心完整单应用套件
```

## 四款模拟应用（单应用入口）

- [设备管理套件](~/codespace/magicTest/applications/device-management/README.md)（`app_cli.py`）
- [棋牌室预订套件](~/codespace/magicTest/applications/chess-room-booking/README.md)（`app_cli.py`）
- [供应商库存与补货管理套件](~/codespace/magicTest/applications/vendor-managed-inventory/README.md)（`app_cli.py`）
- [渠道会员积分中心套件](~/codespace/magicTest/applications/member-loyalty/README.md)（`app_cli.py`）

## 五阶段统一命令对照

单应用可直接运行 `python3 -B applications/<app>/app_cli.py <阶段> ...`，多应用或全量运行可使用 `python3 -B applications/manage_apps.py --apps all|<app1,app2> <阶段> ...`：

| 阶段 | 用途 | 常用命令示例 |
| :--- | :--- | :--- |
| 1. 应用定义与打包 | 检视元数据、离线官方编解码校验、授权一致校验与构建候选 ZIP | `manage_apps.py define check` · `manage_apps.py define auth-check` · `<app>/app_cli.py define build` |
| 2. 安装部署与服务发布 | 导入原始定义、安装部署、Portal 订阅/ApiKey 开通、PKCE 授权与造数回读 | `manage_apps.py deploy dry-run --base-url https://panel.example.com --state-dir ~/.local/state/magic-sim` |
| 3. 功能验证与离线测试 | 运行应用单测、公共引擎单测、包预检与授权校验 | `run_tests.py --preset apps-offline` · `<app>/app_cli.py verify all` |
| 4. 配套数据模拟工具 | 执行单应用 HTTP 模拟接入与跨应用 MQTT 3.1.1/5.0 WSS 模拟 | `<app>/app_cli.py simulate ...` · `manage_apps.py mqtt plan` · `manage_apps.py mqtt replay ...` |
| 5. E2E 验证 | 执行离线包摘要预检或全套 Live 联合验收并输出报告 | `manage_apps.py e2e dry-run` · `run_tests.py --target app-suite-e2e` |

[返回测试项目首页](~/codespace/magicTest/README.md)
