"""Tiny Grafana HTTP API client (stdlib only).

Reads GRAFANA_URL + GRAFANA_SA_TOKEN from the environment or ./.env.
Falls back to local otel-lgtm (http://localhost:3000, admin/admin).
Queries Prometheus / Loki / Tempo through Grafana's datasource proxy, so the
same scripts work against Grafana Cloud and the local stack.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_env(path: pathlib.Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env()

GRAFANA_URL = os.getenv("GRAFANA_URL", "http://localhost:3000").rstrip("/")
TOKEN = os.getenv("GRAFANA_SA_TOKEN")
IS_CLOUD = "grafana.net" in GRAFANA_URL

# Datasource UIDs: Grafana Cloud managed vs. local otel-lgtm provisioning
PROM_UID = os.getenv("PROM_UID", "grafanacloud-prom" if IS_CLOUD else "prometheus")
LOKI_UID = os.getenv("LOKI_UID", "grafanacloud-logs" if IS_CLOUD else "loki")
TEMPO_UID = os.getenv("TEMPO_UID", "grafanacloud-traces" if IS_CLOUD else "tempo")


def _headers() -> dict[str, str]:
    if TOKEN:
        return {"Authorization": f"Bearer {TOKEN}"}
    basic = base64.b64encode(b"admin:admin").decode()
    return {"Authorization": f"Basic {basic}"}


def request(method: str, path: str, body: object | None = None, extra: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {**_headers(), "Content-Type": "application/json", **(extra or {})}
    req = urllib.request.Request(GRAFANA_URL + path, data=data, headers=headers, method=method)
    for attempt in range(4):  # ride out transient DNS / network blips
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, raw.decode(errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


def get(path: str):
    return request("GET", path)


def prom_query(expr: str):
    q = urllib.parse.urlencode({"query": expr})
    _, body = get(f"/api/datasources/proxy/uid/{PROM_UID}/api/v1/query?{q}")
    return body


def prom_series_names(match: str) -> list[str]:
    q = urllib.parse.urlencode({"match[]": match})
    _, body = get(f"/api/datasources/proxy/uid/{PROM_UID}/api/v1/series?{q}")
    return sorted({s["__name__"] for s in (body or {}).get("data", [])})


def prom_exemplars(expr: str, start: float, end: float):
    q = urllib.parse.urlencode({"query": expr, "start": start, "end": end})
    _, body = get(f"/api/datasources/proxy/uid/{PROM_UID}/api/v1/query_exemplars?{q}")
    return body


def loki_query(expr: str, start_ns: int, end_ns: int, limit: int = 100):
    q = urllib.parse.urlencode(
        {"query": expr, "start": start_ns, "end": end_ns, "limit": limit, "direction": "backward"}
    )
    _, body = get(f"/api/datasources/proxy/uid/{LOKI_UID}/loki/api/v1/query_range?{q}")
    return body


def tempo_trace(trace_id: str):
    return get(f"/api/datasources/proxy/uid/{TEMPO_UID}/api/traces/{trace_id}")


def tempo_search(traceql: str, start: int, end: int, limit: int = 20):
    q = urllib.parse.urlencode({"q": traceql, "start": start, "end": end, "limit": limit})
    return get(f"/api/datasources/proxy/uid/{TEMPO_UID}/api/search?{q}")
