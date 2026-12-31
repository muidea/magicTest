#!/usr/bin/env python3
"""Gzip keep-alive probe for apps runtime read endpoint (reuses load.apm_client)."""
from __future__ import annotations

import argparse
import gzip
import http.client
import json
import math
from pathlib import Path
import sys
import threading
import time
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.apm_client import _SniHTTPSConnection, build_ssl_context, read_private_secret  # noqa: E402
from load.run_load import _extract_biz_error  # noqa: E402


def _pct(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = (len(sorted_vals) - 1) * (p / 100.0)
    lo, hi = math.floor(idx), math.ceil(idx)
    if lo == hi:
        return round(sorted_vals[lo], 3)
    return round(sorted_vals[lo] * (1.0 - (idx - lo)) + sorted_vals[hi] * (idx - lo), 3)


def run_stage(
    url: str,
    target_address: str,
    ca_file: str | None,
    trust_leaf: bool,
    token: str,
    workers: int,
    duration: float,
) -> dict:
    parsed = urlsplit(url)
    path = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ctx = build_ssl_context(ca_file=ca_file, trust_leaf=trust_leaf) if parsed.scheme == "https" else None
    stop_at = time.monotonic() + duration
    lock = threading.Lock()
    lats: list[float] = []
    wire_bytes: list[int] = []
    http200_cnt = biz_ok_cnt = biz_err_cnt = fail_cnt = 0
    statuses: dict[str, int] = {}
    t0 = time.time()

    def worker() -> None:
        nonlocal http200_cnt, biz_ok_cnt, biz_err_cnt, fail_cnt
        conn: http.client.HTTPConnection | None = None
        w_lats: list[float] = []
        w_bytes: list[int] = []
        w_200 = w_biz_ok = w_biz_err = w_fail = 0
        w_st: dict[str, int] = {}
        try:
            while time.monotonic() < stop_at:
                s = time.monotonic()
                try:
                    if conn is None:
                        if parsed.scheme == "https":
                            conn = _SniHTTPSConnection(
                                target_address, parsed.hostname or target_address, port, context=ctx, timeout=15.0
                            )
                        else:
                            conn = http.client.HTTPConnection(target_address, port=port, timeout=15.0)
                    conn.request("GET", path, headers={
                        "Host": parsed.netloc,
                        "Accept": "application/json",
                        "Accept-Encoding": "gzip",
                        "Authorization": f"Bearer {token}",
                    })
                    resp = conn.getresponse()
                    raw = resp.read()
                    w_lats.append((time.monotonic() - s) * 1000.0)
                    w_st[str(resp.status)] = w_st.get(str(resp.status), 0) + 1
                    if resp.status == 200:
                        w_200 += 1
                        w_bytes.append(len(raw))
                        try:
                            dec = gzip.decompress(raw) if resp.getheader("Content-Encoding") == "gzip" else raw
                            if _extract_biz_error(dec, mode="auto") is not None:
                                w_biz_err += 1
                            else:
                                w_biz_ok += 1
                        except Exception:
                            w_biz_err += 1
                    else:
                        w_fail += 1
                except Exception:
                    w_fail += 1
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        with lock:
            lats.extend(w_lats)
            wire_bytes.extend(w_bytes)
            http200_cnt += w_200
            biz_ok_cnt += w_biz_ok
            biz_err_cnt += w_biz_err
            fail_cnt += w_fail
            for k, v in w_st.items():
                statuses[k] = statuses.get(k, 0) + v

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    t_mono0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = max(0.001, time.monotonic() - t_mono0)
    t1 = time.time()
    lats.sort()
    return {
        "concurrency": workers,
        "startTimestamp": round(t0, 3),
        "endTimestamp": round(t1, 3),
        "totalRequests": http200_cnt + fail_cnt,
        "http200Requests": http200_cnt,
        "successfulRequests": biz_ok_cnt,
        "bizErrorCount": biz_err_cnt,
        "failedRequests": fail_cnt + biz_err_cnt,
        "httpStatusCounts": statuses,
        "rawHttp200Qps": round(http200_cnt / elapsed, 3),
        "qps": round(biz_ok_cnt / elapsed, 3),
        "avgWireBytes": round(sum(wire_bytes) / len(wire_bytes), 1) if wire_bytes else 0.0,
        "latencyMs": {
            "min": round(lats[0], 3) if lats else None,
            "avg": round(sum(lats) / len(lats), 3) if lats else None,
            "p50": _pct(lats, 50),
            "p90": _pct(lats, 90),
            "p95": _pct(lats, 95),
            "p99": _pct(lats, 99),
            "max": round(lats[-1], 3) if lats else None,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--concurrency", default="8,16,32")
    parser.add_argument("--duration", type=float, default=20.0)
    parser.add_argument("--settle-seconds", type=float, default=15.0)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    meta = json.loads((state_dir / "runs/meta.json").read_text(encoding="utf-8"))
    url = f"{str(meta['baseUrl']).rstrip('/')}/api/v1/apps/application/runtimes/chess-room-booking?deploymentId={meta['crbDeploymentId']}"
    token = read_private_secret(state_dir / "secrets/crb-perf-read.token", max_bytes=16384, label="bearer")
    out_dir = args.output or (state_dir / "reports/03b-apps-runtime-read-gzip")
    out_dir.mkdir(parents=True, exist_ok=True)

    levels = [int(x.strip()) for x in args.concurrency.split(",") if x.strip()]
    stages = []
    for idx, c in enumerate(levels):
        if idx > 0 and args.settle_seconds > 0:
            time.sleep(args.settle_seconds)
        res = run_stage(
            url,
            str(meta["targetAddress"]),
            meta.get("caFile"),
            bool(meta.get("trustLeaf", False)),
            token,
            c,
            args.duration,
        )
        print(
            f"03b c={c}: ok={res['successfulRequests']}/{res['totalRequests']} "
            f"bizErr={res['bizErrorCount']} QPS={res['qps']} p95={res['latencyMs']['p95']} "
            f"avgWireBytes={res['avgWireBytes']}",
            flush=True,
        )
        stages.append(res)

    doc = {"url": url, "acceptEncoding": "gzip", "bodyCheck": "auto", "stages": stages}
    (out_dir / "report.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
