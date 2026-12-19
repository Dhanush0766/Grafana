"""Dashboards-as-code for the Customer Support AI observability stack.

    python dashboards/build.py      # writes dashboards/json/*.json

Dashboards use datasource *variables* (${prom}, ${loki}, ${tempo}, hidden) so
the same JSON works on Grafana Cloud and on the local otel-lgtm stack. Pushed to
Grafana Cloud by scripts/push_grafana.py, file-provisioned locally via
dashboards/provisioning/dashboards/ai.yaml.

Design system
-------------
* One calm first screen: header, 6 KPI tiles, the "up vs good" hero chart and
  error budgets. Deep-dive sections are collapsible rows.
* Colour has one job each. Series identity: v1 blue, v2 orange, quality violet,
  HTTP aqua. Status colours (good / warning / critical) are reserved for state
  and never reused as a series colour. Validated dark-surface steps.
* Smooth 2px lines with a soft opacity gradient, no points, recessive axes,
  legends only when there is more than one series.
"""

from __future__ import annotations

import json
import pathlib

OUT = pathlib.Path(__file__).resolve().parent / "json"
FOLDER_UID = "ai-support-obs"

PROM = {"type": "prometheus", "uid": "${prom}"}
LOKI = {"type": "loki", "uid": "${loki}"}
TEMPO = {"type": "tempo", "uid": "${tempo}"}

SERVICE = "demo-service"  # OTEL_SERVICE_NAME used by the app

# --- palette (dark-surface steps of a CVD-validated categorical order) -------
BLUE = "#338ced"     # series 1  · prompt v1, latency
ORANGE = "#e76624"   # series 2  · prompt v2
AQUA = "#00a888"     # series 3  · HTTP availability / throughput
VIOLET = "#9887ef"   # series 7  · answer quality
MAGENTA = "#e24d8b"  # series 5
NEUTRAL = "#8e8e9a"  # baselines, "other"
# status (state only, always paired with a label)
GOOD, WARN, CRIT = "#0aac23", "#d28e05", "#eb6263"
TRANSPARENT = "transparent"


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

class Layout:
    """Left-to-right, top-to-bottom placement on the 24-column grid.

    A collapsed row owns the panels added after it (Grafana stores them inside
    the row) and takes a single line of height on the page.
    """

    def __init__(self) -> None:
        self.x = self.y = self.row_h = 0
        self.panels: list[dict] = []
        self._id = 0
        self._row: dict | None = None  # currently open *collapsed* row

    def _next_id(self) -> int:
        self._id += 1
        return self._id

    def add(self, panel: dict, w: int, h: int) -> dict:
        if self.x + w > 24:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        panel["id"] = self._next_id()
        panel["gridPos"] = {"x": self.x, "y": self.y, "w": w, "h": h}
        self.x += w
        self.row_h = max(self.row_h, h)
        (self._row["panels"] if self._row else self.panels).append(panel)
        return panel

    def row(self, title: str, collapsed: bool = False) -> None:
        if self._row is not None:  # close previous collapsed row: it used 1 line
            self.y = self._row["gridPos"]["y"] + 1
        elif self.x:
            self.y += self.row_h
        self.x = self.row_h = 0
        row = {"type": "row", "id": self._next_id(), "title": title, "collapsed": collapsed,
               "gridPos": {"x": 0, "y": self.y, "w": 24, "h": 1}, "panels": []}
        self.panels.append(row)
        self.y += 1
        self._row = row if collapsed else None


# ---------------------------------------------------------------------------
# Panel helpers
# ---------------------------------------------------------------------------

def prom(expr: str, legend: str = "", ref: str = "A", exemplar: bool = False,
         instant: bool = False) -> dict:
    return {"datasource": PROM, "refId": ref, "expr": expr, "legendFormat": legend or "__auto",
            "range": not instant, "instant": instant, "exemplar": exemplar}


def thresholds(*steps: tuple[float | None, str]) -> dict:
    return {"mode": "absolute", "steps": [{"value": v, "color": c} for v, c in steps]}


def color(name: str, col: str) -> dict:
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": col}}]}


def by_version() -> list[dict]:
    return [color("v1", BLUE), color("v2", ORANGE)]


