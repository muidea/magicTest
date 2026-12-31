#!/usr/bin/env python3
"""Summarize short-burst perf_suite scenario reports with optional multi-round comparisons."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

sys.dont_write_bytecode = True

DEFAULT_SCENARIOS = (
    "01-portal-static",
    "02-public-branding",
    "03-apps-runtime-read",
    "03b-apps-runtime-read-gzip",
    "04-apps-entity-read",
    "04b-apps-entity-read-c64",
    "05-gateway-device-read",
    "05b-gateway-device-read-unthrottled",
    "06-cold-tls-compare",
)


def _stage_biz_errors(stage: dict[str, Any]) -> int:
    if stage.get("bizErrorCount") is not None:
        return int(stage["bizErrorCount"])
    return sum(int(v) for v in (stage.get("businessErrorCodes") or {}).values())


def _stage_transport_errors(stage: dict[str, Any]) -> int:
    raw = stage.get("transportErrors")
    if isinstance(raw, dict):
        return sum(int(v) for v in raw.values())
    return int(raw or 0)


def _extract_scenario_summary(report_path: Path) -> dict[str, Any] | None:
    if not report_path.is_file():
        return None
    doc = json.loads(report_path.read_text(encoding="utf-8"))
    stages = doc.get("stages") or []
    if not stages:
        return None
    best = max(stages, key=lambda s: float(s.get("qps") or 0.0))
    failed_requests = sum(int(s.get("failedRequests") or 0) for s in stages)
    http_429_requests = sum(int((s.get("httpStatusCounts") or {}).get("429") or 0) for s in stages)
    biz_errors = sum(_stage_biz_errors(s) for s in stages)
    transport_errors = sum(_stage_transport_errors(s) for s in stages)
    unexpected_failures = max(0, failed_requests - http_429_requests)
    return {
        "scenario": report_path.parent.name,
        "peakQps": float(best.get("qps") or 0.0),
        "peakConcurrency": int(best.get("concurrency") or 0),
        "p50Ms": (best.get("latencyMs") or {}).get("p50"),
        "p95Ms": (best.get("latencyMs") or {}).get("p95"),
        "p99Ms": (best.get("latencyMs") or {}).get("p99"),
        "failedRequests": failed_requests,
        "http429Requests": http_429_requests,
        "bizErrors": biz_errors,
        "transportErrors": transport_errors,
        "unexpectedFailures": unexpected_failures,
        "totalRequests": sum(int(s.get("totalRequests") or 0) for s in stages),
    }


def summarize_reports(
    reports_dir: Path,
    *,
    compare_dirs: list[tuple[str, Path]] | None = None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for name in DEFAULT_SCENARIOS:
        item = _extract_scenario_summary(reports_dir / name / "report.json")
        if item is not None:
            rows.append(item)

    comparisons: dict[str, dict[str, float]] = {}
    for label, cdir in (compare_dirs or []):
        entry: dict[str, float] = {}
        for name in DEFAULT_SCENARIOS:
            item = _extract_scenario_summary(cdir / name / "report.json")
            if item is not None:
                entry[name] = item["peakQps"]
        if entry:
            comparisons[label] = entry

    return {
        "reportsDir": str(reports_dir),
        "scenarios": rows,
        "comparisons": comparisons,
    }


def render_markdown(summary: dict[str, Any], title: str = "短时阶梯性能压测汇总") -> str:
    comp_labels = list((summary.get("comparisons") or {}).keys())
    header = "| 场景 | 峰值 QPS | 并发 | P50 (ms) | P95 (ms) | P99 (ms) | 非预期失败/总请求 |"
    sep = "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |"
    for lbl in comp_labels:
        header += f" {lbl} 峰值 |"
        sep += " :---: |"
    lines = [f"# {title}", "", header, sep]
    for r in summary.get("scenarios") or []:
        unexp = r.get("unexpectedFailures", r["failedRequests"])
        c429 = int(r.get("http429Requests") or 0)
        fail_cell = f"{unexp}/{r['totalRequests']} (429: {c429})" if c429 > 0 else f"{unexp}/{r['totalRequests']}"
        line = (
            f"| `{r['scenario']}` | {r['peakQps']:.2f} | c={r['peakConcurrency']} | "
            f"{r['p50Ms']} | {r['p95Ms']} | {r['p99Ms']} | {fail_cell} |"
        )
        for lbl in comp_labels:
            prev = summary["comparisons"][lbl].get(r["scenario"])
            line += f" {prev:.2f} |" if prev is not None else " - |"
        lines.append(line)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--compare", action="append", default=[], help="Optional LABEL=REPORTS_DIR pair")
    parser.add_argument("--title", default="短时阶梯性能压测汇总")
    parser.add_argument("--output-md", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    reports_dir = state_dir / "reports"
    comp: list[tuple[str, Path]] = []
    for raw in args.compare:
        if "=" not in raw:
            raise ValueError(f"--compare requires LABEL=PATH, got {raw!r}")
        lbl, p = raw.split("=", 1)
        comp.append((lbl.strip(), Path(p).expanduser().resolve()))

    summary = summarize_reports(reports_dir, compare_dirs=comp)
    md = render_markdown(summary, title=args.title)

    out_md = args.output_md or (reports_dir / "suite_summary.md")
    out_json = args.output_json or (reports_dir / "suite_summary.json")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md, encoding="utf-8")
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"scenarios": len(summary["scenarios"]), "outputMd": str(out_md)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
