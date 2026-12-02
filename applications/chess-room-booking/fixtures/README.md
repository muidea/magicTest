# 合成数据与模拟计划

本目录维护棋牌室多商户多时区预订应用的离线基线夹具与模拟执行计划：

- [baseline.json](~/codespace/magicTest/applications/chess-room-booking/fixtures/baseline.json)：包含 52 条跨上海（`Asia/Shanghai`）、杭州（`Asia/Shanghai`）、东京（`Asia/Tokyo`）门店及 9 种订单状态的合成记录（排除只追加来源实体 `bookingIntake`）。
- [simulation-plan.json](~/codespace/magicTest/applications/chess-room-booking/fixtures/simulation-plan.json)：由 `fixture_tool.py simulation-plan` 生成的三阶段可执行计划（34 条直接业务记录、18 步状态机动作、9 条 `bookingIntake` 来源、18 条派生 `roomOccupancy`/`orderEvent` 预期）。
- [admission-contract.json](~/codespace/magicTest/applications/chess-room-booking/fixtures/admission-contract.json)：当前 13 实体关系断言与检查规则快照。

[返回棋牌室预订验证套件](~/codespace/magicTest/applications/chess-room-booking/README.md) · [工具说明](~/codespace/magicTest/applications/chess-room-booking/tooling/README.md)
