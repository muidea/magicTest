# 棋牌室定义与模拟工具

需要 Python 3.10+；包工具另需 Go 和工作区 Runner 默认 vendor。包／样例工具只做本地检查，模拟工具的 `run` 明确写入专用验证实例，`verify` 只读。全部工具不执行真实支付，不自动清理，不直接创建派生目标。

## 标准模型包

```bash
python3 -B ~/codespace/magicTest/applications/chess-room-booking/tooling/package_tool.py check
python3 -B ~/codespace/magicTest/applications/chess-room-booking/tooling/package_tool.py build \
  --output-dir /tmp/chess-room-booking-package-next
python3 -B ~/codespace/magicTest/applications/chess-room-booking/tooling/package_tool.py inspect \
  --package ~/dataspace/magicPlatform/apps/models/chess-room-booking/package/package.zip
```

官方 Runner codec 通过 Go overlay 执行 Build／Parse／ParseUnpacked、确定性、24 页页面能力校验、双多文件 Go 功能块计算与公共 ORM Schema 预检；无数据库连接或正式发布证明。

## plan／run／verify

[simulation_tool.py](~/codespace/magicTest/applications/chess-room-booking/tooling/simulation_tool.py)使用开放服务 ApiKey 与受管实体动作会话（支持 `--allow-existing` 对已有主数据实例增量追加 `live-stream` 批次）。`replay` 模式覆盖 43 条直接主数据/订单/投诉创设、35 步状态迁移（覆盖全部 24 项具名动作）、3 步受控标量 `update`、9 条 `bookingIntake` 双派生（18 条目标回读）、`customerProfile.contactRef` 查询脱敏（`***已脱敏***`）与动作审计字段核验，以及 7 项非破坏性负向探针（可用 `--skip-negative-probes` 跳过）。

```bash
python3 -B ~/codespace/magicTest/applications/chess-room-booking/tooling/simulation_tool.py plan \
  --run-id replay-next --anchor-utc 2026-11-01T00:00:00Z \
  --output /tmp/simulation-next.json
```

参考[当前模拟计划](~/codespace/magicTest/applications/chess-room-booking/fixtures/simulation-plan.json)。派生目标由宿主基于 `deploymentId + source.intakeKey` 生成（前缀 `CRB-I-`），`store.code`、`bookingRule.ruleCode`、`bookingOrder.orderNo`、`complaint.caseNo` 由 `codeGenerator` 自动签发，工作台动作通过 Apps `EntityAction` 以 `expectedVersion` 推进。

## 离线样例与单元测试

```bash
python3 -B -m unittest discover -s ~/codespace/magicTest/applications/chess-room-booking/tooling -p 'test_*.py' -v
python3 -B ~/dataspace/magicPlatform/tools/check_documentation_layout.py
```

[返回棋牌室预订](~/codespace/magicTest/applications/chess-room-booking/README.md)
