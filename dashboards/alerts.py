"""Grafana Unified Alerting rules as code.

    python dashboards/alerts.py   # writes dashboards/provisioning/alerting/ai-alerts.yaml (local)
    python scripts/push_grafana.py  # pushes the same rules to Grafana Cloud via API

Design:
* Every rule has a noise guard: it only evaluates when the service has real
  traffic (> 3 req/min), so a quiet stack never false-pages (NoData -> OK).
* `for:` durations stop flapping; labels (severity, team, signal) drive routing
  and grouping; annotations carry summary, runbook, dashboard + Explore links.
"""

from __future__ import annotations

import json
import pathlib
import urllib.parse

FOLDER_UID = "ai-support-obs"
FOLDER_TITLE = "AI Support Observability"
GROUP = "ai-support"
SERVICE = "demo-service"
INR_BUDGET_PER_HOUR = 60  # ₹/hour budget for CostBudgetBurn

GUARD = " and on() (sum(rate(llm_requests_total[5m])) > 0.05)"
OK200_5 = 'sum(rate(llm_requests_total{status="200"}[5m]))'


def _soft_ratio(window: str, ver: str | None = None) -> str:
    sel = f'{{prompt_version="{ver}"}}' if ver else ""
    ok = f'{{status="200",prompt_version="{ver}"}}' if ver else '{status="200"}'
    return (f"((sum(rate(llm_soft_failures_total{sel}[{window}])) or vector(0)) / "
            f"sum(rate(llm_requests_total{ok}[{window}])))")


def _avail_err(window: str) -> str:
    return (f'(1 - sum(rate(llm_requests_total{{status!~"5..|429"}}[{window}])) / '
            f"sum(rate(llm_requests_total[{window}])))")


def _cost_per_answer(ver: str) -> str:
    return (f'(sum(rate(llm_cost_inr_total{{prompt_version="{ver}"}}[10m])) / '
            f'sum(rate(llm_requests_total{{status="200",prompt_version="{ver}"}}[10m])))')


def _p95(ver: str) -> str:
    return (f"histogram_quantile(0.95, sum by (le) (rate(llm_request_duration_seconds_bucket"
            f'{{prompt_version="{ver}"}}[10m])))')


