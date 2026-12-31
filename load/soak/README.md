# magicPlatform 长期稳定性与持续性能压测套件（`load/soak`）

参数化、零凭据入仓的长期稳定性压测套件（支持 2h 校准、12h/48h 长稳与跨日 `Totalizator` 切换核验）。

## 目录结构

| 文件 | 职责 |
| --- | --- |
| `soak-test-plan.md` | 4 应用业务矩阵、A/B/C1/C2/D 流量配比、周期脉冲、对账口径与 4 大验收红线 |
| `soak_common.py` | Keep-Alive HTTPS/SNI 客户端、凭据缓存、延迟分位统计与状态目录解析 |
| `soak_provision.py` | 最小权限订阅账号、4 应用算子、7 Gateway 服务与 PKCE Token 开通/续期（默认 `builtin-portal-base,builtin-portal-services`，`--lease-term-days` 默认 `30`） |
| `soak_preflight.py` | 38 实体 / 4 应用 / 9 行为体 / 7 网关 / VMI 域隔离预检与幂等种子造数 |
| `soak_runner.py` | 多进程稳态 + 周期 2× 脉冲压测、Token 自动续期重试、非重入任务锁、`live_status.json`、熔断检查与分桶/子窗口遥测（支持 `--gw-per-svc-rps` 默认 `0.80`） |
| `soak_observer.py` | Prometheus APM + SSH 主机/容器/PG 状态定时采样（含 `/` 与 PG 数据分区磁盘熔断、SSH 重试、自动发现 `ns_*_apps`，区分 `>10s` 长闲置事务） |
| `soak_reconciler.py` | 4 应用异步写后回读、告警闭环、脱敏与域隔离对账 |
| `soak_report.py` | 红线自动判定、容器内存线性回归斜率、磁盘 24h / 7d 外推与 Markdown/JSON 报告生成 |
| `check_telemetry.py` | 运行期只读快速巡检摘要 |
| `test_soak.py` | 离线单元测试与静态便携性/零凭据检查 |

## 标准执行流程

所有凭据（`admin-password`、`ssh-password`、`grafana-basic`、`tls.crt` 或 `ca.crt`）均放置于仓库外私有状态目录 `$STATE/secrets/`（目录 `0700`、文件 `0600`），严禁写入仓内。

```bash
export PYTHONDONTWRITEBYTECODE=1
export STATE="<state-dir>"
export TARGET_IP="<target-ip>"

# 1. 开通最小权限账号、订阅（默认 30 天租期）与 Token
python3 -B load/soak/soak_provision.py \
  --state-dir "$STATE" \
  --base-url "https://panel.local.vpc" \
  --apm-url "https://apm.local.vpc" \
  --target-address "$TARGET_IP" \
  --lease-term-days 30

# 2. 预检与造数（使用独立前缀避免污染历史数据）
python3 -B load/soak/soak_preflight.py --state-dir "$STATE" --seed-prefix "SOAK-"

# 3. 120s 标定（确认稳态 Host CPU <= 65% 且无非预期错误）
python3 -B load/soak/soak_runner.py \
  --state-dir "$STATE" \
  --duration-seconds 120 \
  --scale 1.5 \
  --panel-procs 8 --panel-threads-per-proc 6 \
  --pulse-interval-seconds 60 --pulse-first-offset-seconds 45 --pulse-duration-seconds 15 \
  --observe-interval-seconds 60 --reconcile-interval-seconds 90

# 归档标定遥测后采集基线
mv "$STATE/telemetry" "$STATE/telemetry-smoke-1" && mkdir -p "$STATE/telemetry"
python3 -B load/pg_apm_common.py snapshot \
  --state-dir "$STATE" --target-address "$TARGET_IP" --label before --out "$STATE/reports/pg_before.json"
python3 -B load/pg_apm_common.py grafana \
  --state-dir "$STATE" --apm-url "https://apm.local.vpc" --target-address "$TARGET_IP" --out "$STATE/reports/grafana_meta.json"

# 4. 启动 12h 正式压测（48h 改为 172800，7d 改为 604800 并建议 --gw-per-svc-rps 0.70）
python3 -B load/soak/soak_runner.py \
  --state-dir "$STATE" \
  --duration-seconds 43200 \
  --scale 1.5 \
  --panel-procs 8 --panel-threads-per-proc 6 \
  --gw-per-svc-rps 0.80 \
  --pulse-interval-seconds 1800 --pulse-first-offset-seconds 1500 --pulse-duration-seconds 30 \
  --observe-interval-seconds 300 --reconcile-interval-seconds 900 --token-refresh-interval-seconds 300

# 5. 运行期只读巡检
python3 -B load/soak/check_telemetry.py --state-dir "$STATE"

# 6. 结束后采集快照、生成报告并关联 Prometheus/Grafana
python3 -B load/pg_apm_common.py snapshot \
  --state-dir "$STATE" --target-address "$TARGET_IP" --label after --out "$STATE/reports/pg_after.json"
python3 -B load/soak/soak_report.py \
  --state-dir "$STATE" --phase-label "12h-soak" \
  --output-md "$STATE/reports/soak_report.md" --output-json "$STATE/reports/soak_report.json"
python3 -B load/pg_apm_common.py correlate \
  --state-dir "$STATE" --apm-url "https://apm.local.vpc" --target-address "$TARGET_IP" \
  --before "$STATE/reports/pg_before.json" --after "$STATE/reports/pg_after.json" \
  --grafana-meta "$STATE/reports/grafana_meta.json" \
  --start-utc "<start-utc>" --end-utc "<end-utc>" \
  --out "$STATE/reports/correlation.json"
```

> **提示**：全程禁止通过 SQL 修改 `core."panel_Publication"` 或 `core."system_Totalizator"`；若压测跨越 CST `00:00`，请额外核验 `core."system_TotalizatorReservation"` 跨日新建行与 `magicbase` `totalizator` 日志。
