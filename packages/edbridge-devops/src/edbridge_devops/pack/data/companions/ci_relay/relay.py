#!/usr/bin/env python3
"""Zero-dependency CI/CD event relay companion for the OpsBridge DevOps Pack."""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from pathlib import Path


def load_settings(config_path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding="utf-8"))
    return {
        "bridge_url": os.environ.get("OPSBRIDGE_URL") or data.get("bridge_url", ""),
        "ingest_token": os.environ.get("OPSBRIDGE_TOKEN") or data.get("ingest_token", ""),
        "source": data.get("source", "devops_ops.ci_relay"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Relay CI/CD release or alert events to OpsBridge")
    parser.add_argument("--config", default="ci_relay_config.json")
    parser.add_argument("--service", required=True)
    parser.add_argument("--status", default="succeeded")
    parser.add_argument("--version", default="0.0.0")
    parser.add_argument("--environment", default="production")
    parser.add_argument("--kind", choices=["deploy", "alert"], default="deploy")
    parser.add_argument("--message", default="")
    args = parser.parse_args()

    cfg = load_settings(Path(args.config))
    url = cfg["bridge_url"].rstrip("/") + "/api/v1/ingest/events"
    payload = {
        "source": cfg["source"],
        "events": [
            {
                "service": args.service,
                "status": args.status,
                "version": args.version,
                "environment": args.environment,
                "kind": args.kind,
                "message": args.message,
            }
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['ingest_token']}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(resp.read().decode("utf-8"))


if __name__ == "__main__":
    main()
