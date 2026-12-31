# magicPlatform 短时阶梯多场景性能压测套件（`load/perf_suite`）

基于 `load/run_load.py` 与 `load/pg_apm_common.py` 的可复用多场景阶梯压测编排套件，用于版本迭代前后的快速性能对比与瓶颈定位。

## 标准场景矩阵

| 场景 ID | 批次 | 端点 / 说明 | 默认并发档位 |
| --- | :---: | --- | --- |
| `01-portal-static` | A | `GET /portal/` 静态入口 | `4,16,32,64` |
| `02-public-branding` | A | `GET /api/v1/web/branding/` 公开接口 | `4,16,32,64` |
| `03-apps-runtime-read` | A | `GET /api/v1/apps/application/runtimes/chess-room-booking` | `2,4,8,16,32` |
| `03b-apps-runtime-read-gzip` | A | 上述接口 gzip 压缩传输探测 | `8,16,32` |
| `04-apps-entity-read` | B | `GET /api/v1/apps/entity/values/` (`room`) | `4,8,16,32` |
| `04b-apps-entity-read-c64` | B | 上述接口高并发复测 | `64` |
| `05-gateway-device-read` | B | `GET /api/v1/gateway/services/device_management_service/device_query`（默认限流） | `4,8,16,32` |
| `06-cold-tls-compare` | B | `GET /api/v1/web/branding/` 冷 TLS 短连接对比 | `8,16` |

> 默认**不启用** `05b-gateway-device-read-unthrottled`（仅在显式传入 `--include-unthrottled-gateway` 时加入计划，确保默认不改动网关配额）。

## 标准执行命令

```bash
export PYTHONDONTWRITEBYTECODE=1
export STATE="<state-dir>"
export TARGET_IP="<target-ip>"

# 1. 初始化元信息、只读 CRB Token、DM API Key 并执行冒烟
python3 -B load/perf_suite/setup_meta.py \
  --state-dir "$STATE" \
  --base-url "https://panel.local.vpc" \
  --apm-url "https://apm.local.vpc" \
  --target-address "$TARGET_IP"

# 2. 采集压测前 PG 快照与 Grafana 看板元数据
python3 -B load/pg_apm_common.py snapshot \
  --state-dir "$STATE" --target-address "$TARGET_IP" --label before --out "$STATE/reports/pg_before.json"
python3 -B load/pg_apm_common.py grafana \
  --state-dir "$STATE" --apm-url "https://apm.local.vpc" --target-address "$TARGET_IP" --out "$STATE/reports/grafana_meta.json"

# 3. 预览计划或正式运行
python3 -B load/perf_suite/run_suite.py --state-dir "$STATE" --batch all --dry-run
python3 -B load/perf_suite/run_suite.py --state-dir "$STATE" --batch all

# 4. 压测后 PG 快照 + Prometheus/Grafana 关联 + 多轮对比汇总
python3 -B load/pg_apm_common.py snapshot \
  --state-dir "$STATE" --target-address "$TARGET_IP" --label after --out "$STATE/reports/pg_after.json"
python3 -B load/pg_apm_common.py correlate \
  --state-dir "$STATE" --apm-url "https://apm.local.vpc" --target-address "$TARGET_IP" \
  --before "$STATE/reports/pg_before.json" --after "$STATE/reports/pg_after.json" \
  --grafana-meta "$STATE/reports/grafana_meta.json" \
  --start-utc "<start-utc>" --end-utc "<end-utc>" \
  --out "$STATE/reports/correlation.json"
python3 -B load/perf_suite/summarize_suite.py \
  --state-dir "$STATE" --compare "prev=<prev-reports-dir>"
```
