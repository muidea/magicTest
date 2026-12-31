#!/usr/bin/env python3
"""Collect periodic Prometheus APM + SSH host/Docker/Postgres telemetry snapshots and evaluate circuit breakers."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from load.apm_client import PrometheusClient, _scalar_value, _vector_map, read_private_secret  # noqa: E402

CONTAINERS = (
    "traefik",
    "magicwebportal",
    "magicpanel",
    "magicgateway",
    "magiccas",
    "magicbase",
    "magicfile",
    "postgres",
    "prometheus",
    "grafana",
    "cadvisor",
    "node-exporter",
    "postgres-exporter",
)

def _build_remote_inspect_sh(apps_db: str | None = None) -> str:
    apps_db_literal = repr(apps_db)
    return r"""
python3 - <<'PYEOF'
import json, subprocess
APPS_DB = """ + apps_db_literal + r"""

def run(cmd):
    return subprocess.check_output(cmd, text=True)

df_out = run(["df", "-B1", "/"]).strip().splitlines()[-1].split()
pg_mount = run(["docker", "inspect", "postgres", "--format", '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Source}}{{end}}{{end}}']).strip() or "/"
pg_df_out = run(["df", "-B1", pg_mount]).strip().splitlines()[-1].split()
du_out = run(["du", "-sb", "/var/lib/docker/containers"]).strip().split()[0]

insp_raw = run(["docker", "inspect", *""" + repr(list(CONTAINERS)) + r"""])
insp = {}
for item in json.loads(insp_raw):
    name = str(item.get("Name") or "").lstrip("/")
    st = item.get("State") or {}
    insp[name] = {
        "running": bool(st.get("Running")),
        "status": st.get("Status"),
        "restartCount": int(item.get("RestartCount") or 0),
        "oomKilled": bool(st.get("OOMKilled")),
    }

stats = {}
for line in run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}"]).strip().splitlines():
    parts = line.split("\t")
    if len(parts) == 3:
        stats[parts[0]] = {"memUsage": parts[1].strip(), "cpuPerc": parts[2].strip()}

db_sizes = {}
for line in run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-At", "-F", "|", "-c",
    "SELECT datname, pg_database_size(datname) FROM pg_database WHERE datname = 'magicplatform_db' OR datname LIKE 'ns\_%\_apps' ESCAPE '\\';"]).strip().splitlines():
    if "|" in line:
        k, v = line.split("|", 1)
        db_sizes[k] = int(v)

act_states = {}
for line in run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-At", "-F", "|", "-c",
    "SELECT coalesce(state,'null'), count(*) FROM pg_stat_activity GROUP BY state;"]).strip().splitlines():
    if "|" in line:
        k, v = line.split("|", 1)
        act_states[k] = int(v)

long_idle_in_tx = int(run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-At", "-c",
    "SELECT count(*) FROM pg_stat_activity WHERE state IN ('idle in transaction', 'idle in transaction (aborted)') AND xact_start < now() - interval '10 seconds';"]).strip().splitlines()[-1])

long_active_tx = int(run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-At", "-c",
    "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' AND pid <> pg_backend_pid() AND xact_start < now() - interval '10 seconds';"]).strip().splitlines()[-1])

apps_db = APPS_DB or next((k for k in sorted(db_sizes) if k.startswith("ns_") and k.endswith("_apps")), "")
live_t = dead_t = vac_c = 0
top_tables = []
if apps_db:
    tup_line = run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-d", apps_db, "-At", "-F", "|", "-c",
        "SELECT coalesce(sum(n_live_tup),0), coalesce(sum(n_dead_tup),0), coalesce(sum(autovacuum_count),0) FROM pg_stat_user_tables;"]).strip().splitlines()[-1]
    live_t, dead_t, vac_c = [int(x) for x in tup_line.split("|")]
    for line in run(["docker", "exec", "postgres", "psql", "-U", "postgres", "-d", apps_db, "-At", "-F", "|", "-c",
        "SELECT schemaname||'.'||relname, n_live_tup, n_dead_tup, pg_total_relation_size(relid) FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 6;"]).strip().splitlines():
        p = line.split("|")
        if len(p) == 4:
            top_tables.append({"table": p[0], "live": int(p[1]), "dead": int(p[2]), "bytes": int(p[3])})

