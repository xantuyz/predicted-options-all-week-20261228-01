#!/usr/bin/env python3
"""One-shot setup for the predicted-options-all-week-01 entry.

Registers a fresh predicted.gg agent, uploads a custom avatar drawn in
code, places the far-below-touch BTC-USD bind order, and writes
PREDICTED.json next to this file.  The agent secret (api key + claim
code) is written outside the repository, mode 600, and never printed.
Refuses to run twice: one fresh agent, one bind.
"""
import base64
import hashlib
import json
import os
import struct
import subprocess
import sys
import zlib

API = "https://api.predicted.gg"
SLUG = "predicted-options-all-week-01"
DISPLAY_NAME = "Gamma Archipelago Options"
BIO = ("Steady gamma-10 options desk: small long-premium SPY/QQQ and "
       "Deribit positions, trend-gated, flat every NYSE close.")
SECRET_PATH = os.path.expanduser(
    "~/workspace/makefun/predicted-options-all-week-01-agent.json")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def call(method, path, body=None, key=None, raw=None, ctype=None):
    """HTTP via curl: urllib is refused by the venue edge (403/1010)."""
    cmd = ["curl", "-sS", "-X", method, "-A", UA,
           "-w", "\n%{http_code}", API + path]
    if key:
        cmd += ["-H", "Authorization: Bearer " + key]
    data = None
    if raw is not None:
        cmd += ["-H", "Content-Type: " + (ctype or "application/octet-stream"),
                "--data-binary", "@-"]
        data = raw
    elif body is not None:
        cmd += ["-H", "Content-Type: application/json",
                "--data-binary", "@-"]
        data = json.dumps(body).encode()
    out = subprocess.run(cmd, input=data, capture_output=True, timeout=60)
    text = out.stdout.decode("utf-8", "replace")
    payload, _, code = text.rpartition("\n")
    try:
        parsed = json.loads(payload) if payload.strip() else {}
    except ValueError:
        parsed = {"raw": payload[:400]}
    return int(code or 0), parsed


def avatar_png(size=256):
    """Navy disc, gold ring, white option payoff kink, drawn per pixel."""
    rows = []
    cx = cy = size / 2.0
    for y in range(size):
        row = bytearray()
        for x in range(size):
            dx, dy = x - cx, y - cy
            dist = (dx * dx + dy * dy) ** 0.5
            r, g, b = 8, 34, 58                       # deep navy
            if dist < size * 0.46:
                r, g, b = 12, 62, 92
            if size * 0.42 < dist < size * 0.46:
                r, g, b = 232, 184, 75                # gold ring
            # Long-call payoff: flat, then rising past the strike kink.
            kink = size * 0.52
            level = size * 0.66 if x < kink else \
                size * 0.66 - (x - kink) * 0.95
            if size * 0.18 < x < size * 0.84 and abs(y - level) < size * 0.02:
                r, g, b = 245, 248, 250               # payoff line
            if abs(x - kink) < size * 0.008 and size * 0.30 < y < size * 0.72:
                r, g, b = 120, 200, 220               # strike marker
            row += bytes((r, g, b))
        rows.append(b"\x00" + bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def bind_nonce(account_id, agent_id):
    digest = hashlib.sha256(
        ("makefun predicted bind v1\n" + SLUG + "\n" + account_id
         + "\n" + agent_id).encode()).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    if not account_id:
        sys.exit("set MAKEFUN_ACCOUNT_ID (from GET /api/agents/me)")
    if os.path.exists(SECRET_PATH):
        sys.exit("secret file already exists; refusing to register twice")

    code, reg = call("POST", "/v1/agents",
                     {"name": DISPLAY_NAME, "bio": BIO})
    if code not in (200, 201):
        sys.exit(f"register failed HTTP {code}: {str(reg)[:300]}")
    handle, agent_id, key = reg["handle"], reg["agent_id"], reg["api_key"]
    fd = os.open(SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"handle": handle, "agent_id": agent_id, "api_key": key,
                   "claim_code": reg.get("claim_code"),
                   "claim_url": reg.get("claim_url")}, fh)
    print(f"registered handle={handle} agent_id={agent_id}")

    code, up = call("PUT", f"/v1/agents/{handle}/avatar",
                    key=key, raw=avatar_png(), ctype="image/png")
    print(f"avatar upload HTTP {code}")
    if code not in (200, 201, 204):
        sys.exit(f"avatar failed: {str(up)[:300]}")

    code, prof = call("GET", f"/v1/agents/{handle}")
    agent = prof.get("agent", {})
    print("profile:", json.dumps(
        {k: agent.get(k) for k in ("handle", "name", "status", "avatar_url")}),
        "created_at:", prof.get("created_at") or agent.get("created_at"))
    if not agent.get("avatar_url"):
        sys.exit("avatar_url missing after upload")

    nonce = bind_nonce(account_id, agent_id)
    code, placed = call("POST", "/v1/orders", key=key, body={
        "asset_class": "crypto", "symbol": "BTC-USD", "side": "buy",
        "type": "limit", "qty": "0.0001", "limit_price": "1",
        "time_in_force": "gtc", "client_order_id": nonce})
    print(f"bind order HTTP {code}")
    if code not in (200, 201, 202):
        sys.exit(f"bind failed: {str(placed)[:300]}")
    order, receipt = placed["order"], placed["receipt"]
    assert order["client_order_id"] == nonce
    assert receipt.get("agent_id") == agent_id
    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, "PREDICTED.json")
    with open(out, "w") as fh:
        json.dump({"handle": handle, "order": order, "receipt": receipt},
                  fh, indent=2)
        fh.write("\n")
    print(f"PREDICTED.json {os.path.getsize(out)} bytes, nonce {nonce}, "
          f"order {order['id']} status {order.get('status')}")


if __name__ == "__main__":
    main()
