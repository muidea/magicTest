#!/usr/bin/env python3
"""Aggregate soak telemetry into acceptance gate evaluations, linear regression slopes, disk projections, and Markdown report."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

sys.dont_write_bytecode = True

GO_CORE_CONTAINERS = ("traefik", "magicgateway", "magicpanel", "magiccas", "magicbase", "magicfile")
ALL_CONTAINERS = (
    "traefik", "magicwebportal", "magicpanel", "magicgateway", "magiccas", "magicbase", "magicfile",
    "postgres", "prometheus", "grafana", "cadvisor", "node-exporter", "postgres-exporter",
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s:
            out.append(json.loads(s))
    return out


def _linear_slope_per_hour(points: list[tuple[float, float]]) -> float | None:
    if len(points) < 2:
        return None
    n = float(len(points))
    xs = [p[0] / 3600.0 for p in points]
    ys = [p[1] for p in points]
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    return round(slope, 3)


def analyze(state_dir: Path) -> dict[str, Any]:
    tel_dir = state_dir / "telemetry"
    summary = json.loads((tel_dir / "run_summary.json").read_text(encoding="utf-8"))
    subwins = _read_jsonl(tel_dir / "subwindows_10s.jsonl")
    buckets = _read_jsonl(tel_dir / "buckets.jsonl")
    samples = _read_jsonl(tel_dir / "samples.jsonl")
    reconciles = _read_jsonl(tel_dir / "reconcile.jsonl")

    steady_subs = [w for w in subwins if not w.get("isPulse")]
    dur = float(summary.get("elapsedSeconds") or 0.0)
    # Use first 30m & last 30m if run >= 1h, else first third & last third
    if dur >= 3600:
        first_w = [w for w in steady_subs if float(w["tRelS"]) <= 1800]
        last_w = [w for w in steady_subs if float(w["tRelS"]) >= (dur - 1800)]
    else:
        split = max(1, len(steady_subs) // 3)
        first_w = steady_subs[:split]
        last_w = steady_subs[-split:]

    def avg_metric(items: list[dict[str, Any]], key: str) -> float | None:
        vals = [w["latencyMs"][key] for w in items if (w.get("latencyMs") or {}).get(key) is not None]
        return round(sum(vals) / len(vals), 3) if vals else None

    first_p95, last_p95 = avg_metric(first_w, "p95"), avg_metric(last_w, "p95")
    first_p99, last_p99 = avg_metric(first_w, "p99"), avg_metric(last_w, "p99")
    p95_drift_pct = round(((last_p95 - first_p95) / first_p95) * 100.0, 2) if (first_p95 and last_p95) else None
    p99_drift_pct = round(((last_p99 - first_p99) / first_p99) * 100.0, 2) if (first_p99 and last_p99) else None

    # Pulse recovery analysis
    baseline_p99 = avg_metric(steady_subs, "p99") or 10.0
    pulse_details = []
    for p in summary.get("pulses") or []:
        s_rel = float(p.get("startRelS") or 0)
        e_rel = float(p.get("endRelS") or (s_rel + 30))
        during = [w for w in subwins if s_rel - 2 <= float(w["tRelS"]) <= e_rel + 12]
        after = [w for w in steady_subs if e_rel < float(w["tRelS"]) <= e_rel + 120]
        peak_rps = max((w["rps"] for w in during), default=0.0)
        gw_429 = sum((w.get("byGroup") or {}).get("D_BURST", {}).get("s429Exp", 0) for w in during) + sum(
            w.get("s429Expected", 0) - (w.get("byGroup") or {}).get("D_BURST", {}).get("s429Exp", 0) for w in during
        )
        gw_200 = sum((w.get("byGroup") or {}).get("D_BURST", {}).get("ok", 0) for w in during)
        gw_5xx = sum((w.get("byGroup") or {}).get("D_BURST", {}).get("s5xxUnexp", 0) for w in during)
        # Recovery time: first post-pulse steady window <= max(baseline_p99 * 1.5, baseline_p99 + 10)
        rec_s = 0.0
        for w in after:
            wp99 = (w.get("latencyMs") or {}).get("p99") or 0.0
            if wp99 <= max(baseline_p99 * 1.5, baseline_p99 + 10.0):
                rec_s = round(max(0.0, float(w["tRelS"]) - e_rel), 1)
                break
        else:
            rec_s = 999.0 if after else 0.0
        pulse_details.append({
            "pulseIndex": p["pulseIndex"],
            "targetGwService": p["targetGwService"],
            "peakRps": peak_rps,
            "gwBurstOk": gw_200,
            "gwBurst429": gw_429,
            "gwBurst5xx": gw_5xx,
            "recoverySeconds": rec_s,
        })

    # Memory & Host CPU from samples
    t0_s = samples[0]["ts"] if samples else 0.0
    warmup_cutoff = t0_s + (1800.0 if dur >= 3600 else 0.0)
    post_warmup = [s for s in samples if s["ts"] >= warmup_cutoff]
    if len(post_warmup) < 2 and len(samples) >= 2:
        post_warmup = samples[1:]

    mem_analysis: dict[str, Any] = {}
    max_go_slope = 0.0
    for cname in ALL_CONTAINERS:
        pts_all = [
            (s["ts"] - t0_s, float(s["prometheus"]["containerMemMiB"][cname]))
            for s in samples
            if cname in ((s.get("prometheus") or {}).get("containerMemMiB") or {})
        ]
        pts_warm = [
            (s["ts"] - t0_s, float(s["prometheus"]["containerMemMiB"][cname]))
            for s in post_warmup
            if cname in ((s.get("prometheus") or {}).get("containerMemMiB") or {})
        ]
        slope = _linear_slope_per_hour(pts_warm if len(pts_warm) >= 2 else pts_all)
        if cname in GO_CORE_CONTAINERS and slope is not None:
            max_go_slope = max(max_go_slope, slope)
        mem_analysis[cname] = {
            "startMiB": round(pts_all[0][1], 2) if pts_all else None,
            "endMiB": round(pts_all[-1][1], 2) if pts_all else None,
            "maxMiB": round(max(p[1] for p in pts_all), 2) if pts_all else None,
            "slopeMiBPerHour": slope,
        }

    cpu_vals = [s["prometheus"]["hostCpuPct"] for s in samples[1:] if s["prometheus"].get("hostCpuPct") is not None]
    avg_cpu = round(sum(cpu_vals) / len(cpu_vals), 2) if cpu_vals else None
    peak_cpu = round(max(cpu_vals), 2) if cpu_vals else None

    # Disk, DB, logs projection
    disk_pts = [(s["ts"] - t0_s, float(s["host"]["rootUsedBytes"]) / (1024**2)) for s in samples if s.get("host", {}).get("rootUsedBytes") is not None]
    db_pts = [
        (
            s["ts"] - t0_s,
            sum(
                float(v)
                for k, v in (s["host"]["pgDbSizesBytes"] or {}).items()
                if k == "magicplatform_db" or (k.startswith("ns_") and k.endswith("_apps"))
            ) / (1024**2),
        )
        for s in samples if s.get("host", {}).get("pgDbSizesBytes")
    ]
    log_pts = [(s["ts"] - t0_s, float(s["host"]["dockerContainerLogsBytes"]) / (1024**2)) for s in samples if s.get("host", {}).get("dockerContainerLogsBytes") is not None]

    disk_slope_mib_h = _linear_slope_per_hour(disk_pts) or 0.0
    db_slope_mib_h = _linear_slope_per_hour(db_pts) or 0.0
    log_slope_mib_h = _linear_slope_per_hour(log_pts) or 0.0

    last_host = samples[-1]["host"] if samples else {}
    root_total_gib = round(float(last_host.get("rootTotalBytes") or 0) / (1024**3), 2)
    root_free_gib = round(float(last_host.get("rootFreeBytes") or 0) / (1024**3), 2)
    root_used_gib = round(float(last_host.get("rootUsedBytes") or 0) / (1024**3), 2)
    proj_24h_used_gib = round(root_used_gib + max(0.0, disk_slope_mib_h) * 24.0 / 1024.0, 2)
    proj_24h_pct = round((proj_24h_used_gib / root_total_gib) * 100.0, 2) if root_total_gib > 0 else None
    proj_7d_used_gib = round(root_used_gib + max(0.0, disk_slope_mib_h) * 168.0 / 1024.0, 2)
    proj_7d_pct = round((proj_7d_used_gib / root_total_gib) * 100.0, 2) if root_total_gib > 0 else None

    pg_data_pts = [
        (s["ts"] - t0_s, float(s["host"]["pgDataUsedBytes"]) / (1024**2))
        for s in samples
        if s.get("host", {}).get("pgDataUsedBytes") is not None
    ]
    pg_data_mount = last_host.get("pgDataMount")
    pg_data_total_gib = round(float(last_host["pgDataTotalBytes"]) / (1024**3), 2) if last_host.get("pgDataTotalBytes") is not None else None
    pg_data_used_gib = round(float(last_host["pgDataUsedBytes"]) / (1024**3), 2) if last_host.get("pgDataUsedBytes") is not None else None
    pg_data_free_gib = round(float(last_host["pgDataFreeBytes"]) / (1024**3), 2) if last_host.get("pgDataFreeBytes") is not None else None
    pg_data_slope_mib_h = (_linear_slope_per_hour(pg_data_pts) or 0.0) if pg_data_pts else None
    proj_7d_pg_data_used_gib = (
        round(pg_data_used_gib + max(0.0, pg_data_slope_mib_h) * 168.0 / 1024.0, 2)
        if pg_data_used_gib is not None and pg_data_slope_mib_h is not None
        else None
    )
    proj_7d_pg_data_pct = (
        round((proj_7d_pg_data_used_gib / pg_data_total_gib) * 100.0, 2)
        if proj_7d_pg_data_used_gib is not None and pg_data_total_gib and pg_data_total_gib > 0
        else None
    )

    max_restarts = max(
        (int(info.get("restartCount") or 0) for s in samples for info in (s.get("host", {}).get("containers") or {}).values()),
        default=0,
    )
    any_oom = any(
        bool(info.get("oomKilled")) for s in samples for info in (s.get("host", {}).get("containers") or {}).values()
    )
    max_deadlocks = max((int(s["prometheus"].get("pgDeadlocksTotal") or 0) for s in samples), default=0)
    max_idle_tx = max((int((s["host"].get("pgActivityStates") or {}).get("idle in transaction", 0)) for s in samples), default=0)
    final_idle_tx = int((last_host.get("pgActivityStates") or {}).get("idle in transaction", 0))
    has_long_idle_metric = any("pgLongIdleInTxCount" in (s.get("host") or {}) for s in samples)
    if has_long_idle_metric:
        max_long_idle_tx: int | None = max((int((s.get("host") or {}).get("pgLongIdleInTxCount") or 0) for s in samples), default=0)
        gate_idle_tx_ok = max_long_idle_tx == 0
    else:
        max_long_idle_tx = None
        gate_idle_tx_ok = final_idle_tx == 0
    last_tuples = (last_host.get("pgAppsTuples") or {})

    # Reconcile summary
    rec_total = len(reconciles)
    rec_passed = sum(1 for r in reconciles if r.get("allPassed"))
    rec_failures = [f for r in reconciles for f in (r.get("failures") or [])]
    final_rec_err = summary.get("finalReconcileError")
    if final_rec_err:
        err_entry = str(final_rec_err)
        if err_entry not in rec_failures:
            rec_failures.append(err_entry)
    final_rec_ok = (summary.get("finalReconcilePassed") is not False) and not bool(final_rec_err)

    final_cb = summary.get("finalCircuitBreaker") or {}
    any_sample_cb_abort = any(bool((s.get("circuitBreaker") or {}).get("abort")) for s in samples)
    final_cb_ok = (
        not bool(final_cb.get("abort"))
        and not bool(final_cb.get("error"))
        and not any_sample_cb_abort
    )

    unexp_4xx_pct = (summary["s4xxUnexpected"] / max(1, summary["totalRequests"])) * 100.0
    ssi_conflicts = int(summary.get("ssiConflicts") or 0)
    ssi_rate_pct = round((ssi_conflicts / max(1, summary["totalRequests"])) * 100.0, 4)
    non_ssi_app_err = int(summary.get("nonSsiAppErrors", summary.get("appErrors", 0)))
    gate_err = (
        summary["s5xxUnexpected"] == 0
        and summary.get("transportErrors", 0) == 0
        and non_ssi_app_err == 0
        and unexp_4xx_pct < 0.01
        and ssi_rate_pct < 0.10
        and max_restarts == 0
        and not any_oom
    )
    gate_consistency = rec_total > 0 and rec_passed == rec_total and final_rec_ok
    gate_perf = (
        (p95_drift_pct is None or p95_drift_pct <= 20.0)
        and (p99_drift_pct is None or p99_drift_pct <= 20.0)
        and all(p["recoverySeconds"] <= 60.0 for p in pulse_details)
    )
    gate_resources = (
        max_go_slope < 5.0
        and max_deadlocks == 0
        and gate_idle_tx_ok
        and final_cb_ok
        and (proj_24h_pct is None or proj_24h_pct < 80.0)
    )

    return {
        "summary": summary,
        "steadyPerf": {
            "steadySubwindows": len(steady_subs),
            "firstP95Ms": first_p95,
            "lastP95Ms": last_p95,
            "p95DriftPct": p95_drift_pct,
            "firstP99Ms": first_p99,
            "lastP99Ms": last_p99,
            "p99DriftPct": p99_drift_pct,
            "baselineP99Ms": baseline_p99,
        },
        "pulses": pulse_details,
        "reconcile": {
            "passes": rec_total,
            "allPassedCount": rec_passed,
            "failures": rec_failures,
        },
        "resources": {
            "hostCpuAvgPct": avg_cpu,
            "hostCpuPeakPct": peak_cpu,
            "rootTotalGiB": root_total_gib,
            "rootUsedGiB": root_used_gib,
            "rootFreeGiB": root_free_gib,
            "diskSlopeMiBPerHour": disk_slope_mib_h,
            "pgDbSlopeMiBPerHour": db_slope_mib_h,
            "dockerLogSlopeMiBPerHour": log_slope_mib_h,
            "projected24hUsedGiB": proj_24h_used_gib,
            "projected24hUsedPct": proj_24h_pct,
            "projected7dUsedGiB": proj_7d_used_gib,
            "projected7dUsedPct": proj_7d_pct,
            "pgDataMount": pg_data_mount,
            "pgDataTotalGiB": pg_data_total_gib,
            "pgDataUsedGiB": pg_data_used_gib,
            "pgDataFreeGiB": pg_data_free_gib,
            "pgDataSlopeMiBPerHour": pg_data_slope_mib_h,
            "projected7dPgDataUsedGiB": proj_7d_pg_data_used_gib,
            "projected7dPgDataUsedPct": proj_7d_pg_data_pct,
            "maxRestarts": max_restarts,
            "anyOom": any_oom,
            "maxPgDeadlocks": max_deadlocks,
            "maxPgIdleInTx": max_idle_tx,
            "finalPgIdleInTx": final_idle_tx,
            "maxPgLongIdleInTx": max_long_idle_tx,
            "finalPgTuples": last_tuples,
            "finalPgTopTables": last_host.get("pgTopTables") or [],
            "containersMemory": mem_analysis,
            "maxGoMemSlopeMiBPerHour": max_go_slope,
        },
        "gates": {
            "zeroErrorAndRestart": gate_err,
            "dataConsistency": gate_consistency,
            "noPerfDegradation": gate_perf,
            "noResourceLeak": gate_resources,
            "overallGo": bool(gate_err and gate_consistency and gate_perf and gate_resources and final_cb_ok and not summary.get("aborted")),
        },
    }


def render_markdown(rep: dict[str, Any], phase_label: str) -> str:
    s = rep["summary"]
    sp = rep["steadyPerf"]
    res = rep["resources"]
    g = rep["gates"]
    rec = rep["reconcile"]
    if float(s.get("elapsedSeconds") or 0.0) >= 43200.0:
        verdict = "**GO（通过全部长期稳定性验收门禁）**" if g["overallGo"] else "**NO-GO（存在未达标门禁项，需排查分析）**"
    else:
        verdict = "**GO（通过全部校准门槛，可放行 Phase 2 12–24h 无人值守长跑）**" if g["overallGo"] else "**NO-GO（存在未达标门禁项，需排查后再进入 Phase 2）**"

    ssi_conflicts = int(s.get("ssiConflicts") or 0)
    ssi_rate_pct = (ssi_conflicts / max(1, s["totalRequests"])) * 100.0
    non_ssi_app_err = int(s.get("nonSsiAppErrors", s.get("appErrors", 0)))
    long_tx_label = (
        f"长事务(>10s) `{res['maxPgLongIdleInTx']}`（瞬时在途峰值 `{res['maxPgIdleInTx']}`）"
        if res.get("maxPgLongIdleInTx") is not None
        else f"终态未提交事务 `{res.get('finalPgIdleInTx', res['maxPgIdleInTx'])}`（瞬时在途峰值 `{res['maxPgIdleInTx']}`）"
    )
    lines = [
        f"# 平台长期稳定性测试（{phase_label}）验证报告",
        "",
        f"> **测试对象**：`{rep.get('targetLabel', '<base-url> (<target-address>)')}`  ",
        f"> **执行时间**：`{s['startedAtUtc']}` ~ `{s['finishedAtUtc']}`（实测耗时 `{s['elapsedSeconds']:.1f} s`，规模倍率 `{s['scale']}×`）  ",
        f"> **综合结论**：{verdict}",
        "",
        "---",
        "",
        "## 1. 验收红线判定总览（Pass / Fail Gates）",
        "",
        "| 验收门禁 | 实测指标 | 判定结果 |",
        "| :--- | :--- | :---: |",
        f"| **1. 零错误与零重启** | 非预期 `5xx={s['s5xxUnexpected']}`, 传输错 `{s.get('transportErrors',0)}`, 非SSI业务错 `{non_ssi_app_err}`, PG SSI冲突 `{ssi_conflicts}` (`{ssi_rate_pct:.4f}%`, `<0.10%`), 非预期 `4xx={s['s4xxUnexpected']}`, 重启 `{res['maxRestarts']}`, OOM `{res['anyOom']}` | {'PASS' if g['zeroErrorAndRestart'] else 'FAIL'} |",
        f"| **2. 业务数据 100% 一致** | 对账轮次 `{rec['allPassedCount']}/{rec['passes']}` 全通过，失败条目 `{len(rec['failures'])}` | {'PASS' if g['dataConsistency'] else 'FAIL'} |",
        f"| **3. 无性能退化** | 首末段 P95 漂移 `{sp['p95DriftPct']}%` (`{sp['firstP95Ms']}→{sp['lastP95Ms']} ms`)，P99 漂移 `{sp['p99DriftPct']}%` (`{sp['firstP99Ms']}→{sp['lastP99Ms']} ms`)，突发最大恢复时间 `{max((p['recoverySeconds'] for p in rep['pulses']), default=0)} s` | {'PASS' if g['noPerfDegradation'] else 'FAIL'} |",
        f"| **4. 无资源泄漏** | Go 核心容器最大内存斜率 `{res['maxGoMemSlopeMiBPerHour']} MiB/h`（阈值 `<5`），PG 死锁 `{res['maxPgDeadlocks']}`，{long_tx_label}，24h 磁盘外推 `{res['projected24hUsedPct']}%`（`<80%`） | {'PASS' if g['noResourceLeak'] else 'FAIL'} |",
        "",
        "---",
        "",
        "## 2. 业务吞吐、读写比与分场景统计",
        "",
        f"- **总请求量**：`{s['totalRequests']:,}`，平均总吞吐 **`{s['avgRps']} RPS`**（读 `{s['readRequests']:,}` [`{s['readRequests']/max(1,s['totalRequests'])*100:.1f}%`] : 写/动作 `{s['writeRequests']:,}` [`{s['writeRequests']/max(1,s['totalRequests'])*100:.1f}%`]）。",
        f"- **HTTP 2xx 成功**：`{s['okRequests']:,}`；**计划内限流 `HTTP 429`**：`{s['s429Expected']:,}`；**PG SSI 冲突 (`code:19`)**：`{ssi_conflicts}`（`{ssi_rate_pct:.4f}%`）；**CAS Token 刷新**：`{s['tokenRefreshes']}` 次成功 / `{s['tokenRefreshFailures']}` 次失败。",
        "",
        "| 分组 | 请求总量 | 成功 (`2xx`) | 计划内 `429` | 非预期 `4xx` | 非预期 `5xx` | PG SSI冲突 | 其它错 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for grp, st in sorted((s.get("byGroup") or {}).items()):
        ssi_g = int(st.get("ssi", 0))
        oth_g = max(0, int(st.get("err", 0)) - ssi_g)
        lines.append(f"| `{grp}` | {st['total']:,} | {st['ok']:,} | {st['s429Exp']:,} | {st['s4xxUnexp']} | {st['s5xxUnexp']} | {ssi_g} | {oth_g} |")

    lines.extend([
        "",
        "---",
        "",
        "## 3. 突发脉冲与 Gateway 默认配额表现",
        "",
        "| 脉冲序号 | 轮询 Gateway 服务 | 峰值综合 RPS | Gateway 2xx | Gateway 429 | Gateway 5xx | 恢复稳态耗时 (s) |",
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for p in rep["pulses"]:
        lines.append(f"| #{p['pulseIndex']} | `{p['targetGwService']}` | {p['peakRps']} | {p['gwBurstOk']} | {p['gwBurst429']} | {p['gwBurst5xx']} | {p['recoverySeconds']} |")

    lines.extend([
        "",
        "---",
        "",
        "## 4. 主机 CPU、容器内存斜率与 PostgreSQL / 磁盘增长外推",
        "",
        f"- **Host CPU**：均值 **`{res['hostCpuAvgPct']}%`**，峰值 **`{res['hostCpuPeakPct']}%`**（目标稳态档位 `25%–40%`）。",
        f"- **磁盘与增速外推**：当前 `/` 已用 `{res['rootUsedGiB']} / {res['rootTotalGiB']} GiB`（剩余 `{res['rootFreeGiB']} GiB`）；整机磁盘增速 `{res['diskSlopeMiBPerHour']} MiB/h`，PG 数据库合计增速 `{res['pgDbSlopeMiBPerHour']} MiB/h`，Docker 容器日志增速 `{res['dockerLogSlopeMiBPerHour']} MiB/h`；外推 **24 小时后 `/` 占用 `{res['projected24hUsedGiB']} GiB`（`{res['projected24hUsedPct']}%`）**、**7 天后 `/` 占用 `{res.get('projected7dUsedGiB')} GiB`（`{res.get('projected7dUsedPct')}%`）**。",
        *(
            [
                f"- **PG 数据分区（`{res['pgDataMount']}`）**：已用 `{res['pgDataUsedGiB']} / {res['pgDataTotalGiB']} GiB`（剩余 `{res['pgDataFreeGiB']} GiB`），增速 `{res['pgDataSlopeMiBPerHour']} MiB/h`，外推 **7 天后占用 `{res['projected7dPgDataUsedGiB']} GiB`（`{res['projected7dPgDataUsedPct']}%`）**。"
            ]
            if res.get("pgDataTotalGiB") is not None
            else []
        ),
        f"- **PG 应用库元组统计（末次快照）**：`n_live_tup={res['finalPgTuples'].get('live')}`、`n_dead_tup={res['finalPgTuples'].get('dead')}`、`autovacuum_count={res['finalPgTuples'].get('autovacuumCount')}`。",
        "",
        "| 容器名称 | 初始内存 (MiB) | 结束内存 (MiB) | 峰值内存 (MiB) | 线性趋势斜率 (MiB/h) |",
        "| :--- | :---: | :---: | :---: | :---: |",
    ])
    for cname in ALL_CONTAINERS:
        m = res["containersMemory"].get(cname) or {}
        lines.append(f"| `{cname}` | {m.get('startMiB')} | {m.get('endMiB')} | {m.get('maxMiB')} | {m.get('slopeMiBPerHour')} |")

    if res["finalPgTopTables"]:
        lines.extend([
            "",
            "| PG 应用库 Top 表（末次快照） | 活跃行数 (`n_live_tup`) | 死元组 (`n_dead_tup`) | 总占用 (MiB) |",
            "| :--- | :---: | :---: | :---: |",
        ])
        for t in res["finalPgTopTables"]:
            lines.append(f"| `{t['table']}` | {t['live']:,} | {t['dead']:,} | {t['bytes']/(1024**2):.2f} |")

    if rec["failures"]:
        lines.extend(["", "## 5. 异常与失败明细", ""])
        for f in rec["failures"][:30]:
            lines.append(f"- `{f}`")

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--phase-label", default="Phase 1 预跑校准")
    parser.add_argument("--output-md", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    rep = analyze(state_dir)
    prov_path = state_dir / "bootstrap/soak-provision-summary.json"
    if prov_path.is_file():
        prov = json.loads(prov_path.read_text(encoding="utf-8"))
        burl = str(prov.get("baseUrl") or "").rstrip("/")
        aurl = str(prov.get("apmUrl") or "").rstrip("/")
        taddr = str(prov.get("targetAddress") or "")
        rep["targetLabel"] = f"{burl}/portal/ & {aurl}/grafana/ ({taddr})" if aurl else f"{burl}/portal/ ({taddr})"
    md = render_markdown(rep, args.phase_label)

    out_md = args.output_md or (state_dir / "reports/phase1_calibration_report.md")
    out_json = args.output_json or (state_dir / "reports/phase1_calibration_summary.json")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md, encoding="utf-8")
    out_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"gates": rep["gates"], "avgRps": rep["summary"]["avgRps"], "hostCpuAvgPct": rep["resources"]["hostCpuAvgPct"], "outputMd": str(out_md)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
