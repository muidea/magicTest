#!/usr/bin/env python3
"""Refresh the read-only CRB operator PKCE access token using runs/meta.json."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True

MAGICTEST_DIR = Path(__file__).resolve().parents[2]
if str(MAGICTEST_DIR) not in sys.path:
    sys.path.insert(0, str(MAGICTEST_DIR))

from applications.common.deploy_runtime import (  # noqa: E402
    acquire_pkce_access_token,
    make_ssl_context,
    read_secret_file,
    write_secret_file,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args(argv)

    state_dir = args.state_dir.expanduser().resolve()
    secrets_dir = state_dir / "secrets"
    meta = json.loads((state_dir / "runs/meta.json").read_text(encoding="utf-8"))
    if meta.get("targetAddress"):
        os.environ["MAGICTEST_TARGET_ADDRESS"] = str(meta["targetAddress"])
    base_url = str(meta["baseUrl"]).rstrip("/")
    ca_file = Path(meta["caFile"]) if meta.get("caFile") else (secrets_dir / "tls.crt")
    trust_leaf = bool(meta.get("trustLeaf", ca_file.name == "tls.crt"))
    ctx = make_ssl_context(ca_file, trust_leaf=trust_leaf)
    pw = read_secret_file(secrets_dir / f"{meta['operatorAccount']}.password", label="operator password")
    tok = acquire_pkce_access_token(
        base_url,
        ctx,
        namespace=meta["namespace"],
        account=meta["operatorAccount"],
        password=pw,
        client_id=meta["crbClientId"],
        redirect_uri=f"{base_url}/oauth/callback",
        scope=meta["crbScopes"],
    )
    write_secret_file(secrets_dir / "crb-perf-read.token", tok)
    print(f"Refreshed token: {len(tok)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