def ts(title: str, targets: list[dict], unit: str = "short", desc: str = "",
       stack: bool = False, min_: float | None = None, max_: float | None = None,
       thr: dict | None = None, overrides: list | None = None, fill: int = 16,
       bars: bool = False, single: str | None = None, decimals: int | None = None) -> dict:
    """Timeseries. `single` = fixed colour for a one-series chart (legend hidden)."""
    custom = {
        "drawStyle": "bars" if bars else "line",
        "lineInterpolation": "smooth", "lineWidth": 2, "showPoints": "never",
        "fillOpacity": 70 if bars else fill, "gradientMode": "none" if bars else "opacity",
        "barAlignment": 0, "spanNulls": True, "axisSoftMin": 0, "axisBorderShow": False,
        "axisPlacement": "auto", "axisLabel": "", "insertNulls": False,
        "stacking": {"mode": "normal" if stack else "none", "group": "A"},
        "thresholdsStyle": {"mode": "dashed" if thr else "off"},
    }
    defaults: dict = {"unit": unit, "custom": custom,
                      "color": {"mode": "fixed", "fixedColor": single} if single
                      else {"mode": "palette-classic"}}
    for key, val in (("min", min_), ("max", max_), ("decimals", decimals)):
        if val is not None:
            defaults[key] = val
    if thr:
        defaults["thresholds"] = thr
    return {
        "type": "timeseries", "title": title, "description": desc, "datasource": PROM,
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": overrides or []},
        "options": {
            "legend": {"showLegend": not single and len(targets) + (0 if single else 1) > 1,
                       "displayMode": "list", "placement": "bottom", "calcs": []},
            "tooltip": {"mode": "multi", "sort": "desc", "hideZeros": False},
        },
    }


def stat(title: str, expr: str | list[dict], unit: str = "short", desc: str = "",
         thr: dict | None = None, decimals: int | None = None, graph: bool = True,
         legend: str = "", text_mode: str = "auto") -> dict:
    targets = expr if isinstance(expr, list) else [prom(expr, legend)]
    defaults: dict = {"unit": unit, "color": {"mode": "thresholds"},
                      "thresholds": thr or thresholds((None, BLUE))}
    if decimals is not None:
        defaults["decimals"] = decimals
    return {
        "type": "stat", "title": title, "description": desc, "datasource": PROM,
        "targets": targets,
        "fieldConfig": {"defaults": defaults, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "colorMode": "value", "graphMode": "area" if graph else "none",
            "textMode": text_mode, "justifyMode": "center", "orientation": "auto",
            "wideLayout": True, "showPercentChange": False,
        },
    }


def budget_bars(title: str, targets: list[dict], desc: str) -> dict:
    return {
        "type": "bargauge", "title": title, "description": desc, "datasource": PROM,
        "targets": targets,
        "fieldConfig": {"defaults": {
            "unit": "percentunit", "min": 0, "max": 1, "decimals": 0,
            "color": {"mode": "thresholds"},
            "thresholds": thresholds((None, CRIT), (0.25, WARN), (0.5, GOOD)),
        }, "overrides": []},
        "options": {
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "orientation": "horizontal", "displayMode": "gradient", "valueMode": "color",
            "namePlacement": "top", "showUnfilled": True, "sizing": "auto",
            "minVizHeight": 16, "maxVizHeight": 28,
        },
    }


def traces_table(title: str, traceql: str, desc: str = "", limit: int = 20) -> dict:
    return {
        "type": "table", "title": title, "description": desc, "datasource": TEMPO,
        "targets": [{"datasource": TEMPO, "refId": "A", "queryType": "traceql",
                     "query": traceql, "limit": limit, "tableType": "traces"}],
        "fieldConfig": {"defaults": {"custom": {"align": "auto", "cellOptions":
                                                {"type": "auto"}}}, "overrides": []},
        "options": {"showHeader": True, "cellHeight": "sm"},
    }


def logs(title: str, expr: str, desc: str = "") -> dict:
    return {
        "type": "logs", "title": title, "description": desc, "datasource": LOKI,
        "targets": [{"datasource": LOKI, "refId": "A", "expr": expr, "queryType": "range"}],
        "options": {"showTime": True, "wrapLogMessage": True, "enableLogDetails": True,
                    "sortOrder": "Descending", "dedupStrategy": "none",
                    "prettifyLogMessage": False, "showCommonLabels": False,
                    "showLabels": False},
    }


