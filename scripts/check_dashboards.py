"""Run every Prometheus panel query of the generated dashboards and report
which return data, which are empty and which error.

    python scripts/check_dashboards.py
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "dashboards")]

import grafana_api as g  # noqa: E402
from build import all_dashboards, iter_panels  # noqa: E402


def main() -> int:
    bad = 0
    for dash in all_dashboards():
        print(f"\n== {dash['title']}")
        for panel in iter_panels(dash):
            for t in panel.get("targets", []):
                if t.get("datasource", {}).get("type") != "prometheus":
                    continue
                expr = (t["expr"].replace("$__rate_interval", "2m").replace("$__range", "30m"))
                body = g.prom_query(expr)
                if not isinstance(body, dict) or body.get("status") != "success":
                    bad += 1
                    print(f"  ERROR  {panel['title']}: {str(body)[:200]}")
                    continue
                result = body["data"]["result"]
                status = "ok   " if result else "empty"
                print(f"  {status}  {panel['title']}"
                      + (f" [{t.get('legendFormat')}]" if len(panel["targets"]) > 1 else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
