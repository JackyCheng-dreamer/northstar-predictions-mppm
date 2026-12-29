"""Sandbox entrypoint for predicted-predictions-week-01 (program/v1, Python 3.13, stdlib only).

Copies PREDICTED.json from the repository root (/bot) to /output/PREDICTED.json.
Live trading runs on your own infrastructure using starter/python/main.py or starter/node/bot.mjs;
this sandbox runs with no network and env_secrets: false.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys


def validate_bind_receipt(path: Path) -> None:
    if path.stat().st_size > 16384:
        raise ValueError("PREDICTED.json exceeds 16384-byte limit")
    doc = json.loads(path.read_bytes().decode("utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("handle"), str) or not doc["handle"].strip():
        raise ValueError("missing non-empty handle string")
    order, receipt = doc.get("order"), doc.get("receipt")
    if not isinstance(order, dict) or not isinstance(order.get("client_order_id"), str) or not order["client_order_id"].startswith("mf1:"):
        raise ValueError("order.client_order_id must start with 'mf1:'")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("signature"), str) or not receipt["signature"].strip():
        raise ValueError("receipt.signature must be a non-empty string")


def main() -> int:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output_dir.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = output_dir / "PREDICTED.json"
    try:
        validate_bind_receipt(src)
        shutil.copyfile(src, dst)
    except (OSError, ValueError) as exc:
        print(f"PREDICTED.json could not be copied from {bot_dir}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
