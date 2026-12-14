"""Sign and POST one failure event, for local verification only.

Usage::

    $env:CI_WEBHOOK_SECRET = "local-test-secret"
    uv run python scripts/send_signed_event.py

The secret must match the API's ``CI_WEBHOOK_SECRET``. Signing mirrors
``test_resolution.domain.signature.compute_signature``: HMAC-SHA256 over
``<timestamp>.<raw body>``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("ascii") + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000/api/v1/ci/failures")
    parser.add_argument("--event", default=str(ROOT / "examples" / "failure-event.json"))
    parser.add_argument("--secret-env", default="CI_WEBHOOK_SECRET")
    args = parser.parse_args()

    secret = os.environ.get(args.secret_env, "")
    if not secret:
        raise SystemExit(f"set {args.secret_env} to the API's CI_WEBHOOK_SECRET")

    body = Path(args.event).read_bytes()
    # Normalizing through JSON keeps the signed bytes identical to what is sent.
    body = json.dumps(json.loads(body)).encode("utf-8")
    timestamp = str(int(time.time()))

    request = urllib.request.Request(
        args.url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-CI-Timestamp": timestamp,
            "X-CI-Signature": sign(secret, timestamp, body),
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            print(response.status, response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        print(error.code, error.read().decode("utf-8"))
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
