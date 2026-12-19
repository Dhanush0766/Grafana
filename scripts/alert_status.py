"""Print the state of every AI alert rule (group ai-support).  python scripts/alert_status.py"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import grafana_api as g  # noqa: E402

code, body = g.get("/api/prometheus/grafana/api/v1/rules")
for group in body["data"]["groups"]:
    if group["name"] != "ai-support":
        continue
    for r in group["rules"]:
        vals = [a.get("value", "") for a in r.get("alerts", [])][:1]
        err = (r.get("lastError") or "")[:100]
        print(f"{r['state']:9} {r['name']:45} {vals[0][:60] if vals else ''} {err}")
