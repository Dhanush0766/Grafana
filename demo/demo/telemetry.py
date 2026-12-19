"""OpenTelemetry bootstrap for the customer-support demo.

Traces, metrics (with exemplars) and logs are exported over OTLP/HTTP. The
exporters read the standard OTEL_EXPORTER_OTLP_* env vars, so the same code
ships to:
  * the local otel-lgtm collector  (OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318)
  * a local otelcol-contrib that forwards to Grafana Cloud (tail sampling on)
  * Grafana Cloud's OTLP gateway directly (endpoint + Basic auth header)

Metric names follow OTel conventions; Prometheus/Mimir translates them, e.g.
llm.request.duration (unit s) -> llm_request_duration_seconds.

Cardinality contract: metric labels are limited to small enums
(route, prompt_version, status, model, tool, outcome, reason, entity, type).
user_id, session_id, prompt text, request_id and trace_id never become labels;
trace_id reaches Prometheus only as an exemplar.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status

from .pii import redact

log = logging.getLogger("customer_support")

_CONFIGURED = False

# ---------------------------------------------------------------------------
# Instruments (created against the global proxy; bound once the SDK is set)
# ---------------------------------------------------------------------------

meter = metrics.get_meter("customer-support-demo", "1.0.0")

REQUESTS = meter.create_counter(
    "llm.requests", description="AI requests by route, prompt_version and HTTP status"
)
REQUEST_DURATION = meter.create_histogram(
    "llm.request.duration", unit="s", description="End-to-end AI request latency"
)
TTFT = meter.create_histogram("llm.ttft", unit="s", description="Time to first token")
TOKENS = meter.create_counter("llm.tokens", description="Tokens by type (input/output)")
COST_USD = meter.create_counter("llm.cost.usd", description="Estimated inference cost in USD")
COST_INR = meter.create_counter("llm.cost.inr", description="Estimated inference cost in INR")
SOFT_FAILURES = meter.create_counter(
    "llm.soft_failures", description="HTTP 200 answers that are actually failures"
)
INFERENCE_SKIPPED = meter.create_counter(
    "llm.inference.skipped", description="LLM calls avoided by the retrieval gate"
)
RETRIEVALS = meter.create_counter("rag.retrievals", description="Retrievals by outcome")
RETRIEVAL_DURATION = meter.create_histogram(
    "rag.retrieval.duration", unit="s", description="Retrieval latency"
)
RETRIEVAL_TOP_SCORE = meter.create_histogram(
    "rag.retrieval.top_score", description="Top-1 cosine similarity of retrieved docs"
)
RETRIEVAL_RELEVANCE = meter.create_histogram(
    "rag.retrieval.relevance", description="Share of question key terms covered by context"
)
GROUNDEDNESS = meter.create_histogram(
    "rag.groundedness.score", description="Answer/context token overlap (0..1)"
)
MCP_CALLS = meter.create_counter("mcp.tool.calls", description="MCP tool calls by outcome")
MCP_RETRIES = meter.create_counter("mcp.tool.retries", description="MCP tool retry attempts")
MCP_DURATION = meter.create_histogram(
    "mcp.tool.duration", unit="s", description="MCP tool call latency"
)
PII_REDACTIONS = meter.create_counter(
    "pii.redactions", description="PII entities redacted, by entity and layer"
)
REMEDIATIONS = meter.create_counter(
    "remediation.actions", description="Operator remediation actions applied"
)

# Buckets tuned to mock-mode timings (TTFT 120ms v1 / 360ms v2, slow_rag +2.1s)
_LATENCY_BUCKETS = [0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1, 1.5, 2, 2.5, 3, 5, 10]
_TTFT_BUCKETS = [0.05, 0.1, 0.125, 0.15, 0.2, 0.3, 0.4, 0.5, 0.75, 1, 2, 5]
_FAST_BUCKETS = [0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 2.5, 5]
_SCORE_BUCKETS = [0.0, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]


def _views() -> list[View]:
    def hist(name: str, buckets: list[float]) -> View:
        return View(
            instrument_name=name,
            aggregation=ExplicitBucketHistogramAggregation(boundaries=buckets),
        )

    return [
        hist("llm.request.duration", _LATENCY_BUCKETS),
        hist("llm.ttft", _TTFT_BUCKETS),
        hist("rag.retrieval.duration", _FAST_BUCKETS),
        hist("mcp.tool.duration", _FAST_BUCKETS),
        hist("rag.retrieval.top_score", _SCORE_BUCKETS),
        hist("rag.groundedness.score", _SCORE_BUCKETS),
        hist("rag.retrieval.relevance", _SCORE_BUCKETS),
    ]


# ---------------------------------------------------------------------------
# Layer-2 PII safety net for spans
# ---------------------------------------------------------------------------


def _clean_attrs(attrs, counter_layer: str):  # type: ignore[no-untyped-def]
    if not attrs:
        return attrs
    cleaned = {}
    for key, value in attrs.items():
        if isinstance(value, str):
            value, counts = redact(value)
            for entity, n in counts.items():
                PII_REDACTIONS.add(n, {"entity": entity, "layer": counter_layer})
        elif isinstance(value, (list, tuple)) and value and isinstance(value[0], str):
            value = tuple(redact(v)[0] for v in value)
        cleaned[key] = value
    return cleaned


class RedactingSpanExporter(SpanExporter):
    """Wraps an exporter and scrubs PII from span attributes, events and status.

    Anything caught here means layer 1 missed it, so it is counted with
    layer="exporter_safety_net" -- this should stay at zero.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        layer = "exporter_safety_net"
        cleaned = []
        for s in spans:
            events = [
                Event(e.name, _clean_attrs(e.attributes, layer), e.timestamp) for e in s.events
            ]
            status = s.status
            if status.description:
                status = Status(status.status_code, redact(status.description)[0])
            cleaned.append(
                ReadableSpan(
                    name=redact(s.name)[0],
                    context=s.context,
                    parent=s.parent,
                    resource=s.resource,
                    attributes=_clean_attrs(s.attributes, layer),
                    events=events,
                    links=s.links,
                    kind=s.kind,
                    status=status,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    instrumentation_scope=s.instrumentation_scope,
                )
            )
        return self._inner.export(cleaned)

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