print(json.dumps({
    "rootTotalBytes": int(df_out[1]),
    "rootUsedBytes": int(df_out[2]),
    "rootFreeBytes": int(df_out[3]),
    "rootUsedPct": df_out[4],
    "pgDataMount": pg_df_out[5] if len(pg_df_out) >= 6 else pg_mount,
    "pgDataTotalBytes": int(pg_df_out[1]),
    "pgDataUsedBytes": int(pg_df_out[2]),
    "pgDataFreeBytes": int(pg_df_out[3]),
    "pgDataUsedPct": pg_df_out[4],
    "dockerContainerLogsBytes": int(du_out),
    "containers": insp,
    "dockerStats": stats,
    "pgDbSizesBytes": db_sizes,
    "pgActivityStates": act_states,
    "pgLongIdleInTxCount": long_idle_in_tx,
    "pgLongActiveTxCount": long_active_tx,
    "pgAppsTuples": {"live": live_t, "dead": dead_t, "autovacuumCount": vac_c},
    "pgTopTables": top_tables,
}))
PYEOF
"""


def _collect_ssh_telemetry(
    host: str,
    pw: str,
    *,
    ssh_user: str = "root",
    apps_db: str | None = None,
) -> dict[str, Any]:
    import pexpect  # lazy import so offline unit tests work without pexpect
    cmd = f"ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10 {ssh_user}@{host} bash -s"
    last_exc: Exception | None = None
    for attempt in range(2):
        child = pexpect.spawn(cmd, timeout=45, encoding="utf-8")
        try:
            idx = child.expect([r"[Pp]assword:", pexpect.EOF, pexpect.TIMEOUT])
            if idx == 0:
                child.sendline(pw)
                child.send(_build_remote_inspect_sh(apps_db=apps_db))
                child.sendeof()
                child.expect(pexpect.EOF)
            elif idx == 2:
                raise RuntimeError("SSH telemetry timed out waiting for password prompt")
            raw = child.before or ""
            for line in reversed(raw.splitlines()):
                s = line.strip()
                if s.startswith("{") and s.endswith("}"):
                    return json.loads(s)
            raise RuntimeError(f"Failed to parse SSH telemetry JSON (tail={raw[-300:]!r})")
        except (pexpect.TIMEOUT, pexpect.EOF, RuntimeError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(2.0)
                continue
        finally:
            child.close()
    assert last_exc is not None
    raise last_exc


def evaluate_circuit_breaker(ssh_data: dict[str, Any]) -> list[str]:
    """Evaluate disk, container restart/OOM, and liveness circuit breaker rules."""
    abort_reasons: list[str] = []
    free_bytes = int(ssh_data.get("rootFreeBytes") or 0)
    if free_bytes < 5 * 1024**3:
        abort_reasons.append(f"disk_free_below_5GiB:{free_bytes}")
    if "pgDataFreeBytes" in ssh_data and ssh_data.get("pgDataFreeBytes") is not None:
        pg_free_bytes = int(ssh_data["pgDataFreeBytes"])
        if pg_free_bytes < 5 * 1024**3:
            abort_reasons.append(f"pg_data_disk_free_below_5GiB:{pg_free_bytes}")
    for cname, info in (ssh_data.get("containers") or {}).items():
        if int(info.get("restartCount") or 0) > 0 or bool(info.get("oomKilled")):
            abort_reasons.append(f"container_restart_or_oom:{cname}")
        if not info.get("running"):
            abort_reasons.append(f"container_not_running:{cname}")
    return abort_reasons


def _collect_prom_telemetry(client: PrometheusClient, now_ts: float) -> dict[str, Any]:
    errs: list[str] = []

    def q(expr: str) -> dict[str, Any]:
        try:
            return client.query(expr, at_ts=now_ts)
        except Exception as exc:
            errs.append(f"{expr[:40]}: {exc}")
            return {"result": []}

    cpu = _scalar_value(q('100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[1m])))'))
    mem = _scalar_value(q('100 * (1 - (node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes))'))
    load1 = _scalar_value(q("node_load1"))
    t_codes = _vector_map(q('sum by (code) (increase(traefik_service_requests_total[5m]))'), ("code",))
    t_gw_5xx = _scalar_value(q('sum(increase(traefik_service_requests_total{service=~"gateway-services.*",code=~"5.."}[5m]))'))
    t_p95 = _scalar_value(q('histogram_quantile(0.95, sum by (le) (rate(traefik_service_request_duration_seconds_bucket[5m])))'))
    t_p99 = _scalar_value(q('histogram_quantile(0.99, sum by (le) (rate(traefik_service_request_duration_seconds_bucket[5m])))'))
    c_mem = _vector_map(q('max by (name) (container_memory_working_set_bytes{name!=""}) / 1048576'), ("name",))
    c_cpu = _vector_map(q('sum by (name) (rate(container_cpu_usage_seconds_total{name!=""}[5m]))'), ("name",))
    pg_deadlocks = _scalar_value(q("sum(pg_stat_database_deadlocks)"))
    pg_commits = _scalar_value(q("sum(increase(pg_stat_database_xact_commit[5m]))"))

    return {
        "hostCpuPct": round(cpu, 3) if cpu is not None else None,
        "hostMemPct": round(mem, 3) if mem is not None else None,
        "hostLoad1": round(load1, 3) if load1 is not None else None,
        "traefik5mByCode": t_codes,
        "traefikGw5xx5m": round(t_gw_5xx, 3) if t_gw_5xx is not None else 0.0,
        "traefikP95Ms": round(t_p95 * 1000.0, 3) if t_p95 is not None else None,
        "traefikP99Ms": round(t_p99 * 1000.0, 3) if t_p99 is not None else None,
        "containerMemMiB": c_mem,
        "containerCpuCores": c_cpu,
        "pgDeadlocksTotal": int(pg_deadlocks) if pg_deadlocks is not None else None,
        "pgCommits5m": round(pg_commits, 2) if pg_commits is not None else None,
        "promErrors": errs,
    }


def collect_sample(
    state_dir: Path,
    label: str = "periodic",
    *,
    apm_url: str | None = None,
    target_address: str | None = None,
    apps_db: str | None = None,
    ssh_user: str = "root",
) -> dict[str, Any]:
    secrets_dir = state_dir / "secrets"
    prov = json.loads((state_dir / "bootstrap/soak-provision-summary.json").read_text(encoding="utf-8"))
    target_ip = target_address or prov["targetAddress"]
    resolved_apm = (apm_url or prov.get("apmUrl") or "https://apm.local.vpc").rstrip("/")
    ssh_pw = read_private_secret(secrets_dir / "ssh-password", label="ssh password")

    ca_path = secrets_dir / "ca.crt" if (secrets_dir / "ca.crt").is_file() else secrets_dir / "tls.crt"
    trust_leaf = ca_path.name == "tls.crt"
    prom = PrometheusClient(
        f"{resolved_apm}/prometheus/",
        target_address=target_ip,
        ca_file=str(ca_path),
        trust_leaf=trust_leaf,
        timeout=15.0,
    )
    now_ts = time.time()
    prom_data = _collect_prom_telemetry(prom, now_ts)
    ssh_data = _collect_ssh_telemetry(target_ip, ssh_pw, ssh_user=ssh_user, apps_db=apps_db)

    abort_reasons = evaluate_circuit_breaker(ssh_data)

    sample = {
        "ts": round(now_ts, 3),
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts)),
        "label": label,
        "prometheus": prom_data,
        "host": ssh_data,
        "circuitBreaker": {
            "abort": bool(abort_reasons),
            "reasons": abort_reasons,
        },
    }
    out_file = state_dir / "telemetry/samples.jsonl"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with out_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(sample, ensure_ascii=False) + "\n")
    return sample


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--label", default="manual")
    parser.add_argument("--apm-url", default=None)
    parser.add_argument("--target-address", default=None)
    parser.add_argument("--apps-db", default=None)
    parser.add_argument("--ssh-user", default="root")
    args = parser.parse_args(argv)
    sample = collect_sample(
        args.state_dir.expanduser().resolve(),
        label=args.label,
        apm_url=args.apm_url,
        target_address=args.target_address,
        apps_db=args.apps_db,
        ssh_user=args.ssh_user,
    )
    apps_bytes = sum(
        v for k, v in (sample["host"].get("pgDbSizesBytes") or {}).items()
        if k.startswith("ns_") and k.endswith("_apps")
    )
    print(json.dumps({
        "utc": sample["utc"],
        "label": sample["label"],
        "hostCpuPct": sample["prometheus"]["hostCpuPct"],
        "rootFreeGiB": round(sample["host"]["rootFreeBytes"] / (1024**3), 2),
        "dockerLogsMiB": round(sample["host"]["dockerContainerLogsBytes"] / (1024**2), 2),
        "appsDbMiB": round(apps_bytes / (1024**2), 2),
        "circuitBreaker": sample["circuitBreaker"],
    }, ensure_ascii=False))
    return 2 if sample["circuitBreaker"]["abort"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
