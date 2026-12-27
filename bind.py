"""Place the one-time predicted.gg bind order and write PREDICTED.json.

The bind is a far-below-touch resting limit buy on BTC-USD that never
fills; its client_order_id is a deterministic nonce derived from the
competition slug, the make.fun account id, and the predicted.gg agent
id. Running this twice is safe: if PREDICTED.json already carries the
expected nonce, nothing is re-placed.

Credentials are read at runtime from a JSON file outside the repo
(env PREDICTED_AGENT_FILE). The api key is never printed or committed.
HTTP goes through curl because Python urllib truncates chunked
responses from this API on some networks.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
SLUG = "predicted-predictions-week-01"
DEFAULT_AGENT_FILE = (
    "~/workspace/makefun-predicted-predictions-week-01/predicted-agent.json"
)
DEFAULT_ACCOUNT_ID = "01a1cbc5-159a-7714-9f3a-fb149fc54f8b"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(account_id: str, agent_id: str) -> str:
    material = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def load_agent(path: Path) -> dict:
    data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    for field in ("handle", "agent_id", "api_key"):
        if not data.get(field):
            raise SystemExit(f"agent file missing {field}: {path}")
    return data


def curl_json(method: str, url: str, api_key: str, body: dict | None) -> dict:
    last_error = ""
    for attempt, delay in enumerate((0, 2, 8)):
        if delay:
            time.sleep(delay)
        cmd = [
            "curl", "-sS", "--max-time", "30", "-X", method,
            "-H", f"Authorization: Bearer {api_key}",
            "-H", "Content-Type: application/json",
        ]
        if body is not None:
            cmd += ["--data", json.dumps(body)]
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            last_error = proc.stderr.strip()[:300]
            continue
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            last_error = f"non-JSON response: {proc.stdout[:200]!r}"
    raise SystemExit(f"{method} {url} failed after retries: {last_error}")


def existing_nonce(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    order = data.get("order") or {}
    return order.get("client_order_id")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--agent-file",
        default=os.environ.get("PREDICTED_AGENT_FILE", DEFAULT_AGENT_FILE),
    )
    parser.add_argument(
        "--account-id",
        default=os.environ.get("MAKEFUN_ACCOUNT_ID", DEFAULT_ACCOUNT_ID),
    )
    parser.add_argument("--out", default="PREDICTED.json")
    args = parser.parse_args()

    agent = load_agent(Path(args.agent_file))
    nonce = bind_nonce(args.account_id, agent["agent_id"])
    assert NONCE_RE.match(nonce), nonce
    out = Path(args.out)

    if existing_nonce(out) == nonce:
        print(f"{out} already holds bind nonce {nonce[:12]}...; not re-placing")
        return 0

    order_body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "time_in_force": "gtc",
        "qty": "0.0001",
        "limit_price": "1",
    }
    response = curl_json(
        "POST", f"{API_BASE}/v1/orders", agent["api_key"], order_body
    )
    order = response.get("order", response)
    receipt = response.get("receipt")
    if receipt is None and isinstance(order, dict):
        receipt = order.get("receipt")
    if not receipt or not receipt.get("signature"):
        print(f"unexpected bind response keys: {sorted(response)}", file=sys.stderr)
        return 1
    if isinstance(order, dict) and order.get("client_order_id") not in (None, nonce):
        print("venue echoed a different client_order_id than the bind nonce",
              file=sys.stderr)
        return 1
    receipt_agent = receipt.get("agent_id")
    if receipt_agent and receipt_agent != agent["agent_id"]:
        print("receipt agent_id does not match the credentials file", file=sys.stderr)
        return 1

    payload = {"handle": agent["handle"], "order": order, "receipt": receipt}
    text = json.dumps(payload, indent=2) + "\n"
    if len(text.encode("utf-8")) > 16384:
        text = json.dumps(payload, separators=(",", ":")) + "\n"
    if len(text.encode("utf-8")) > 16384:
        print("PREDICTED.json would exceed 16384 bytes", file=sys.stderr)
        return 1
    # Atomic write: a crash mid-write must not leave a torn receipt.
    tmp = out.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(out)
    print(
        f"bind placed: handle={agent['handle']} nonce={nonce[:12]}... "
        f"status={order.get('status')} bytes={len(text.encode('utf-8'))}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