# (uid, title, expr, threshold, for, severity, signal, summary, runbook, traceql, logql, dash)
RULES = [
    ("ai-silent-200", "Silent HTTP 200 failures high",
     _soft_ratio("5m") + GUARD, 0.10, "2m", "critical", "quality",
     "{{ humanizePercentage $values.B.Value }} of HTTP 200 answers are soft failures.",
     "HTTP looks healthy but answers are empty, fallback, off-topic or ungrounded. Open the "
     "'Silent 200 failures by reason' panel; drill into a trace with llm.soft_failure=true and "
     "check rag.relevance / rag.doc_ids on the retrieval span. Fixes: enable_hybrid_rerank "
     "(off-topic context), rollback_prompt (v2), or revert the model/prompt change.",
     "{ span.llm.soft_failure = true }", '| detected_level="warn" |= "quality="', "ai-overview"),

    ("ai-poor-retrieval", "Poor retrieval quality",
     '(sum(rate(rag_retrievals_total{outcome!="ok"}[5m])) or vector(0)) / '
     "sum(rate(rag_retrievals_total[5m]))" + GUARD, 0.25, "3m", "warning", "retrieval",
     "{{ humanizePercentage $values.B.Value }} of retrievals are empty or off-topic.",
     "Retrieved context does not cover the question's key terms. Check the 'Retrieval outcomes' "
     "and 'Context relevance' panels and rag.doc_ids on retrieval spans. Fix the index / "
     "embeddings, or enable_hybrid_rerank; enable_retrieval_gate stops paying for LLM calls "
     "on unusable context.",
     '{ span.rag.outcome != "ok" && span.rag.outcome != nil }', '|= "relevance="', "ai-overview"),

    ("ai-rag-slow", "RAG retrieval slow",
     "histogram_quantile(0.95, sum by (le) (rate(rag_retrieval_duration_seconds_bucket[5m])))"
     + GUARD, 1.0, "2m", "warning", "latency",
     "Retrieval p95 is {{ humanizeDuration $values.B.Value }}.",
     "Retrieval is the slow stage. Click an exemplar on 'Retrieval latency p95' and inspect the "
     "'retrieve knowledge_base' span duration. Check the vector store / index health.",
     '{ name = "retrieve knowledge_base" && duration > 1s }', "", "ai-overview"),

    ("ai-latency-high", "AI request latency p95 high",
     "histogram_quantile(0.95, sum by (le) (rate(llm_request_duration_seconds_bucket[5m])))"
     + GUARD, 1.5, "3m", "warning", "latency",
     "End-to-end p95 is {{ humanizeDuration $values.B.Value }}.",
     "Use the exemplar dots on the latency panels to open a slow trace and find the stage "
     "(retrieval, chat, execute_tool) with the longest span.",
     '{ span.http.route != nil && duration > 1500ms }', "", "ai-overview"),

    ("ai-mcp-retry-loop", "MCP tool retry loop",
     '(sum(rate(mcp_tool_retries_total[5m])) or vector(0)) / '
     'sum(rate(llm_requests_total{route="/agent"}[5m]))' + GUARD, 0.5, "1m", "critical", "mcp",
     "{{ $values.B.Value | printf \"%.2f\" }} MCP retries per /agent request.",
     "The agent is calling the same MCP tool repeatedly. Open a trace with mcp.retry_count >= 1: "
     "the mcp.retry span events show attempt numbers and the previous outcome. Mitigate with "
     "clamp_mcp_retries; then fix the loop condition in the agent.",
     "{ span.mcp.retry_count >= 1 }", '|= "mcp retry loop"', "ai-overview"),

    ("ai-rate-limit", "LLM 429 rate-limit burst",
     '(sum(rate(llm_requests_total{status="429"}[5m])) or vector(0)) / '
     "sum(rate(llm_requests_total[5m]))" + GUARD, 0.05, "1m", "critical", "availability",
     "{{ humanizePercentage $values.B.Value }} of requests are rate limited (429).",
     "Upstream LLM quota exhausted. Check the 'Requests by status' panel. Back off / queue, "
     "enable_retrieval_gate to cut unnecessary calls, or raise the provider quota.",
     "{ status = error && span.http.response.status_code = 429 }", '|= "status=429"',
     "ai-overview"),

    ("ai-v2-quality-regression", "Prompt v2 quality regression",
     # v1 baseline floored at 2%; if v1 has no traffic (NaN) fall back to the floor
     f"({_soft_ratio('10m', 'v2')} > 1.3 * clamp_min(({_soft_ratio('10m', 'v1')} > -1)"
     " or vector(0), 0.02))"
     ' and on() (sum(rate(llm_requests_total{prompt_version="v2"}[10m])) > 0.02)',
     0, "3m", "critical", "prompt",
     "v2 soft-failure rate is above 1.3x v1.",
     "The v2 prompt is producing worse answers than v1. Compare on 'Prompt v1 vs v2'. "
     "Roll back with POST /admin/remediation {\"action\":\"rollback_prompt\"} (dry_run first).",
     '{ span.prompt.version = "v2" && span.llm.soft_failure = true }',
     '| app_prompt_version="v2"', "ai-prompt-compare"),

    ("ai-v2-cost-regression", "Prompt v2 cost or latency regression",
     f"(({_cost_per_answer('v2')} / {_cost_per_answer('v1')}) > 1.3"
     f" or ({_p95('v2')} / {_p95('v1')}) > 1.3)"
     ' and on() (sum(rate(llm_requests_total{prompt_version="v2"}[10m])) > 0.02)',
     0, "5m", "warning", "prompt",
     "v2 costs or takes more than 1.3x v1 per answer.",
     "v2 uses ~3x tokens and a slower TTFT. Check the regression verdict row on 'Prompt v1 vs "
     "v2'. Decide whether the quality gain justifies the cost; otherwise rollback_prompt.",
     '{ span.prompt.version = "v2" }', '| app_prompt_version="v2"', "ai-prompt-compare"),

    ("ai-availability-fast-burn", "Availability SLO fast burn (99%)",
     f"({_avail_err('5m')} / 0.01 > 14.4) and ({_avail_err('30m')} / 0.01 > 14.4)" + GUARD,
     0, "1m", "critical", "slo",
     "Availability error budget burning >14.4x on 5m and 30m windows.",
     "Requests are failing (5xx or 429). Look at 'Requests by status' and the errored traces "
     "table.",
     "{ status = error }", '| detected_level=~"warn|error"', "ai-overview"),

    ("ai-quality-fast-burn", "Quality SLO fast burn (95% good answers)",
     f"({_soft_ratio('5m')} / 0.05 > 6) and ({_soft_ratio('30m')} / 0.05 > 6)" + GUARD,
     0, "2m", "critical", "slo",
     "Good-answer budget burning >6x on 5m and 30m windows.",
     "Answers are failing quality checks fast enough to exhaust the budget within hours, while "
     "HTTP availability may still look green. See 'Availability vs good-answer rate'.",
     "{ span.llm.soft_failure = true }", '|= "quality="', "ai-overview"),

    ("ai-quality-slow-burn", "Quality SLO slow burn (95% good answers)",
     f"({_soft_ratio('30m')} / 0.05 > 3) and ({_soft_ratio('2h')} / 0.05 > 3)" + GUARD,
     0, "10m", "warning", "slo",
     "Good-answer budget burning >3x on 30m and 2h windows.",
     "Sustained quality loss. Usually retrieval or prompt drift; check reasons breakdown.",
     "{ span.llm.soft_failure = true }", '|= "quality="', "ai-overview"),

    ("ai-cost-budget", "LLM spend above hourly budget",
     "sum(rate(llm_cost_inr_total[10m])) * 3600" + GUARD, INR_BUDGET_PER_HOUR, "5m",
     "warning", "cost",
     "Projected spend ₹{{ $values.B.Value | printf \"%.0f\" }}/hour exceeds the budget.",
     "Token burn is above budget. Check 'Spend ₹/hour by prompt version' and tokens/answer. "
     "Typical causes: v2 rollout, retry loops, missing retrieval gate.",
     "{ span.llm.total_tokens >= 150 }", "", "ai-overview"),

    ("ai-pii-safety-net", "PII reached the exporter safety net",
     'sum(increase(pii_redactions_total{layer=~".*safety_net"}[10m])) or vector(0)',
     0, "0s", "critical", "pii",
     "Layer-1 redaction missed {{ $values.B.Value }} PII values (caught before export).",
     "A code path set a span attribute or log field without redacting it first. The value was "
     "masked by the exporter/log safety net, but fix the source: grep new span attributes and "
     "log calls for user-supplied fields.",
     "", "", "ai-overview"),

    ("ai-cardinality-guard", "Metric cardinality guard",
     'max(count by (__name__) ({__name__=~"llm_.*|rag_.*|mcp_.*|pii_.*|remediation_.*"}))',
     400, "10m", "warning", "cardinality",
     "An AI metric has {{ $values.B.Value }} active series.",
     "A high-cardinality label probably leaked (user_id, session_id, prompt, trace_id). Check "
     "'Active series per AI metric' and the label values of the top metric.",
     "", "", "ai-overview"),

    ("ai-pipeline-degraded", "Telemetry pipeline degraded",
     '(sum(rate(otelcol_exporter_send_failed_spans_total[5m])) or vector(0))'
     ' + (sum(rate(otelcol_receiver_refused_spans_total[5m])) or vector(0))'
     ' + (sum(rate(otelcol_processor_tail_sampling_sampling_trace_dropped_too_early_total[5m]))'
     ' or vector(0))', 0, "5m", "warning", "pipeline",
     "The collector is dropping or failing to export spans.",
     "Observability blind spot: other alerts may be missing data. Check collector logs "
     "(.tools/collector.log), exporter auth and network to the OTLP gateway, memory_limiter.",
     "", "", "ai-overview"),
]

