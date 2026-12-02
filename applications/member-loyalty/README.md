# 渠道会员积分中心模拟应用测试与打包套件

本目录维护 `member-loyalty`（渠道会员积分中心，权威模型位于 `~/dataspace/magicPlatform/apps/models/member-loyalty/`）的官方编码构建器、模拟器与离线单元测试。

- [tooling/package_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/package_tool.py) / [tooling/package_codec_test.go.txt](~/codespace/magicTest/applications/member-loyalty/tooling/package_codec_test.go.txt)：调用 `magicRunner` 官方 `modelpackage.Build/Parse`、`applicationpagecapability.Validate/Inspect`、`FreezeApplicationAuthorization`、`orm.PreflightSchemaChange` 与 `scripteffect.ValidateRuntimeModels` 进行全量校验与候选包构建（7 实体、83 字段、16 页、`member` 3 项内建块 + `creditLedger` 2 项内建块 + `loyalty.calculateReward` 多文件 Go `CreateEffect` 块）。
- [tooling/simulation_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/simulation_tool.py)：按单发布服务 `member_loyalty_service` 写入 7 类实体、支持 `--mode seed|replay|live-stream` 与 `--vmi-store-codes` 外部门店编码松耦合联动、验证 `codeGenerator` 自动签发 `memberNo`、执行 `partner`/`rewardPolicy`/`creditReport` 受控状态动作并回读 `loyaltyOrderSync -> creditReward` 派生结果。
- [tooling/test_package_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/test_package_tool.py) 与 [tooling/test_simulation_tool.py](~/codespace/magicTest/applications/member-loyalty/tooling/test_simulation_tool.py)：离线单测套件。

```sh
cd ~/codespace/magicTest
python3 -B applications/member-loyalty/tooling/package_tool.py check
NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 python3 -B -m unittest discover -s applications/member-loyalty/tooling -p 'test_*.py' -v
```
