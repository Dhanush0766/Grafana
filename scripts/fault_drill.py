"""Fault drill: switch each planted fault on, verify the expected alert fires.

    python scripts/fault_drill.py                       # all faults
    python scripts/fault_drill.py mcp_retry_loop        # one fault
    python scripts/fault_drill.py --hold 300 v2_regression

Needs steady traffic running in another terminal:
    .venv/Scripts/python demo/demo/traffic.py --requests 100000 --interval 0.2 --v2-share 0

For each fault: POST /admin/chaos, poll Grafana alert state every 20s until the
expected rule is Firing (or --hold seconds pass), reset chaos, wait for recovery.
Writes a markdown results table to docs/fault-drill-results.md.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import grafana_api as g  # noqa: E402

APP = "http://127.0.0.1:8000"

EXPECTED = {
    "v2_regression": ["Prompt v2 quality regression", "Silent HTTP 200 failures high"],
    "silent_bad": ["Silent HTTP 200 failures high", "Quality SLO fast burn (95% good answers)"],
    "mcp_retry_loop": ["MCP tool retry loop"],
    "rate_limit": ["LLM 429 rate-limit burst", "Availability SLO fast burn (99%)"],
    "slow_rag": ["RAG retrieval slow", "AI request latency p95 high"],
    "poor_retrieval": ["Poor retrieval quality", "Silent HTTP 200 failures high"],
}


def chaos(profile: str | None) -> None:
    req = urllib.request.Request(f"{APP}/admin/chaos", json.dumps({"profile": profile}).encode(),
                                 {"content-type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=10).read()


def states() -> dict[str, str]:
    _, body = g.get("/api/prometheus/grafana/api/v1/rules")
    out = {}
    for grp in body["data"]["groups"]:
        if grp["name"] == "ai-support":
            for r in grp["rules"]:
                out[r["name"]] = r["state"]
    return out


def wait_quiet(timeout: int) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        active = {k: v for k, v in states().items() if v != "inactive"}
        if not active or set(active) <= {"Prompt v2 cost or latency regression"}:
            return
        time.sleep(20)


def drill(profile: str, hold: int) -> dict:
    want = EXPECTED[profile]
    print(f"\n=== {profile}: expecting {want}")
    t0 = time.time()
    chaos(profile)
    fired: dict[str, float] = {}
    seen: set[str] = set()
    try:
        while time.time() - t0 < hold:
            time.sleep(20)
            st = states()
            for name, state in st.items():
                if state == "firing" and name not in fired:
                    fired[name] = time.time() - t0
                    print(f"  +{fired[name]:5.0f}s FIRING {name}")
                if state != "inactive":
                    seen.add(name)
            if all(w in fired for w in want):
                break
    finally:
        chaos(None)
    ok = all(w in fired for w in want)
    print(f"  {'PASS' if ok else 'FAIL'} in {time.time() - t0:.0f}s; also active: "
          f"{sorted(seen - set(want))}")
    return {"profile": profile, "expected": want, "fired": fired, "ok": ok,
            "other": sorted(seen - set(want))}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("profiles", nargs="*", default=list(EXPECTED))
    ap.add_argument("--hold", type=int, default=420, help="max seconds per fault")
    ap.add_argument("--cooldown", type=int, default=420, help="max seconds to wait for recovery")
    args = ap.parse_args()

    results = []
    for i, profile in enumerate(args.profiles):
        if i:
            print("  cooling down ...")
            wait_quiet(args.cooldown)
        results.append(drill(profile, args.hold))

    lines = [f"# Fault drill results ({dt.datetime.now():%Y-%m-%d %H:%M})", "",
             "| Fault (chaos profile) | Expected alert(s) | Fired after | Result |",
             "|---|---|---|---|"]
    for r in results:
        fired = "<br>".join(f"{k}: {v:.0f}s" for k, v in r["fired"].items()) or "-"
        lines.append(f"| `{r['profile']}` | {'<br>'.join(r['expected'])} | {fired} | "
                     f"{'PASS' if r['ok'] else 'FAIL'} |")
    out = ROOT / "docs" / "fault-drill-results.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nwrote {out}")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