# Loki-based PII leak detector (raw PII regex over stored logs)
LOKI_PII_EXPR = (
    f'sum(count_over_time({{service_name="{SERVICE}"}} '
    r'|~ "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}|[A-Z]{5}[0-9]{4}[A-Z]|[6-9][0-9]{9}"'
    " [10m]))"
)


def _explore(grafana_url: str, ds_uid: str, ds_type: str, query: dict) -> str:
    panes = {"a": {"datasource": ds_uid, "queries": [{"refId": "A", "datasource":
                   {"type": ds_type, "uid": ds_uid}, **query}],
                   "range": {"from": "now-30m", "to": "now"}}}
    return (f"{grafana_url}/explore?schemaVersion=1&orgId=1&panes="
            + urllib.parse.quote(json.dumps(panes, separators=(",", ":"))))


def _data(prom_uid: str, expr: str, threshold: float, ds_type: str = "prometheus") -> list:
    return [
        {"refId": "A", "relativeTimeRange": {"from": 7200, "to": 0}, "datasourceUid": prom_uid,
         "model": ({"refId": "A", "expr": expr, "instant": True, "range": False,
                    "intervalMs": 15000, "maxDataPoints": 43200}
                   if ds_type == "prometheus" else
                   {"refId": "A", "expr": expr, "queryType": "instant",
                    "intervalMs": 15000, "maxDataPoints": 43200})},
        {"refId": "B", "datasourceUid": "__expr__",
         "model": {"refId": "B", "type": "reduce", "expression": "A", "reducer": "last",
                   "settings": {"mode": "dropNN"}}},
        {"refId": "C", "datasourceUid": "__expr__",
         "model": {"refId": "C", "type": "threshold", "expression": "B",
                   "conditions": [{"evaluator": {"type": "gt", "params": [threshold]}}]}},
    ]


