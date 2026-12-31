# magicPlatform 长期稳定性与持续性能压测方案（可复用标准版）

> **适用范围**：`https://panel.<domain>/portal/` 与 `https://apm.<domain>/grafana/`（目标机 `<target-ip>`）  
> **配套脚本**：`load/soak/`、`load/pg_apm_common.py`  
> **核心原则**：通过独立仓库外状态目录 `<state-dir>`（`0700`/`0600`）管理凭据与遥测；全程不修改 `core."panel_Publication"` 或 `core."system_Totalizator"`，保持所有已发布 Gateway 服务为默认 `maxQPS=50, dailyQuota=100000`。

---

## 1. 覆盖的应用与业务场景

| 应用 | 核心覆盖链路 | 异步/治理核验点 |
| --- | --- | --- |
| `device-management` | 设备档案/遥测/告警/维保读写、诊断动作、告警清理 | `sweep-open-alarms` 状态闭环、SSI 重试收敛 |
| `chess-room-booking` | 门店/包厢/订单/入住/客诉读写、可用性查询、订单审计 | 敏感字段脱敏校验、并发 `409 code:19` 安全提示 |
| `vendor-managed-inventory` | 供应商/商品/仓库/货架/库存/流水/补货读写、库存校验 | **四域隔离负向探针（预期 HTTP `400`）** |
| `member-loyalty` | 合伙人/会员/奖励策略/积分台账/报表读写、等级预览 | 手机号脱敏校验、`summarize-pending-rewards` 回读 |

- **7 个 Gateway 发布服务**：`device_management_service`、`chess_room_booking_simulation`、`inventory_catalog_service`、`inventory_warehouse_service`、`store_inventory_service`、`replenishment_order_service`、`member_loyalty_service`。
- **CAS 最小权限角色模板**：门户订阅账号默认绑定 `["builtin-portal-base", "builtin-portal-services"]`（可通过 `--role-templates` 适配版本演进）。

---

## 2. 流量模型（A / B / C1 / C2 / D）

| 分组 | 比例/目标 | 说明 |
| --- | --- | --- |
| `A` | 入口高频读 | 门户静态资源与公开品牌接口 |
| `B` | 实体高频读 | 覆盖 38 个业务实体的分页/筛选/详情读 |
| `C1` | 运行态/直接动作 | 应用运行态元数据与低副作用动作查询 |
| `C2` | 并发状态写（`3.0 * scale RPS`） | 跨 4 应用的状态流转写操作，验证 SSI 并发与回读一致 |
| `D_READ` / `D_WRITE` | Gateway 稳态（`0.80 RPS`/服务） | 严格控制在 `dailyQuota=100,000` 以内（12h 稳态 + 脉冲约 40k/服务） |
| `D_BURST` | 周期脉冲 | 每 30 分钟 1 次 30s 脉冲：`2.0×` panel + 轮询单服务 `68 QPS`（触发预期 `429` 限流且零 `5xx`） |

### 推荐档位标定规则

| 档位 | `--scale` | 稳态综合 RPS | 建议时长 | 放行条件 |
| --- | :---: | :---: | :---: | :--- |
| 标定烟测 | `1.5`（必要时回落 `1.25`/`1.0`） | ~`319`（`1.0` => ~`215`） | `120s` | Host CPU `<= 65%`、非预期错误=`0`、SSI `< 0.05%`、最终对账通过 |
| 12h 持续压测 | `1.5` | ~`325`（脉冲峰值 ~`700`） | `43,200s` | 24 次脉冲无 `5xx`、跨日 `Totalizator` 正常 |
| 48h 无人值守长稳 | `1.0`–`1.25` | ~`215–270` | `172,800s` | 内存斜率 `< 5 MiB/h`、24h 磁盘外推 `< 80%` |

---

## 3. 观测与巡检规范

1. **T+0 基线**：执行 `pg_apm_common.py snapshot` 保存 `pg_before.json`（即时脱敏 `sk_*`）与 `pg_apm_common.py grafana` 保存看板元数据。
2. **定期巡检（每 2 小时）**：调用 `check_telemetry.py --state-dir <state-dir>` 检查吞吐、错误分类、Host CPU/Mem/Load1、磁盘剩余、Traefik P95/P99、PG 连接状态（关注 **`pgLongIdleInTxCount` > 10s** 而非瞬时 `idle in transaction`）、死锁、容器重启/OOM 与对账比例。
3. **跨日切换专项核验（CST `00:00` 后）**：
   - 查询 `core."system_TotalizatorReservation"` 按 `day` 汇总，确认全部 7 个已发布服务生成当日预占行且计数正常递增；
   - 查询 `magicbase` `totalizator` 日志确认零 `ERROR`/`panic`/`429`/`500`（单列 `WARN slow request`）。
4. **结束审计**：采集 `pg_after.json`，运行 `soak_report.py` 与 `pg_apm_common.py correlate` 输出 Top 20 SQL 增量、表膨胀、4 看板 Grafana 时间窗深链及容器日志 SSI vs 非 SSI 统计。

---

## 4. 验收红线（GO / NO-GO Gates）

| 门禁 | 判定标准 |
| --- | --- |
| **1. 零错误与零重启** | 非预期 `4xx=0`、非预期 `5xx=0`、`s5xxSsiCascade=0`、传输错 `0`、非 SSI 业务错 `0`、PG SSI `code:19 < 0.10%`、重启 `0`、OOM `false` |
| **2. 业务数据 100% 一致** | `reconcile.jsonl` 全部轮次 `allPassed=true`，失败条目 `0` |
| **3. 无性能退化** | 首末段 P95/P99 无持续恶化，突发脉冲恢复稳态耗时可控 |
| **4. 无资源泄漏** | Go 核心容器内存线性斜率 `< 5 MiB/h`，PG 死锁 `0`，`pgLongIdleInTxCount (>10s) = 0`，24h 磁盘外推 `< 80%` |
