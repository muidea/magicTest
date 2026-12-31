#!/usr/bin/env python3
"""Shared PostgreSQL snapshot/diff and Prometheus/Grafana correlation utilities."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[1]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.apm_client import (  # noqa: E402
    PrometheusClient,
    _SniHTTPSConnection,
    build_ssl_context,
    read_private_secret,
)

DEFAULT_PLATFORM_DB = "magicplatform_db"
_SECRET_RE = re.compile(r"(?<![A-Za-z0-9_])sk_[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]{8,}=*")
_BASIC_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/]{8,}=*")


def redact_secrets(text: str) -> str:
    """Redact API keys and Bearer/Basic auth headers without mangling snake_case identifiers."""
    redacted = _SECRET_RE.sub("sk_<REDACTED>", text)
    redacted = _BEARER_RE.sub("Bearer <REDACTED>", redacted)
    return _BASIC_RE.sub("Basic <REDACTED>", redacted)


def _parse_iso_utc(value: str) -> datetime:
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def run_remote_bash(
    host: str,
    ssh_pw: str,
    script: str,
    *,
    user: str = "root",
    timeout: int = 60,
) -> str:
    """Execute a bash script on a remote host via SSH using pexpect (lazy import)."""
    try:
        import pexpect  # type: ignore
    except ImportError as exc:
        raise RuntimeError("pexpect is required for SSH operations; install pexpect on the runner host") from exc

    b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
    remote_cmd = f"echo {b64} | base64 -d | bash"
    child = pexpect.spawn(
        "ssh",
        [
            "-o", "StrictHostKeyChecking=no",
            "-o", "PubkeyAuthentication=no",
            "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=10",
            f"{user}@{host}",
            remote_cmd,
        ],
        timeout=timeout,
        encoding="utf-8",
        codec_errors="replace",
        maxread=2 * 1024 * 1024,
    )
    try:
        idx = child.expect([r"[Pp]assword:", pexpect.EOF, pexpect.TIMEOUT])
        if idx == 0:
            child.sendline(ssh_pw)
            out = child.read()
        elif idx == 1:
            out = child.before or ""
        else:
            child.close(force=True)
            raise RuntimeError(f"SSH connection timed out ({user}@{host})")
        child.close()
        if child.exitstatus not in (0, None):
            raise RuntimeError(f"SSH command exited {child.exitstatus}: {redact_secrets(out[-500:])}")
        return out
    except Exception:
        child.close(force=True)
        raise


def _run_psql_json(
    host: str,
    ssh_pw: str,
    db: str,
    inner_sql: str,
    *,
    user: str = "root",
    timeout: int = 60,
) -> list[dict[str, Any]]:
    full_sql = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM ({inner_sql}) t;\n"
    b64_sql = base64.b64encode(full_sql.encode("utf-8")).decode("ascii")
    script = (
        f"echo {b64_sql} | base64 -d "
        f"| docker exec -i postgres psql -U postgres -d {db} -At -v ON_ERROR_STOP=1\n"
    )
    raw = redact_secrets(run_remote_bash(host, ssh_pw, script, user=user, timeout=timeout))
    start = raw.find("[")
    end = raw.rfind("]")
    if start != -1 and end > start:
        return json.loads(raw[start : end + 1])
    raise RuntimeError(f"Failed to parse JSON output from psql ({db}): {raw[:400]}")


def discover_pg_databases(
    host: str,
    ssh_pw: str,
    *,
    platform_db: str = DEFAULT_PLATFORM_DB,
    user: str = "root",
) -> dict[int, str]:
    """Dynamically discover platform, apps (ns_*_apps), and postgres DB OID mappings."""
    rows = _run_psql_json(
        host,
        ssh_pw,
        platform_db,
        f"""SELECT oid::bigint AS oid, datname
            FROM pg_database
            WHERE datname = '{platform_db}'
               OR datname LIKE 'ns\\_%\\_apps' ESCAPE '\\'
               OR datname = 'postgres'
            ORDER BY datname""",
        user=user,
    )
    return {int(r["oid"]): str(r["datname"]) for r in rows}


def capture_pg_snapshot(
    host: str,
    ssh_pw: str,
    *,
    platform_db: str = DEFAULT_PLATFORM_DB,
    apps_db: str | None = None,
    user: str = "root",
    label: str = "",
    stmt_limit: int = 200,
) -> dict[str, Any]:
    """Capture PostgreSQL statistics snapshot with immediate API key redaction."""
    captured_raw = run_remote_bash(host, ssh_pw, "date -u +%Y-%m-%dT%H:%M:%SZ\n", user=user)
    captured_at = captured_raw.strip().splitlines()[-1].strip()

    oid_map = discover_pg_databases(host, ssh_pw, platform_db=platform_db, user=user)
    resolved_apps_db = apps_db
    if not resolved_apps_db:
        candidates = sorted(name for name in oid_map.values() if name.startswith("ns_") and name.endswith("_apps"))
        resolved_apps_db = candidates[0] if candidates else None

    try:
        stmts = _run_psql_json(
            host,
            ssh_pw,
            platform_db,
            f"""SELECT queryid::text, dbid, userid, calls,
                       round(total_exec_time::numeric, 3) AS total_exec_time,
                       round(mean_exec_time::numeric, 3) AS mean_exec_time,
                       round(max_exec_time::numeric, 3) AS max_exec_time,
                       rows, shared_blks_hit, shared_blks_read,
                       shared_blks_dirtied, shared_blks_written,
                       temp_blks_read, temp_blks_written,
                       left(query, 400) AS query
                FROM pg_stat_statements
                ORDER BY total_exec_time DESC
                LIMIT {max(1, int(stmt_limit))}""",
            user=user,
        )
        stmts_error: str | None = None
    except Exception as exc:
        stmts = []
        stmts_error = redact_secrets(str(exc))[:300]

    db_names = [platform_db, "postgres"]
    if resolved_apps_db and resolved_apps_db not in db_names:
        db_names.append(resolved_apps_db)
    db_in = ", ".join(f"'{name}'" for name in db_names)

    def _table_stats(db: str) -> list[dict[str, Any]]:
        return _run_psql_json(
            host,
            ssh_pw,
            db,
            """SELECT schemaname, relname, seq_scan, seq_tup_read, idx_scan, idx_tup_fetch,
                      n_tup_ins, n_tup_upd, n_tup_del, n_tup_hot_upd,
                      n_live_tup, n_dead_tup, vacuum_count, autovacuum_count,
                      pg_total_relation_size(relid) AS total_bytes
               FROM pg_stat_user_tables
               ORDER BY pg_total_relation_size(relid) DESC
               LIMIT 40""",
            user=user,
        )

    counts = _run_psql_json(
        host,
        ssh_pw,
        platform_db,
        """SELECT
             (SELECT count(*) FROM core."system_OperationLog") AS operation_log,
             (SELECT count(*) FROM cas."AuthAudit") AS auth_audit,
             (SELECT count(*) FROM core."system_Totalizator") AS totalizator_rows,
             (SELECT count(*) FROM core."system_TotalizatorReservation") AS totalizator_res_rows""",
        user=user,
    )
    publications = _run_psql_json(
        host,
        ssh_pw,
        platform_db,
        """SELECT id, status, "maxQPS", "dailyQuota"
           FROM core."panel_Publication"
           ORDER BY id""",
        user=user,
    )

    snap: dict[str, Any] = {
        "label": label,
        "capturedAtUtc": captured_at,
        "platformDb": platform_db,
        "appsDb": resolved_apps_db,
        "dbOidMap": {str(k): v for k, v in oid_map.items()},
        "pg_stat_statements": stmts,
        "pg_stat_statements_error": stmts_error,
        "pg_stat_database": _run_psql_json(
            host,
            ssh_pw,
            platform_db,
            f"""SELECT datname, xact_commit, xact_rollback, blks_read, blks_hit,
                       tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
                       conflicts, temp_files, temp_bytes, deadlocks,
                       round(blk_read_time::numeric, 3) AS blk_read_time,
                       round(blk_write_time::numeric, 3) AS blk_write_time,
                       pg_database_size(datname) AS size_bytes
                FROM pg_stat_database
                WHERE datname IN ({db_in})
                ORDER BY datname""",
            user=user,
        ),
        "pg_stat_user_tables_platform": _table_stats(platform_db),
        "pg_stat_user_tables_apps": _table_stats(resolved_apps_db) if resolved_apps_db else [],
        "counts": counts,
        "publications": publications,
    }
    return json.loads(redact_secrets(json.dumps(snap, ensure_ascii=False)))


def diff_pg_snapshots(before: dict[str, Any], after: dict[str, Any], *, top_n: int = 20) -> dict[str, Any]:
    """Compute SQL, database, and table deltas between two PG snapshots (pure function)."""
    oid_map: dict[str, str] = {}
    for src in (before.get("dbOidMap") or {}, after.get("dbOidMap") or {}):
        for k, v in src.items():
            oid_map[str(k)] = str(v)

    before_stmts = {
        (str(r["queryid"]), str(r["dbid"]), str(r["userid"])): r
        for r in (before.get("pg_stat_statements") or [])
    }
    sql_diffs: list[dict[str, Any]] = []
    for a in (after.get("pg_stat_statements") or []):
        key = (str(a["queryid"]), str(a["dbid"]), str(a["userid"]))
        b = before_stmts.get(key)
        d_calls = int(a["calls"]) - (int(b["calls"]) if b else 0)
        d_total = float(a["total_exec_time"]) - (float(b["total_exec_time"]) if b else 0.0)
        d_rows = int(a["rows"]) - (int(b["rows"]) if b else 0)
        d_hit = int(a["shared_blks_hit"]) - (int(b["shared_blks_hit"]) if b else 0)
        d_read = int(a["shared_blks_read"]) - (int(b["shared_blks_read"]) if b else 0)
        d_dirt = int(a["shared_blks_dirtied"]) - (int(b["shared_blks_dirtied"]) if b else 0)
        d_temp = (
            int(a.get("temp_blks_read", 0))
            + int(a.get("temp_blks_written", 0))
            - (int(b.get("temp_blks_read", 0)) + int(b.get("temp_blks_written", 0)) if b else 0)
        )
        if d_calls > 0 or d_total > 0:
            sql_diffs.append({
                "queryid": str(a["queryid"]),
                "db": oid_map.get(str(a["dbid"]), str(a["dbid"])),
                "in_before": b is not None,
                "d_calls": d_calls,
                "d_total_ms": round(d_total, 2),
                "mean_ms": round(d_total / d_calls, 3) if d_calls > 0 else float(a.get("mean_exec_time", 0.0)),
                "max_ms": float(a.get("max_exec_time", 0.0)),
                "d_rows": d_rows,
                "d_hit": d_hit,
                "d_read": d_read,
                "d_dirt": d_dirt,
                "d_temp": d_temp,
                "query": redact_secrets(" ".join(str(a.get("query") or "").split())),
            })
    sql_diffs.sort(key=lambda x: x["d_total_ms"], reverse=True)

    before_dbs = {str(r["datname"]): r for r in (before.get("pg_stat_database") or [])}
    db_diffs: list[dict[str, Any]] = []
    for a in (after.get("pg_stat_database") or []):
        name = str(a["datname"])
        b = before_dbs.get(name, {})
        d_hit = int(a.get("blks_hit", 0)) - int(b.get("blks_hit", 0))
        d_read = int(a.get("blks_read", 0)) - int(b.get("blks_read", 0))
        db_diffs.append({
            "datname": name,
            "before_mb": round(int(b.get("size_bytes", 0)) / 1048576, 2),
            "after_mb": round(int(a.get("size_bytes", 0)) / 1048576, 2),
            "d_mb": round((int(a.get("size_bytes", 0)) - int(b.get("size_bytes", 0))) / 1048576, 2),
            "d_commits": int(a.get("xact_commit", 0)) - int(b.get("xact_commit", 0)),
            "d_rollbacks": int(a.get("xact_rollback", 0)) - int(b.get("xact_rollback", 0)),
            "d_deadlocks": int(a.get("deadlocks", 0)) - int(b.get("deadlocks", 0)),
            "d_temp_files": int(a.get("temp_files", 0)) - int(b.get("temp_files", 0)),
            "d_temp_mb": round((int(a.get("temp_bytes", 0)) - int(b.get("temp_bytes", 0))) / 1048576, 2),
            "cache_hit_pct": round(100.0 * d_hit / (d_hit + d_read), 4) if (d_hit + d_read) > 0 else 100.0,
            "d_ins": int(a.get("tup_inserted", 0)) - int(b.get("tup_inserted", 0)),
            "d_upd": int(a.get("tup_updated", 0)) - int(b.get("tup_updated", 0)),
            "d_del": int(a.get("tup_deleted", 0)) - int(b.get("tup_deleted", 0)),
        })

    def _table_deltas(key: str) -> list[dict[str, Any]]:
        bm_t = {(str(r["schemaname"]), str(r["relname"])): r for r in (before.get(key) or [])}
        rows: list[dict[str, Any]] = []
        for a in (after.get(key) or []):
            tkey = (str(a["schemaname"]), str(a["relname"]))
            b = bm_t.get(tkey)
            if not b:
                continue
            rows.append({
                "table": f"{tkey[0]}.{tkey[1]}",
                "before_mb": round(int(b.get("total_bytes", 0)) / 1048576, 2),
                "after_mb": round(int(a.get("total_bytes", 0)) / 1048576, 2),
                "d_mb": round((int(a.get("total_bytes", 0)) - int(b.get("total_bytes", 0))) / 1048576, 2),
                "d_seq_scan": int(a.get("seq_scan", 0)) - int(b.get("seq_scan", 0)),
                "d_idx_scan": int(a.get("idx_scan", 0)) - int(b.get("idx_scan", 0)),
                "d_ins": int(a.get("n_tup_ins", 0)) - int(b.get("n_tup_ins", 0)),
                "d_upd": int(a.get("n_tup_upd", 0)) - int(b.get("n_tup_upd", 0)),
                "d_del": int(a.get("n_tup_del", 0)) - int(b.get("n_tup_del", 0)),
                "dead_after": int(a.get("n_dead_tup", 0)),
                "live_after": int(a.get("n_live_tup", 0)),
                "d_autovac": int(a.get("autovacuum_count", 0)) - int(b.get("autovacuum_count", 0)),
            })
        rows.sort(key=lambda x: x["d_mb"], reverse=True)
        return rows

    return {
        "dbDiffs": db_diffs,
        "countsBefore": before.get("counts") or [],
        "countsAfter": after.get("counts") or [],
        "topSqlDelta": sql_diffs[: max(1, int(top_n))],
        "totalSqlDeltaMs": round(sum(d["d_total_ms"] for d in sql_diffs), 2),
        "tableDeltasPlatform": _table_deltas("pg_stat_user_tables_platform")[:10],
        "tableDeltasApps": _table_deltas("pg_stat_user_tables_apps")[:10],
    }


def fetch_grafana_dashboards(
    apm_base_url: str,
    *,
    target_address: str | None = None,
    ca_file: str | None = None,
    trust_leaf: bool = False,
    grafana_basic: str,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch Grafana dashboard metadata over HTTPS with optional SNI target override."""
    parsed = urlsplit(apm_base_url.strip().rstrip("/"))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid apm_base_url: {apm_base_url}")
    connect_host = target_address.strip() if target_address and target_address.strip() else parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = f"{parsed.path.rstrip('/')}/grafana/api/search?type=dash-db"
    headers = {
        "Host": parsed.netloc,
        "Accept": "application/json",
        "Authorization": "Basic " + base64.b64encode(grafana_basic.strip().encode("utf-8")).decode("ascii"),
    }
    if parsed.scheme == "https":
        ctx = build_ssl_context(ca_file=ca_file, trust_leaf=trust_leaf)
        conn: http.client.HTTPConnection = _SniHTTPSConnection(
            connect_host, parsed.hostname, port, context=ctx, timeout=timeout
        )
    else:
        conn = http.client.HTTPConnection(connect_host, port=port, timeout=timeout)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read(4 * 1024 * 1024)
        if resp.status != 200:
            raise RuntimeError(f"Grafana dashboard search returned HTTP {resp.status}")
        return json.loads(body.decode("utf-8"))
    finally:
        conn.close()


