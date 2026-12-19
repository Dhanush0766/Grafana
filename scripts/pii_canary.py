"""PII canary: prove that raw PII never reaches Tempo or Loki.

    python scripts/pii_canary.py

1. Sends /ask, /rag and /agent requests whose question *and* fields contain a
   unique fake email, Indian mobile number and PAN.
2. Waits for ingestion, then fetches each request's trace from Tempo (by the
   x-trace-id response header) and searches Loki for the raw values.
3. PASS only if the traces and logs exist (telemetry flowed) and none of the
   raw canary values appear anywhere in them.
"""

from __future__ import annotations

import json
import random
import sys
import time
import urllib.request

sys.path.insert(0, __file__.rsplit("scripts", 1)[0] + "scripts")
import grafana_api as g  # noqa: E402

APP = "http://127.0.0.1:8000"
SERVICE = "demo-service"


def post(path: str, payload: dict) -> tuple[int, str]:
    req = urllib.request.Request(APP + path, data=json.dumps(payload).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.headers.get("x-trace-id", "")


def main() -> int:
    n = random.randint(1000, 9999)
    email = f"canary.{n}@example.com"
    phone = f"98765{n}1"  # 10-digit Indian mobile starting with 9
    pan = f"CANRY{n}Z"
    secrets = [email, phone, pan]
    question = (f"Please create a ticket, my email is {email}, phone +91-{phone}, "
                f"PAN {pan}. Can I get a refund?")
    payload = {"question": question, "email": email, "phone": f"+91-{phone}", "pan": pan,
               "customer_email": email, "user_id": "canary", "session_id": f"canary-{n}"}

    print(f"canary values: {secrets}")
    traces = {}
    for route in ("/ask", "/rag", "/agent"):
        status, trace_id = post(route, payload)
        traces[route] = trace_id
        print(f"  {route:7} HTTP {status} trace {trace_id}")

    print("waiting 45s for ingestion (tail sampler decision_wait + batching) ...")
    time.sleep(45)

    ok = True
    for route, trace_id in traces.items():
        code, body = g.tempo_trace(trace_id)
        raw = json.dumps(body)
        found = [s for s in secrets if s in raw]
        redacted = raw.count("[REDACTED_")
        state = "LEAK" if found else ("ok" if code == 200 else f"missing ({code})")
        print(f"  Tempo {route:7} {state:12} redaction markers={redacted} leaked={found}")
        ok &= code == 200 and not found

    now = time.time()
    start, end = int((now - 900) * 1e9), int(now * 1e9)
    logs = g.loki_query(f'{{service_name="{SERVICE}"}} |= "{n}"', start, end, 500)
    leaked_lines = sum(len(s["values"]) for s in logs.get("data", {}).get("result", []))
    trace_lines = 0
    for trace_id in traces.values():
        r = g.loki_query(f'{{service_name="{SERVICE}"}} | trace_id="{trace_id}"', start, end, 50)
        trace_lines += sum(len(s["values"]) for s in r.get("data", {}).get("result", []))
    print(f"  Loki  lines for canary traces={trace_lines}  lines containing canary digits={leaked_lines}")
    ok &= trace_lines > 0 and leaked_lines == 0

    print("\nPASS: no raw PII in Tempo or Loki" if ok else "\nFAIL: see above")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
