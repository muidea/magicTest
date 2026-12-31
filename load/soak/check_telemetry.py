#!/usr/bin/env python3
"""Summarize live soak telemetry without touching secrets."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True


def summarize_telemetry(state_dir: Path) -> str:
    base = state_dir / "telemetry"
    lines_out: list[str] = []
    if not base.is_dir():
        return f"MISSING telemetry dir: {base}"

    lines_out.append("FILES: " + str(sorted(p.name for p in base.iterdir())))

    live_path = base / "live_status.json"
    if live_path.is_file():
        ls = json.loads(live_path.read_text(encoding="utf-8"))
        lines_out.append(
            f"LIVE_STATUS: pid={ls.get('pid')} state={ls.get('state')} "
            f"elapsed={ls.get('elapsedSeconds')}/{ls.get('targetDurationSeconds')}s ({ls.get('progressPct')}%) "
            f"tot={ls.get('totalRequests')} avgRps={ls.get('avgRps')} "
            f"s4xx={ls.get('s4xxUnexpected')} s5xx={ls.get('s5xxUnexpected')} "
            f"transport={ls.get('transportErrors')} ssi={ls.get('ssiConflicts')} nonSsi={ls.get('nonSsiAppErrors')} "
            f"tokRefresh={ls.get('tokenRefreshes')}/{ls.get('tokenRefreshFailures')} "
            f"pulses={ls.get('pulsesCompleted')} abort={ls.get('abortReason')}"
        )

    samples_path = base / "samples.jsonl"
    samples = [json.loads(l) for l in samples_path.read_text(encoding="utf-8").splitlines() if l.strip()] if samples_path.exists() else []
    lines_out.append(f"SAMPLES_COUNT={len(samples)}")
    for d in samples[-3:]:
        p = d.get("prometheus") or {}
        h = d.get("host") or {}
        cs = h.get("containers") or {}
        lines_out.append(
            f"  {d.get('label')} {d.get('utc')} "
            f"cpu%={p.get('hostCpuPct')} mem%={p.get('hostMemPct')} load1={p.get('hostLoad1')} "
            f"p95ms={p.get('traefikP95Ms')} p99ms={p.get('traefikP99Ms')} "
            f"gw5xx={p.get('traefikGw5xx5m')} deadlocks={p.get('pgDeadlocksTotal')} "
            f"diskGB={round((h.get('rootFreeBytes') or 0)/1e9, 2)} "
            + (f"pgDataGB={round(h['pgDataFreeBytes']/1e9, 2)} " if h.get("pgDataFreeBytes") is not None else "")
            + f"pgStates={h.get('pgActivityStates')} longIdle={h.get('pgLongIdleInTxCount')} "
            f"logMB={round((h.get('dockerContainerLogsBytes') or 0)/1048576, 2)} "
            f"restarts={sum(v.get('restartCount', 0) for v in cs.values())} "
            f"oom={any(v.get('oomKilled', False) for v in cs.values())} "
            f"cb={d.get('circuitBreaker')}"
        )

    buckets_path = base / "buckets.jsonl"
    buckets = [json.loads(l) for l in buckets_path.read_text(encoding="utf-8").splitlines() if l.strip()] if buckets_path.exists() else []
    tot = sum(b.get("total", 0) for b in buckets)
    ok = sum(b.get("ok", 0) for b in buckets)
    dur = sum(b.get("durationS", 60) for b in buckets)
    s429 = sum(v.get("s429Exp", 0) for b in buckets for v in (b.get("byGroup") or {}).values())
    s4 = sum(v.get("s4xxUnexp", 0) for b in buckets for v in (b.get("byGroup") or {}).values())
    s5 = sum(v.get("s5xxUnexp", 0) for b in buckets for v in (b.get("byGroup") or {}).values())
    err = sum(v.get("err", 0) for b in buckets for v in (b.get("byGroup") or {}).values())
    ssi = sum(v.get("ssi", 0) for b in buckets for v in (b.get("byGroup") or {}).values())
    lines_out.append(
        f"BUCKETS_COUNT={len(buckets)} tot={tot} ok={ok} avgRps={round(tot/max(dur, 1), 2)} "
        f"s429={s429} s4xx={s4} s5xx={s5} err={err} ssi={ssi}"
    )

    rec_path = base / "reconcile.jsonl"
    recs = [json.loads(l) for l in rec_path.read_text(encoding="utf-8").splitlines() if l.strip()] if rec_path.exists() else []
    passed = sum(1 for r in recs if r.get("allPassed"))
    lines_out.append(f"RECONCILE_COUNT={len(recs)} passed={passed}/{len(recs)}")

    err_path = base / "error_samples.jsonl"
    if err_path.exists():
        elines = [l for l in err_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        lines_out.append(f"ERROR_SAMPLES_COUNT={len(elines)}")
        for l in elines[-5:]:
            lines_out.append("  " + l[:260])
    else:
        lines_out.append("ERROR_SAMPLES_COUNT=0")
    return "\n".join(lines_out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    print(summarize_telemetry(args.state_dir.expanduser().resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
