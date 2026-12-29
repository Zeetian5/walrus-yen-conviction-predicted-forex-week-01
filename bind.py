#!/usr/bin/env python3
"""Bind-by-receipt helper for predicted-forex-week-01.

Computes the deterministic bind nonce
  mf1: + first 40 chars of lowercase unpadded RFC 4648
  base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                + makefun_account_id + "\\n" + agent_id))
places one far-below-touch resting BTC-USD limit buy carrying that
nonce as client_order_id (24/7, never fills, so forex purity is
untouched), and writes PREDICTED.json as {"handle", "order",
"receipt"} beside this file.

Usage: MAKEFUN_ACCOUNT_ID=<id> python3 bind.py
Credentials: ~/.predicted/agent-forex-week2.json (mode 600).
"""

import base64
import hashlib
import json
import os
import sys
import urllib.request

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.predicted/agent-forex-week2.json"),
)
SLUG = "predicted-forex-week-01"


def bind_nonce(slug, account_id, agent_id):
    digest = hashlib.sha256(
        f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    ).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "")
    if not account_id:
        print("set MAKEFUN_ACCOUNT_ID", file=sys.stderr)
        return 2
    with open(CREDS_PATH) as fh:
        creds = json.load(fh)
    nonce = bind_nonce(SLUG, account_id, creds["agent_id"])
    order = {
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
        "client_order_id": nonce,
    }
    req = urllib.request.Request(
        API_BASE + "/v1/orders",
        data=json.dumps(order).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + creds["api_key"],
            "Content-Type": "application/json",
            "User-Agent": "walrus-yen-conviction/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode())
    payload = {
        "handle": creds["handle"],
        "order": result["order"],
        "receipt": result["receipt"],
    }
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "PREDICTED.json")
    with open(out, "w") as fh:
        json.dump(payload, fh, indent=2)
    print(f"bound {creds['handle']} nonce={nonce} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
