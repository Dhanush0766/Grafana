"""Push dashboards + alert rules to Grafana (Cloud or local) through the HTTP API.

    python scripts/push_grafana.py

Uses GRAFANA_URL + GRAFANA_SA_TOKEN (Editor service account) from .env.
Idempotent: re-running overwrites the same dashboard UIDs and rule group.
Only touches the "AI Support Observability" folder.
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboards")]

import grafana_api as g  # noqa: E402
from alerts import FOLDER_TITLE, FOLDER_UID, GROUP, build_rules  # noqa: E402

import os  # noqa: E402

# Rules folder. On this Grafana Cloud stack the Editor SA can write rules into the
# existing "Hackathon Alerts" folder (its own group, nothing else is touched).
ALERT_FOLDER_UID = os.getenv("ALERT_FOLDER_UID", "hackathon-alerts" if g.IS_CLOUD else FOLDER_UID)
from build import all_dashboards  # noqa: E402


def ensure_folder() -> None:
    code, _ = g.get(f"/api/folders/{FOLDER_UID}")
    if code == 200:
        return
    code, body = g.request("POST", "/api/folders", {"uid": FOLDER_UID, "title": FOLDER_TITLE})
    if code == 409:  # already exists (GET may be denied for SA tokens)
        return
    if code not in (200, 201):
        sys.exit(f"folder create failed: {code} {body}")
    print(f"created folder {FOLDER_TITLE}")


def push_dashboards() -> None:
    for dash in all_dashboards():
        code, body = g.request("POST", "/api/dashboards/db", {
            "dashboard": {**dash, "id": None}, "folderUid": FOLDER_UID, "overwrite": True,
            "message": "pushed by scripts/push_grafana.py",
        })
        if code != 200:
            sys.exit(f"dashboard {dash['uid']} failed: {code} {body}")
        print(f"dashboard  {dash['title']:28} {g.GRAFANA_URL}{body['url']}")


def push_alerts() -> None:
    """Upsert the rule group via the ruler API (what the Grafana UI uses).

    An Editor service account can write rules here; the /api/v1/provisioning
    endpoints additionally need alert.provisioning:write (Admin)."""
    rules = build_rules(g.PROM_UID, g.LOKI_UID, g.TEMPO_UID, g.GRAFANA_URL)
    payload = {
        "name": GROUP,
        "interval": "30s",
        "rules": [
            {
                "grafana_alert": {
                    "uid": r["uid"],
                    "title": r["title"],
                    "condition": r["condition"],
                    "data": r["data"],
                    "no_data_state": r["noDataState"],
                    "exec_err_state": r["execErrState"],
                    "is_paused": False,
                    "missing_series_evals_to_resolve": 2,
                },
                "for": r["for"],
                "keep_firing_for": "0s",
                "annotations": r["annotations"],
                "labels": r["labels"],
            }
            for r in rules
        ],
    }
    code, body = g.request("POST", f"/api/ruler/grafana/api/v1/rules/{ALERT_FOLDER_UID}", payload)
    if code not in (200, 202):
        sys.exit(f"alert rules failed: {code} {body}")
    print(f"alert rules {len(rules)} rules in group '{GROUP}' (folder {ALERT_FOLDER_UID})")


if __name__ == "__main__":
    print(f"target: {g.GRAFANA_URL}  (prom={g.PROM_UID} loki={g.LOKI_UID} tempo={g.TEMPO_UID})")
    ensure_folder()
    push_dashboards()
    if "--dashboards-only" not in sys.argv:  # re-pushing rules resets their state
        push_alerts()