def build_grafana_links(
    dashboards: list[dict[str, Any]],
    apm_base_url: str,
    start_ms: int,
    end_ms: int,
) -> list[dict[str, str]]:
    """Build exact time-ranged Grafana deep links for each dashboard."""
    base = apm_base_url.strip().rstrip("/")
    return [
        {
            "uid": str(d.get("uid") or ""),
            "title": str(d.get("title") or ""),
            "url": f"{base}{d.get('url', '')}?from={int(start_ms)}&to={int(end_ms)}",
        }
        for d in dashboards
    ]


def _summarize_values(series: dict[str, Any]) -> dict[str, float | int] | None:
    vals: list[float] = []
    for pair in series.get("values") or []:
        if isinstance(pair, list) and len(pair) >= 2 and pair[1] not in ("NaN", "Inf", "-Inf"):
            try:
                v = float(pair[1])
                if v == v:
                    vals.append(v)
            except (TypeError, ValueError):
                continue
    if not vals:
        return None
    s = sorted(vals)
    return {
        "n": len(vals),
        "first": round(vals[0], 3),
        "mid": round(vals[len(vals) // 2], 3),
        "last": round(vals[-1], 3),
        "avg": round(sum(vals) / len(vals), 3),
        "p95": round(s[min(len(s) - 1, int(len(s) * 0.95))], 3),
        "max": round(s[-1], 3),
        "min": round(s[0], 3),
    }


def correlate_prometheus_window(
    prom_url: str,
    *,
    target_address: str | None = None,
    ca_file: str | None = None,
    trust_leaf: bool = False,
    start_s: float,
    end_s: float,
    step_seconds: int = 300,
) -> dict[str, Any]:
    """Summarize host, container, Traefik, Postgres, and magicBase metrics over [start_s, end_s]."""
    client = PrometheusClient(
        prom_url,
        target_address=target_address,
        ca_file=ca_file,
        trust_leaf=trust_leaf,
        timeout=30.0,
    )
    window_s = max(60, int(round(end_s - start_s)))
    step = max(15, int(step_seconds))
    queries = {
        "host_cpu_pct": '100 - (avg(rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)',
        "host_iowait_pct": 'avg(rate(node_cpu_seconds_total{mode="iowait"}[5m])) * 100',
        "host_mem_pct": "(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100",
        "host_load1": "node_load1",
        "node_disk_write_mb_s": "sum(rate(node_disk_written_bytes_total[5m])) / 1048576",
        "node_disk_read_mb_s": "sum(rate(node_disk_read_bytes_total[5m])) / 1048576",
        "traefik_rps_total": "sum(rate(traefik_service_requests_total[5m]))",
        "traefik_p95_ms": "histogram_quantile(0.95, sum(rate(traefik_service_request_duration_seconds_bucket[5m])) by (le)) * 1000",
        "traefik_p99_ms": "histogram_quantile(0.99, sum(rate(traefik_service_request_duration_seconds_bucket[5m])) by (le)) * 1000",
        "pg_backends": "sum(pg_stat_activity_count)",
        "pg_tps": "sum(rate(pg_stat_database_xact_commit[5m]))",
        "pg_rollbacks_s": "sum(rate(pg_stat_database_xact_rollback[5m]))",
    }
    prom_summary: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    for name, promql in queries.items():
        try:
            res = client.query_range(promql, start_s, end_s, step_seconds=step).get("result") or []
            if res:
                prom_summary[name] = _summarize_values(res[0])
        except Exception as exc:
            errors.append({"metric": name, "error": str(exc)[:200]})

    def _by_label(promql: str, label: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            for item in client.query_range(promql, start_s, end_s, step_seconds=step).get("result") or []:
                key = str((item.get("metric") or {}).get(label) or "")
                if key:
                    out[key] = _summarize_values(item)
        except Exception as exc:
            errors.append({"metric": label, "error": str(exc)[:200]})
        return out

    container_cpu = _by_label('rate(container_cpu_usage_seconds_total{name=~".+"}[5m])', "name")
    container_rss = _by_label('container_memory_working_set_bytes{name=~".+"} / 1048576', "name")
    traefik_svc_rps = _by_label("sum by (service) (rate(traefik_service_requests_total[5m]))", "service")
    traefik_svc_p95 = _by_label(
        "histogram_quantile(0.95, sum by (le, service) (rate(traefik_service_request_duration_seconds_bucket[5m]))) * 1000",
        "service",
    )

    orm_counters: dict[str, float] = {}
    for label_name, expr in (
        ("httpRequests", f"sum(increase(magicBase_magicbase_http_requests_total[{window_s}s]))"),
        ("dbQueries", f"sum(increase(magicBase_magicorm_database_queries_total[{window_s}s]))"),
        ("dbExecutions", f"sum(increase(magicBase_magicorm_database_executions_total[{window_s}s]))"),
        ("dbTransactions", f"sum(increase(magicBase_magicorm_database_transactions_total[{window_s}s]))"),
        ("dbErrors", f"sum(increase(magicBase_magicorm_database_errors_total[{window_s}s]))"),
        ("ormOperations", f"sum(increase(magicBase_magicorm_orm_operations_total[{window_s}s]))"),
        ("ormErrors", f"sum(increase(magicBase_magicorm_orm_errors_total[{window_s}s]))"),
    ):
        try:
            res = client.query(expr, at_ts=end_s).get("result") or []
            if res and res[0].get("value"):
                orm_counters[label_name] = round(float(res[0]["value"][1]), 2)
        except Exception as exc:
            errors.append({"metric": f"orm.{label_name}", "error": str(exc)[:200]})

    return {
        "promSummary": prom_summary,
        "containerCpu": container_cpu,
        "containerRssMiB": container_rss,
        "traefikSvcRps": traefik_svc_rps,
        "traefikSvcP95Ms": traefik_svc_p95,
        "magicbaseOrmCounters": orm_counters,
        "queryErrors": errors,
    }


def _resolve_ca_args(state_dir: Path, ca_file: str | None, trust_leaf: bool) -> tuple[str | None, bool]:
    if ca_file:
        return ca_file, trust_leaf
    secrets_dir = state_dir / "secrets"
    if (secrets_dir / "ca.crt").is_file():
        return str(secrets_dir / "ca.crt"), False
    if (secrets_dir / "tls.crt").is_file():
        return str(secrets_dir / "tls.crt"), True
    return None, trust_leaf


def main() -> None:
    parser = argparse.ArgumentParser(description="Shared PG snapshot/diff & Prometheus/Grafana correlator")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="Capture redacted PostgreSQL stats snapshot via SSH")
    p_snap.add_argument("--state-dir", type=Path, required=True)
    p_snap.add_argument("--target-address", required=True)
    p_snap.add_argument("--ssh-user", default="root")
    p_snap.add_argument("--platform-db", default=DEFAULT_PLATFORM_DB)
    p_snap.add_argument("--apps-db", default=None)
    p_snap.add_argument("--label", default="")
    p_snap.add_argument("--out", type=Path, required=True)

    p_graf = sub.add_parser("grafana", help="Fetch Grafana dashboard metadata")
    p_graf.add_argument("--state-dir", type=Path, required=True)
    p_graf.add_argument("--apm-url", default="https://apm.local.vpc")
    p_graf.add_argument("--target-address", default=None)
    p_graf.add_argument("--ca-file", default=None)
    p_graf.add_argument("--trust-leaf", action="store_true")
    p_graf.add_argument("--out", type=Path, required=True)

    p_corr = sub.add_parser("correlate", help="Correlate PG snapshot diff, Prometheus window, and Grafana links")
    p_corr.add_argument("--state-dir", type=Path, required=True)
    p_corr.add_argument("--apm-url", default="https://apm.local.vpc")
    p_corr.add_argument("--target-address", default=None)
    p_corr.add_argument("--ca-file", default=None)
    p_corr.add_argument("--trust-leaf", action="store_true")
    p_corr.add_argument("--before", type=Path, default=None)
    p_corr.add_argument("--after", type=Path, default=None)
    p_corr.add_argument("--grafana-meta", type=Path, default=None)
    p_corr.add_argument("--start-utc", required=True)
    p_corr.add_argument("--end-utc", required=True)
    p_corr.add_argument("--step-seconds", type=int, default=300)
    p_corr.add_argument("--out", type=Path, required=True)

    args = parser.parse_args()
    state_dir = args.state_dir.expanduser().resolve()

    if args.cmd == "snapshot":
        ssh_pw = read_private_secret(state_dir / "secrets/ssh-password", label="SSH password")
        snap = capture_pg_snapshot(
            args.target_address,
            ssh_pw,
            platform_db=args.platform_db,
            apps_db=args.apps_db,
            user=args.ssh_user,
            label=args.label,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(redact_secrets(json.dumps(snap, ensure_ascii=False, indent=2)), encoding="utf-8")
        print(json.dumps({
            "saved": str(args.out),
            "capturedAtUtc": snap["capturedAtUtc"],
            "appsDb": snap["appsDb"],
            "stmtsCount": len(snap["pg_stat_statements"]),
            "stmtsError": snap["pg_stat_statements_error"],
            "counts": snap["counts"],
        }, ensure_ascii=False))
        return

    if args.cmd == "grafana":
        ca_file, trust_leaf = _resolve_ca_args(state_dir, args.ca_file, args.trust_leaf)
        grafana_basic = read_private_secret(state_dir / "secrets/grafana-basic", label="Grafana basic auth")
        dashes = fetch_grafana_dashboards(
            args.apm_url,
            target_address=args.target_address,
            ca_file=ca_file,
            trust_leaf=trust_leaf,
            grafana_basic=grafana_basic,
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(dashes, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"saved": str(args.out), "dashboards": len(dashes)}, ensure_ascii=False))
        return

    if args.cmd == "correlate":
        ca_file, trust_leaf = _resolve_ca_args(state_dir, args.ca_file, args.trust_leaf)
        t0 = _parse_iso_utc(args.start_utc)
        t1 = _parse_iso_utc(args.end_utc)
        start_s, end_s = t0.timestamp(), t1.timestamp()
        prom_url = f"{args.apm_url.rstrip('/')}/prometheus/"
        result: dict[str, Any] = {
            "window": {
                "startUtc": args.start_utc,
                "endUtc": args.end_utc,
                "startMs": int(start_s * 1000),
                "endMs": int(end_s * 1000),
            },
            **correlate_prometheus_window(
                prom_url,
                target_address=args.target_address,
                ca_file=ca_file,
                trust_leaf=trust_leaf,
                start_s=start_s,
                end_s=end_s,
                step_seconds=args.step_seconds,
            ),
        }
        if args.before and args.after:
            before = json.loads(args.before.read_text(encoding="utf-8"))
            after = json.loads(args.after.read_text(encoding="utf-8"))
            result.update(diff_pg_snapshots(before, after))
        if args.grafana_meta and args.grafana_meta.is_file():
            dashes = json.loads(args.grafana_meta.read_text(encoding="utf-8"))
            result["grafanaLinks"] = build_grafana_links(
                dashes, args.apm_url, int(start_s * 1000), int(end_s * 1000)
            )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(redact_secrets(json.dumps(result, ensure_ascii=False, indent=2)), encoding="utf-8")
        print(json.dumps({
            "saved": str(args.out),
            "grafanaLinks": len(result.get("grafanaLinks") or []),
            "topSqlCount": len(result.get("topSqlDelta") or []),
            "queryErrors": len(result.get("queryErrors") or []),
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