def text(md: str, title: str = "", transparent: bool = False) -> dict:
    return {"type": "text", "title": title, "transparent": transparent,
            "options": {"mode": "markdown", "content": md,
                        "code": {"language": "plaintext", "showLineNumbers": False}}}


def alert_list(title: str) -> dict:
    return {
        "type": "alertlist", "title": title,
        "options": {
            "viewMode": "list", "groupMode": "default", "maxItems": 20, "sortOrder": 3,
            "dashboardAlerts": False, "alertName": "",
            "alertInstanceLabelFilter": '{team="ai-platform"}',
            "stateFilter": {"firing": True, "pending": True, "normal": False, "error": True,
                            "noData": False},
            "showInstances": False,
        },
    }


def variables() -> dict:
    def ds(name: str, kind: str, regex: str) -> dict:
        return {"name": name, "type": "datasource", "query": kind, "regex": regex,
                "hide": 2, "refresh": 1, "current": {}}

    return {"list": [
        ds("prom", "prometheus", "/.*-prom$|^Prometheus$/"),
        ds("loki", "loki", "/.*-logs$|^Loki$/"),
        ds("tempo", "tempo", "/.*-traces$|^Tempo$/"),
    ]}


def dashboard(uid: str, title: str, layout: Layout, desc: str, links: list[dict]) -> dict:
    return {
        "uid": uid, "title": title, "description": desc,
        "tags": ["ai", "llm", "rag", "mcp"],
        "timezone": "browser", "refresh": "30s", "schemaVersion": 39, "editable": True,
        "time": {"from": "now-30m", "to": "now"},
        "timepicker": {"refresh_intervals": ["10s", "30s", "1m", "5m"]},
        "graphTooltip": 1, "templating": variables(), "links": links,
        "annotations": {"list": [{
            "name": "Remediations", "enable": True, "iconColor": VIOLET,
            "datasource": LOKI, "expr": f'{{service_name="{SERVICE}"}} |= "remediation applied"',
            "titleFormat": "Remediation", "textFormat": "{{__line__}}",
        }]},
        "panels": layout.panels,
    }


def header(title: str, subtitle: str, chips: list[str]) -> dict:
    chip_line = " &nbsp;·&nbsp; ".join(chips)
    return text(f"## {title}\n{subtitle}\n\n<small>{chip_line}</small>", transparent=True)


# ---------------------------------------------------------------------------
# Shared PromQL
# ---------------------------------------------------------------------------

W = "$__rate_interval"
REQ = "sum(rate(llm_requests_total[5m]))"
OK200 = 'sum(rate(llm_requests_total{status="200"}[5m]))'
AVAIL = 'sum(rate(llm_requests_total{status!~"5..|429"}[5m])) / sum(rate(llm_requests_total[5m]))'
GOOD_EXPR = f"1 - (sum(rate(llm_soft_failures_total[5m])) or vector(0)) / {OK200}"
SOFT_RATIO = f"(sum(rate(llm_soft_failures_total[5m])) or vector(0)) / {OK200}"
AVAIL_SLO, QUALITY_SLO = 0.99, 0.95
COLLECTOR = 'job=~".*otel.*col.*"'

LINK_OVERVIEW = {"title": "Overview", "url": "/d/ai-overview", "type": "link",
                 "icon": "dashboard", "keepTime": True}
LINK_COMPARE = {"title": "Prompt v1 vs v2", "url": "/d/ai-prompt-compare", "type": "link",
                "icon": "dashboard", "keepTime": True}


def q(by: str, metric: str, quantile: float, window: str = W) -> str:
    return (f"histogram_quantile({quantile}, sum by (le{', ' + by if by else ''}) "
            f"(rate({metric}_bucket[{window}])))")


# ---------------------------------------------------------------------------
# Dashboard 1: AI Reliability Overview
# ---------------------------------------------------------------------------