class RedactingLogFilter(logging.Filter):
    """Scrubs PII from every log record before the OTLP handler sees it."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        clean, counts = redact(message)
        if counts:
            for entity, n in counts.items():
                PII_REDACTIONS.add(n, {"entity": entity, "layer": "log_safety_net"})
        record.msg, record.args = clean, None
        for key, value in list(record.__dict__.items()):
            if key.startswith("app_") and isinstance(value, str):
                setattr(record, key, redact(value)[0])
        return True


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


def setup_telemetry(default_service_name: str = "customer-support-demo") -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    resource = Resource.create(
        {SERVICE_NAME: os.getenv("OTEL_SERVICE_NAME", default_service_name)}
    )
    disabled = os.getenv("TELEMETRY_EXPORT_DISABLED", "false").lower() == "true"

    # ---- traces
    tracer_provider = TracerProvider(resource=resource)
    if not disabled:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tracer_provider.add_span_processor(
            BatchSpanProcessor(RedactingSpanExporter(OTLPSpanExporter()))
        )
    trace.set_tracer_provider(tracer_provider)

    # ---- metrics (exemplars: SDK default filter is trace_based)
    readers = []
    if not disabled:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        readers.append(
            PeriodicExportingMetricReader(
                OTLPMetricExporter(),
                export_interval_millis=int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL", "10000")),
            )
        )
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=readers, views=_views())
    )

    # ---- logs
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.addFilter(RedactingLogFilter())
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(console)
    log.propagate = True

    if not disabled:
        from opentelemetry._logs import set_logger_provider
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
        from opentelemetry.instrumentation.logging.handler import LoggingHandler
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        set_logger_provider(logger_provider)
        otel_handler = LoggingHandler(level=logging.INFO, logger_provider=logger_provider)
        otel_handler.addFilter(RedactingLogFilter())
        log.addHandler(otel_handler)
        log.propagate = False
        # uvicorn access logs carry only method + path, safe to ship
        logging.getLogger("uvicorn.access").addHandler(otel_handler)


def instrument_app(app) -> None:  # type: ignore[no-untyped-def]
    """Auto-instrument FastAPI (server spans, traceparent extraction) and
    httpx (client spans, traceparent injection on outbound MCP calls)."""
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    FastAPIInstrumentor.instrument_app(
        app, excluded_urls="health,docs,openapi.json", exclude_spans=["receive", "send"]
    )
    HTTPXClientInstrumentor().instrument()