def build_rules(prom_uid: str, loki_uid: str, tempo_uid: str, grafana_url: str) -> list[dict]:
    rules = []
    for (uid, title, expr, thr, for_, sev, signal, summary, runbook, traceql, logql,
         dash) in RULES:
        ann = {
            "summary": summary,
            "description": runbook,
            "runbook_url": f"{grafana_url}/d/{dash}",
        }
        if traceql:
            ann["explore_traces"] = _explore(grafana_url, tempo_uid, "tempo",
                                             {"queryType": "traceql", "query": traceql,
                                              "limit": 20})
        ann["explore_logs"] = _explore(
            grafana_url, loki_uid, "loki",
            {"expr": f'{{service_name="{SERVICE}"}} {logql}'.strip()})
        rules.append({
            "uid": uid, "title": title, "condition": "C",
            "data": _data(prom_uid, expr, thr),
            "noDataState": "OK", "execErrState": "Error", "for": for_,
            "annotations": ann,
            "labels": {"severity": sev, "team": "ai-platform", "signal": signal,
                       "service": SERVICE},
            "isPaused": False,
        })

    rules.append({
        "uid": "ai-pii-loki-leak", "title": "Raw PII found in Loki logs",
        "condition": "C", "data": _data(loki_uid, LOKI_PII_EXPR, 0, "loki"),
        "noDataState": "OK", "execErrState": "Error", "for": "0s",
        "annotations": {
            "summary": "{{ $values.B.Value }} log lines in the last 10m match an email/PAN/phone "
                       "pattern.",
            "description": "Redaction failed for logs. Find the lines with the Explore link, fix "
                           "the logging call, and purge the affected stream if needed.",
            "runbook_url": f"{grafana_url}/d/ai-overview",
            "explore_logs": _explore(grafana_url, loki_uid, "loki", {
                "expr": f'{{service_name="{SERVICE}"}} '
                        r'|~ "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}|[A-Z]{5}[0-9]{4}[A-Z]"'
            }),
        },
        "labels": {"severity": "critical", "team": "ai-platform", "signal": "pii",
                   "service": SERVICE},
        "isPaused": False,
    })
    return rules


def provisioning_file(grafana_url: str = "http://localhost:3000") -> dict:
    """Local otel-lgtm provisioning (datasource uids from dashboards/provisioning)."""
    return {
        "apiVersion": 1,
        "groups": [{
            "orgId": 1, "name": GROUP, "folder": FOLDER_TITLE, "interval": "30s",
            "rules": build_rules("prometheus", "loki", "tempo", grafana_url),
        }],
    }


if __name__ == "__main__":
    out = pathlib.Path(__file__).resolve().parent / "provisioning" / "alerting" / "ai-alerts.yaml"
    out.parent.mkdir(parents=True, exist_ok=True)
    # JSON is valid YAML; keeps the file free of a PyYAML dependency.
    out.write_text("# Generated by dashboards/alerts.py\n"
                   + json.dumps(provisioning_file(), indent=2, ensure_ascii=False),
                   encoding="utf-8")
    print(f"wrote {out} ({len(RULES) + 1} rules)")