def overview() -> dict:
    L = Layout()

    L.add(header(
        "Customer Support AI",
        "We don't just prove the assistant is **up**. We prove its answers are **good**.",
        ["RAG + MCP agent", "OpenTelemetry → collector (PII scrub, tail sampling)",
         "SLOs: 99% available · 95% good answers"]), 24, 3)

    # -- KPI strip -----------------------------------------------------------
    L.add(stat("Throughput", REQ, "reqps", decimals=2,
               thr=thresholds((None, AQUA))), 4, 5)
    L.add(stat("HTTP availability", AVAIL, "percentunit", decimals=1,
               desc="Non-5xx, non-429 responses / all responses (5m).",
               thr=thresholds((None, CRIT), (0.95, WARN), (AVAIL_SLO, GOOD))), 4, 5)
    L.add(stat("Good answers", GOOD_EXPR, "percentunit", decimals=1,
               desc="1 − soft failures / HTTP 200 answers (5m). A soft failure is an empty, "
                    "fallback, no-context, off-topic or ungrounded answer served with HTTP 200.",
               thr=thresholds((None, CRIT), (0.9, WARN), (QUALITY_SLO, GOOD))), 4, 5)
    L.add(stat("p95 latency", q("", "llm_request_duration_seconds", 0.95, "5m"), "s",
               decimals=2, thr=thresholds((None, GOOD), (1, WARN), (2, CRIT))), 4, 5)
    L.add(stat("p95 time to first token", q("", "llm_ttft_seconds", 0.95, "5m"), "s",
               decimals=2, thr=thresholds((None, GOOD), (0.3, WARN), (0.5, CRIT))), 4, 5)
    L.add(stat("Spend / hour", "sum(rate(llm_cost_inr_total[5m])) * 3600", "currencyINR",
               decimals=2, desc="Projected hourly INR inference spend from token usage × "
                                "price table (LLM_PRICE_*_PER_M, USD_TO_INR).",
               thr=thresholds((None, GOOD), (60, WARN), (150, CRIT))), 4, 5)

    # -- Hero: up vs good + budgets -----------------------------------------
    L.add(ts("Up vs good", [
        prom(AVAIL, "HTTP availability"),
        prom(GOOD_EXPR, "Good answers", "B"),
    ], "percentunit", min_=0, max_=1, fill=10, decimals=1,
        desc="HTTP can stay at 100% while answers silently fail. The gap between the lines "
             "is what classic RED dashboards miss. Dashed line: 95% quality SLO.",
        thr=thresholds((None, TRANSPARENT), (QUALITY_SLO, NEUTRAL)),
        overrides=[color("HTTP availability", AQUA), color("Good answers", VIOLET)]), 16, 9)
    L.add(budget_bars("Error budget left · 1h window", [
        prom(f"clamp_min(1 - (1 - (sum(rate(llm_requests_total{{status!~\"5..|429\"}}[1h])) / "
             f"sum(rate(llm_requests_total[1h])))) / {1 - AVAIL_SLO:.2f}, 0)",
             "Availability · 99%", instant=True),
        prom(f"clamp_min(1 - ((sum(rate(llm_soft_failures_total[1h])) or vector(0)) / "
             f"sum(rate(llm_requests_total{{status=\"200\"}}[1h]))) / {1 - QUALITY_SLO:.2f}, 0)",
             "Good answers · 95%", "B", instant=True),
    ], "Share of each SLO's error budget not yet consumed over the last hour "
       "(short window for the demo; production would use 28d)."), 8, 5)
    L.add(stat("Silent 200s / min",
               "sum(rate(llm_soft_failures_total[5m])) * 60 or vector(0)", "short",
               decimals=1, graph=False,
               desc="HTTP 200 answers that failed the quality check, per minute.",
               thr=thresholds((None, GOOD), (1, WARN), (5, CRIT))), 4, 4)
    L.add(stat("On-topic retrieval",
               'sum(rate(rag_retrievals_total{outcome="ok"}[5m])) / '
               "sum(rate(rag_retrievals_total[5m]))", "percentunit", decimals=1, graph=False,
               desc="Share of retrievals whose context covers the question's key terms.",
               thr=thresholds((None, CRIT), (0.8, WARN), (0.95, GOOD))), 4, 4)

    # -- Answer quality ------------------------------------------------------
    L.row("Answer quality")
    L.add(ts("Silent failures by reason", [
        prom("sum by (reason) (rate(llm_soft_failures_total[$__rate_interval])) * 60",
             "{{reason}}"),
    ], "short", bars=True, stack=True, decimals=1,
        desc="Per minute. empty · fallback · no_context · off_topic (context doesn't match the "
             "question) · ungrounded (answer not supported by context).",
        overrides=[color("off_topic", ORANGE), color("ungrounded", MAGENTA),
                   color("empty", CRIT), color("fallback", WARN),
                   color("no_context", NEUTRAL)]), 12, 8)
    L.add(ts("Retrieval outcomes", [
        prom("sum by (outcome) (rate(rag_retrievals_total[$__rate_interval]))", "{{outcome}}"),
    ], "reqps", stack=True, fill=30,
        overrides=[color("ok", AQUA), color("low_relevance", ORANGE), color("empty", CRIT)]),
        6, 8)
    L.add(ts("Relevance & groundedness", [
        prom(q("", "rag_retrieval_relevance", 0.5), "context relevance p50"),
        prom(q("", "rag_groundedness_score", 0.5), "answer groundedness p50", "B"),
    ], "percentunit", min_=0, max_=1, fill=0,
        desc="Relevance: share of the question's key terms covered by retrieved context. "
             "Groundedness: share of answer terms found in the context.",
        overrides=[color("context relevance p50", AQUA),
                   color("answer groundedness p50", VIOLET)]), 6, 8)

    # -- Latency -------------------------------------------------------------
    L.row("Latency · exemplar dots link to traces")
    L.add(ts("Request latency", [
        prom(q("", "llm_request_duration_seconds", 0.5), "p50", "A", exemplar=True),
        prom(q("", "llm_request_duration_seconds", 0.95), "p95", "B", exemplar=True),
        prom(q("", "llm_request_duration_seconds", 0.99), "p99", "C", exemplar=True),
    ], "s", fill=0, overrides=[color("p50", NEUTRAL), color("p95", BLUE),
                               color("p99", MAGENTA)]), 8, 8)
    L.add(ts("Time to first token · p95", [
        prom(q("prompt_version", "llm_ttft_seconds", 0.95), "{{prompt_version}}",
             exemplar=True),
    ], "s", fill=0, overrides=by_version()), 8, 8)
    L.add(ts("Responses by status", [
        prom("sum by (status) (rate(llm_requests_total[$__rate_interval]))", "{{status}}"),
    ], "reqps", stack=True, fill=30,
        overrides=[color("200", AQUA), color("429", CRIT), color("500", MAGENTA)]), 8, 8)

    # -- Collapsible deep dives ---------------------------------------------
    L.row("SLO burn rate", collapsed=True)
    L.add(ts("Burn rate · 1 = exactly on budget", [
        prom(f"(1 - ({AVAIL})) / {1 - AVAIL_SLO:.2f}", "availability"),
        prom(f"({SOFT_RATIO}) / {1 - QUALITY_SLO:.2f}", "good answers", "B"),
    ], "short", fill=0, decimals=1,
        desc="Fast-burn alerts fire when both the 5m and 30m windows exceed 14.4× "
             "(availability) or 6× (quality).",
        thr=thresholds((None, TRANSPARENT), (1, NEUTRAL), (6, CRIT)),
        overrides=[color("availability", AQUA), color("good answers", VIOLET)]), 24, 8)

    L.row("RAG & MCP tools", collapsed=True)
    L.add(ts("Retrieval latency · p95", [
        prom(q("", "rag_retrieval_duration_seconds", 0.95), "retrieval", exemplar=True),
    ], "s", fill=10, single=BLUE), 8, 8)
    L.add(ts("MCP calls by tool", [
        prom("sum by (tool, outcome) (rate(mcp_tool_calls_total[$__rate_interval]))",
             "{{tool}} · {{outcome}}"),
    ], "reqps", stack=True, fill=30), 8, 8)
    L.add(ts("MCP retries per /agent call", [
        prom('(sum(rate(mcp_tool_retries_total[$__rate_interval])) or vector(0)) / '
             'sum(rate(llm_requests_total{route="/agent"}[$__rate_interval]))', "retries"),
    ], "short", fill=10, single=ORANGE, decimals=2,
        thr=thresholds((None, TRANSPARENT), (0.5, CRIT)),
        desc="Alert threshold 0.5 (dashed). A runaway loop shows up as a step to 2."), 8, 8)

    L.row("Cost & tokens", collapsed=True)
    L.add(ts("Spend / hour by prompt version", [
        prom("sum by (prompt_version) (rate(llm_cost_inr_total[$__rate_interval])) * 3600",
             "{{prompt_version}}"),
    ], "currencyINR", stack=True, fill=30, overrides=by_version()), 8, 8)
    L.add(ts("Tokens / s", [
        prom("sum by (type) (rate(llm_tokens_total[$__rate_interval]))", "{{type}}"),
    ], "short", stack=True, fill=30, overrides=[color("input", BLUE), color("output", AQUA)]),
        8, 8)
    L.add(stat("Spend per 1k answers",
               f"sum(rate(llm_cost_inr_total[5m])) / {OK200} * 1000", "currencyINR",
               decimals=2, thr=thresholds((None, BLUE))), 4, 4)
    L.add(stat("Spend in range", "sum(increase(llm_cost_inr_total[$__range]))",
               "currencyINR", decimals=2, graph=False, thr=thresholds((None, BLUE))), 4, 4)
    L.add(stat("Tokens / answer",
               f"sum(rate(llm_tokens_total[5m])) / {OK200}", "short", decimals=0,
               thr=thresholds((None, BLUE))), 4, 4)
    L.add(stat("USD in range", "sum(increase(llm_cost_usd_total[$__range]))",
               "currencyUSD", decimals=3, graph=False, thr=thresholds((None, NEUTRAL))), 4, 4)

    L.row("Privacy & cardinality", collapsed=True)
    L.add(ts("PII redacted · per minute", [
        prom("sum by (entity) (rate(pii_redactions_total{layer=\"app\"}[$__rate_interval])) * 60",
             "{{entity}}"),
    ], "short", stack=True, fill=30,
        desc="Layer 1 (in the request handler). Layers 2 (exporter / log filter) and 3 "
             "(collector transform) are safety nets.",
        overrides=[color("email", BLUE), color("phone", AQUA), color("pan", VIOLET),
                   color("aadhaar", MAGENTA)]), 12, 8)
    L.add(stat("Safety-net catches", 'sum(increase(pii_redactions_total{layer=~".*safety_net"}'
               '[$__range])) or vector(0)', "short", decimals=0, graph=False,
               desc="Values layer 1 missed and the exporter caught. Should be 0.",
               thr=thresholds((None, GOOD), (1, CRIT))), 4, 4)
    L.add(stat("Raw PII lines in Loki", [{
        "datasource": LOKI, "refId": "A", "queryType": "instant",
        "expr": f'sum(count_over_time({{service_name="{SERVICE}"}} '
                r'|~ "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}|[A-Z]{5}[0-9]{4}[A-Z]" '
                '[$__range])) or vector(0)'}], "short", decimals=0, graph=False,
        desc="Regex scan of stored logs for emails and PAN numbers. Should be 0.",
        thr=thresholds((None, GOOD), (1, CRIT))), 4, 4)
    L.add(text("**Allowed labels**  \nroute · prompt_version · status · model · type · tool · "
               "outcome · reason · entity · layer\n\n**Never labels**  \nuser_id · session_id · "
               "prompt · trace_id · request_id. They live on spans (hashed) and log fields; "
               "trace_id reaches Prometheus only as an exemplar.", "Cardinality contract"),
          8, 4)
    L.add(stat("PII entities redacted", "sum(increase(pii_redactions_total[$__range])) or "
               "vector(0)", "short", decimals=0, graph=False,
               thr=thresholds((None, VIOLET))), 8, 4)
    L.add(ts("Active series per metric", [
        prom('count by (__name__) ({__name__=~"llm_.*|rag_.*|mcp_.*|pii_.*|remediation_.*"})',
             "{{__name__}}"),
    ], "short", fill=0,
        desc="Flat while traffic grows = bounded labels. Guard alert at 400 series."), 24, 8)

    L.row("Telemetry pipeline · tail-sampling receipt", collapsed=True)
    L.add(ts("Spans received vs exported", [
        prom(f'sum(rate(otelcol_receiver_accepted_spans_total{{{COLLECTOR}}}'
             '[$__rate_interval]))', "received"),
        prom(f'sum(rate(otelcol_exporter_sent_spans_total{{{COLLECTOR}}}[$__rate_interval]))',
             "exported", "B"),
    ], "short", fill=20, overrides=[color("received", NEUTRAL), color("exported", BLUE)]),
        10, 8)
    L.add(ts("Traces kept per policy", [
        prom('sum by (policy) (rate(otelcol_processor_tail_sampling_count_traces_sampled'
             f'_total{{{COLLECTOR},sampled="true"}}[$__rate_interval]))', "{{policy}}"),
    ], "short", fill=0, desc="A trace can match several policies."), 8, 8)
    L.add(stat("Span volume saved",
               f'1 - sum(rate(otelcol_exporter_sent_spans_total{{{COLLECTOR}}}[$__range])) '
               f'/ sum(rate(otelcol_receiver_accepted_spans_total{{{COLLECTOR}}}[$__range]))',
               "percentunit", decimals=0, graph=False, thr=thresholds((None, GOOD)),
               desc="Share of spans not shipped to the backend, while 100% of errors, slow, "
                    "low-quality, retry and high-cost traces are kept."), 6, 4)
    L.add(stat("Pipeline failures",
               f'(sum(increase(otelcol_exporter_send_failed_spans_total{{{COLLECTOR}}}'
               '[$__range])) or vector(0)) + (sum(increase(otelcol_receiver_refused_spans_total'
               f'{{{COLLECTOR}}}[$__range])) or vector(0))',
               "short", decimals=0, graph=False, thr=thresholds((None, GOOD), (1, WARN))), 6, 4)

    # -- Investigate (always open) -------------------------------------------
    L.row("Investigate")
    L.add(alert_list("Firing & pending"), 8, 10)
    L.add(traces_table("Silent-failure traces", "{ span.llm.soft_failure = true }",
                       "HTTP 200 traces whose answer failed the quality check."), 8, 10)
    L.add(traces_table("Slow or errored traces",
                       '{ resource.service.name = "' + SERVICE + '" && '
                       '(duration > 1s || status = error) && span.http.route != nil }'), 8, 10)
    L.add(logs("Warnings & errors · click a line for its trace",
               f'{{service_name="{SERVICE}"}} | detected_level=~"warn|error"'), 24, 9)

    return dashboard(
        "ai-overview", "AI Reliability Overview", L,
        "Customer Support AI: up vs good, SLOs, latency, RAG quality, MCP, cost, PII, pipeline.",
        [LINK_COMPARE],
    )


# ---------------------------------------------------------------------------
# Dashboard 2: prompt v1 vs v2
# ---------------------------------------------------------------------------

def verdict(title: str, v2: str, v1: str, desc: str) -> dict:
    s = stat(title, f"({v2}) / ({v1})", "x", decimals=2, graph=False, desc=desc,
             thr=thresholds((None, GOOD), (1.1, WARN), (1.3, CRIT)))
    return s


def compare() -> dict:
    L = Layout()

    lat = q("prompt_version", "llm_request_duration_seconds", 0.95)
    ttft = q("prompt_version", "llm_ttft_seconds", 0.95)
    tok = ("sum by (prompt_version) (rate(llm_tokens_total[$__rate_interval])) / "
           "sum by (prompt_version) (rate(llm_requests_total{status=\"200\"}[$__rate_interval]))")
    cost = ("sum by (prompt_version) (rate(llm_cost_inr_total[$__rate_interval])) / "
            "sum by (prompt_version) (rate(llm_requests_total{status=\"200\"}[$__rate_interval]))"
            " * 1000")
    soft = ("(sum by (prompt_version) (rate(llm_soft_failures_total[$__rate_interval])) or "
            "0 * sum by (prompt_version) (rate(llm_requests_total[$__rate_interval]))) / "
            "sum by (prompt_version) (rate(llm_requests_total{status=\"200\"}[$__rate_interval]))")
    grounded = q("prompt_version", "rag_groundedness_score", 0.5)
    err = ("(sum by (prompt_version) (rate(llm_requests_total{status!=\"200\"}"
           "[$__rate_interval])) or 0 * sum by (prompt_version) (rate(llm_requests_total"
           "[$__rate_interval]))) / sum by (prompt_version) (rate(llm_requests_total"
           "[$__rate_interval]))")

    def v(expr: str, ver: str, window: str = "10m") -> str:
        return (expr.replace("$__rate_interval", window)
                .replace("sum by (prompt_version)", "sum")
                .replace("sum by (le, prompt_version)", "sum by (le)")
                .replace("llm_requests_total{status=\"200\"}",
                         f"llm_requests_total{{status=\"200\",prompt_version=\"{ver}\"}}")
                .replace("llm_requests_total[", f"llm_requests_total{{prompt_version=\"{ver}\"}}[")
                .replace("_bucket[", f"_bucket{{prompt_version=\"{ver}\"}}[")
                .replace("llm_tokens_total[", f"llm_tokens_total{{prompt_version=\"{ver}\"}}[")
                .replace("llm_cost_inr_total[", f"llm_cost_inr_total{{prompt_version=\"{ver}\"}}[")
                .replace("llm_soft_failures_total[",
                         f"llm_soft_failures_total{{prompt_version=\"{ver}\"}}["))

    L.add(header(
        "Prompt v1 vs v2",
        "Is the new prompt worth it? Every tile is **v2 ÷ v1** over the last 10 minutes: "
        "green below 1.1×, amber to 1.3×, red above.",
        ["v1 in blue, v2 in orange", "Regression alerts: quality > 1.3× (critical), "
         "cost or latency > 1.3× (warning)", "Fix: rollback_prompt"]), 24, 3)

    L.add(verdict("Latency p95", v(lat, "v2"), v(lat, "v1"), "v2 p95 ÷ v1 p95"), 4, 4)
    L.add(verdict("Time to first token", v(ttft, "v2"), v(ttft, "v1"), "v2 ÷ v1"), 4, 4)
    L.add(verdict("Tokens / answer", v(tok, "v2"), v(tok, "v1"), "v2 ÷ v1"), 4, 4)
    L.add(verdict("Cost / answer", v(cost, "v2"), v(cost, "v1"), "v2 ÷ v1"), 4, 4)
    L.add(verdict("Silent-failure rate",
                  f"clamp_min({v(soft, 'v2')}, 0.01)", f"clamp_min({v(soft, 'v1')}, 0.01)",
                  "v2 ÷ v1, each floored at 1% so a clean v1 can't divide by zero"), 4, 4)
    L.add(verdict("Groundedness loss", v(grounded, "v1"), v(grounded, "v2"),
                  "v1 ÷ v2: above 1 means v2 answers are less grounded in the context"), 4, 4)

    L.row("Side by side")
    for title, expr, unit, dec in (
        ("Latency p95", lat, "s", 2),
        ("Time to first token p95", ttft, "s", 2),
        ("Tokens per answer", tok, "short", 0),
        ("Cost per 1k answers", cost, "currencyINR", 2),
        ("Silent-failure rate", soft, "percentunit", 0),
        ("Groundedness p50", grounded, "percentunit", 0),
    ):
        L.add(ts(title, [prom(expr, "{{prompt_version}}")], unit, fill=8, decimals=dec,
                 overrides=by_version()), 8, 7)
    L.add(ts("Error rate", [prom(err, "{{prompt_version}}")], "percentunit", fill=8,
             overrides=by_version()), 8, 7)
    L.add(ts("Traffic share", [
        prom("sum by (prompt_version) (rate(llm_requests_total[$__rate_interval]))",
             "{{prompt_version}}")], "reqps", stack=True, fill=40, overrides=by_version()),
        8, 7)
    L.add(ts("Silent failures by reason", [
        prom("sum by (prompt_version, reason) (rate(llm_soft_failures_total[$__rate_interval]))"
             " * 60", "{{prompt_version}} · {{reason}}")], "short", bars=True, stack=True),
        8, 7)

    L.row("Evidence")
    L.add(traces_table("v2 traces with silent failures",
                       '{ span.prompt.version = "v2" && span.llm.soft_failure = true }'), 12, 9)
    L.add(logs("v2 request logs", f'{{service_name="{SERVICE}"}} | app_prompt_version="v2"'),
          12, 9)

    return dashboard(
        "ai-prompt-compare", "Prompt v1 vs v2", L,
        "Side-by-side latency, TTFT, tokens, cost and quality by prompt_version, "
        "with a v2 ÷ v1 regression verdict.",
        [LINK_OVERVIEW],
    )


def all_dashboards() -> list[dict]:
    return [overview(), compare()]


def iter_panels(dash: dict):
    for p in dash["panels"]:
        yield p
        yield from p.get("panels", [])


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    for d in all_dashboards():
        path = OUT / f"{d['uid']}.json"
        path.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"wrote {path.relative_to(OUT.parent.parent)} "
              f"({sum(1 for _ in iter_panels(d))} panels)")
