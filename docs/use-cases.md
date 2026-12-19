# LLM Observability Use Cases & Judging Criteria Blueprint

This document maps our repository's architecture (`demo-app`, `sdk/llm_obs`, `otel-lgtm`, and `mcp-grafana`) to **two end-to-end use cases** and **two implementation options per judging criterion** (100 marks total).

---

## 1. Where the LLM Lives in This Repository

All LLM execution is centralized in [`infer()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L224-L339) inside [`demo/demo/server.py`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py):

- **Called by 3 FastAPI routes:** `POST /ask`, `POST /rag`, and `POST /agent`
- **Pipeline stages around the LLM:**
  1. [`retrieve()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L146-L180) — embeds the question (`fake_embedding`) and scores the 4-doc `KNOWLEDGE_BASE`
  2. [`construct_prompt()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L186-L217) — formats `v1` (concise) or `v2` (verbose) prompts with retrieved context
  3. [`infer()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L224-L339) — runs inference based on `LLM_MODE` (configured in [`.env`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/.env) / [`docker-compose.yml`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/docker-compose.yml)):
     - **`mock`** *(active default)*: offline deterministic support answers, simulated TTFT (`120.0 ms` on `v1`, `360.0 ms` on `v2`), and `3x` token multiplier on `v2`
     - **`ollama`**: local Ollama HTTP API (`OLLAMA_URL`, default `llama3.2`)
     - **`openai`**: OpenAI Chat Completions (`OPENAI_API_KEY`, default `gpt-4o-mini`)
  4. [`execute_mcp_tool()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L346-L376) — (`/agent` only) calls local HTTP MCP tool endpoints in [`demo/demo/mcp_tools.py`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/mcp_tools.py) (`/mcp/tools/lookup_policy`, `/mcp/tools/lookup_pricing`, `/mcp/tools/create_ticket`)

> **Important:** [`sdk/llm_obs/handler.py`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/sdk/llm_obs/handler.py) provides `LlmObsCallbackHandler` for LangChain/LangGraph, whereas `demo-app` uses direct Python/async functions + `httpx`. Both `demo-app` functions and `sdk/llm_obs` should emit consistent `gen_ai.*` and `llm_obs.*` telemetry.

---

## 2. Two End-to-End Use Cases Fulfilling All 5 Criteria

### Use Case 1: Customer Support RAG Quality, Cost Regression & Silent-Failure Monitoring (`/ask` & `/rag`)

**Scenario:** Monitor customer-support Q&A requests (`POST /ask`, `POST /rag`) where users submit sensitive PII (`email`, `phone`, `pan` in `AskRequest`) and the system can experience hidden quality/cost failures even when returning `HTTP 200`.

- **Chaos profiles exercised:**
  - `slow_rag` (`2.1s` artificial sleep in `retrieve()`)
  - `poor_retrieval` (returns irrelevant `"The weather forecast is sunny today."` doc, triggering ungrounded fallback answer)
  - `silent_bad` (`HTTP 200` with empty `result["answer"] = ""`)
  - `v2_regression` (`prompt_version="v2"`, `360ms` TTFT vs `120ms`, `3x` token usage/cost, and generic deflection answer)
  - `rate_limit` (`HTTP 429`)
- **How it hits all 5 criteria:**
  1. **Instrumentation & PII Hygiene:** Child spans for `retrieve`, `construct_prompt`, `infer` with `gen_ai.*` / `llm_obs.*` attributes; all `email`, `phone`, and `pan` values redacted before Tempo/Loki export.
  2. **Distributed Tracing & Log Correlation:** Full waterfall `POST /rag -> retrieve -> construct_prompt -> infer`, linked to structured Loki logs containing `trace_id`, `route`, `prompt_version`, and retrieval outcome.
  3. **Metrics, Cardinality & Cost:** Bounded Prometheus metrics (`route`, `prompt_version`, `model`, `status_code`) tracking RED, TTFT, tokens, USD/INR cost, and `v1` vs `v2` cost explosion with trace exemplars + Collector `tail_sampling` dropping routine fast `v1` traces while keeping 100% of `slow_rag`, `silent_bad`, `429`, and `v2_regression` traces.
  4. **Reliability, SLOs & Alerting:** Noise-guarded Grafana alerts firing on `silent_bad` (`HTTP 200` empty/fallback answers), `v2` cost/TTFT regression, `slow_rag` latency SLO breach, and `429` bursts.
  5. **Dashboards & `mcp-grafana` Triage:** Grafana dashboard comparing `v1` vs `v2` tokens/cost/TTFT and silent-failure rates; live triage via `mcp-grafana` querying Prometheus + Tempo + Loki to pinpoint whether a regression came from retrieval (`poor_retrieval` / `slow_rag`) or prompt `v2`.

---

### Use Case 2: Autonomous Support Agent & Cross-Boundary MCP Tool Triage (`/agent` → `/mcp/tools/*`)

**Scenario:** Observe multi-step agent requests (`POST /agent`) that run RAG + LLM inference and then make outbound HTTP calls (`execute_mcp_tool()`) to the MCP tool router (`lookup_policy`, `lookup_pricing`, `create_ticket`), including PII propagation (`customer_email` sent to `/mcp/tools/create_ticket`) and tool retry loops.

- **Chaos profiles exercised:**
  - `mcp_retry_loop` (`retry_count = 3` in `/agent`, executing 3 consecutive calls to `/mcp/tools/*`)
  - `rate_limit` (`HTTP 429` upstream failure)
  - `silent_bad` & `v2_regression` on `/agent`
- **How it hits all 5 criteria:**
  1. **Instrumentation & PII Hygiene:** `gen_ai.*` + tool execution spans (`tool.name`, `mcp.retry_count`) with PII (`customer_email`, `email`, `phone`, `pan`) scrubbed from span attributes and logs on both `/agent` and `/mcp/tools/*`.
  2. **Distributed Tracing & Log Correlation:** W3C `traceparent` header injected in `execute_mcp_tool()` and extracted by `/mcp/tools/*` so the agent span and downstream MCP HTTP server spans render in a single connected Tempo waterfall, correlated with Loki logs via `trace_id`.
  3. **Metrics, Cardinality & Cost:** Bounded metrics for `mcp_calls` per request, tool call latency/errors by `tool_name` (`lookup_policy`, `lookup_pricing`, `create_ticket`), and agent end-to-end cost/latency with exemplars; `tail_sampling` retains 100% of traces where `mcp_calls > 1` or status is error.
  4. **Reliability, SLOs & Alerting:** Noise-guarded Grafana alert detecting runaway MCP retry loops (`mcp_calls > 1` rate) and tool failure spikes, linking directly to the offending Tempo trace and Loki logs.
  5. **Dashboards & `mcp-grafana` Triage:** Agent & MCP Tool Health dashboard panels (calls/request, tool latency, retry-loop spikes); during live fault injection, `mcp-grafana` correlates the Prometheus retry spike with the exact Tempo waterfall showing 3x `/mcp/tools/*` child spans and Loki logs.

---

## 3. Two Best Options for Each Judging Criterion (5 × 20 Marks)

### Criterion 1: Instrumentation & Signal Collection (20 Marks)
*Focus: Completeness, `gen_ai.*` semantic conventions, and PII/telemetry hygiene.*

| Option | Approach | Pros & Fit for Our Repo |
| :--- | :--- | :--- |
| **Option A (Recommended)** | **Direct OTel SDK Spans (`gen_ai.*` + `llm_obs.*`) + Dual-Layer PII Redaction** (Python sanitizer + OTel Collector `transform`/`redaction` processor in [`otelcol-config.yaml`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/docker/otel-lgtm/otelcol-config.yaml)) | Fits [`server.py`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py) directly without rewriting `mock`/`ollama`/`openai` into LangChain; guarantees zero raw `email`/`phone`/`pan` leaves the app *or* collector. |
| **Option B** | **LangChain Runnable Wrapper + [`LlmObsCallbackHandler`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/sdk/llm_obs/handler.py)** (with `redact_content=True` or regex filter) + OpenLLMetry | Reuses the repo's existing callback handler and auto-captures LangChain chains, though custom spans are still needed around `retrieve()` and `execute_mcp_tool()` in `mock` mode. |

### Criterion 2: Distributed Tracing / Correlation (20 Marks)
*Focus: End-to-end trace waterfalls across service/tool boundaries + Loki log linking.*

| Option | Approach | Pros & Fit for Our Repo |
| :--- | :--- | :--- |
| **Option A (Recommended)** | **Explicit W3C `traceparent` Injection/Extraction + OTel Structured Logging to Loki** | Directly completes the `# TODO(attendee): Propagate traceparent` in [`execute_mcp_tool()`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/demo/demo/server.py#L346-L376) and wires `trace_id` into Loki logs matching [`otel-lgtm.yaml`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/dashboards/provisioning/datasources/otel-lgtm.yaml) `tracesToLogsV2` & `derivedFields`. |
| **Option B** | **`httpx` Auto-Instrumentation (`HTTPXClientInstrumentor`) + `LoggingInstrumentor` + OTLP Log Exporter** | Automatically propagates `traceparent` across every `httpx` call and injects `otelTraceID` into Python `logging` records with minimal boilerplate. |

### Criterion 3: Metrics, Cardinality & Cost / Business SLIs (20 Marks)
*Focus: Bounded labels, exemplars, USD/INR cost accuracy, and tail-sampling savings.*

| Option | Approach | Pros & Fit for Our Repo |
| :--- | :--- | :--- |
| **Option A (Recommended)** | **OTel `MeterProvider` (Histograms/Counters via OTLP + Exemplars) + Collector `tail_sampling`** | Pushes bounded metrics (`route`, `prompt_version`, `model`, `status_code` — never `user_id`/`session_id`/`trace_id`) with trace exemplars to Prometheus via OTel Collector, while `tail_sampling` in [`otelcol-config.yaml`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/docker/otel-lgtm/otelcol-config.yaml) keeps 100% of error/slow/high-cost/silent-bad traces and samples down routine `v1` traffic (measurable via `otelcol_receiver_accepted_spans_total` vs `otelcol_exporter_sent_spans_total`). |
| **Option B** | **`prometheus_client` `/metrics` Endpoint (OpenMetrics Exemplars) + Tempo `span-metrics`** | Exposes scrapeable metrics directly on `demo-app:8000/metrics` for easy debugging, though it requires adding a `demo-app` scrape job in [`otelcol-config.yaml`](file:///Users/phodeco/Tech/study/llm-observability-code_smiths/docker/otel-lgtm/otelcol-config.yaml). |

### Criterion 4: Reliability, SLOs & Alerting (20 Marks)
*Focus: Noise-free Grafana Unified Alerting catching hard failures and silent HTTP 200 bugs.*

| Option | Approach | Pros & Fit for Our Repo |
| :--- | :--- | :--- |
| **Option A (Recommended)** | **Provisioned Grafana Unified Alerting Rules with Minimum-Volume Noise Guards** | Version-controlled YAML rules catching: (1) `429`/5xx spikes, (2) HTTP 200 `silent_bad` / `poor_retrieval` ungrounded responses, (3) `v2` cost/TTFT regression, and (4) `mcp_retry_loop` (`mcp_calls > 1`), each gated by minimum request-rate conditions and carrying Tempo/Loki Explore links. |
| **Option B** | **Multi-Window SLO Burn-Rate Alerts (Fast 5m/1h + Slow 30m/6h)** | Industry-standard SRE error-budget alerting using Prometheus recording rules for availability and p95 latency SLOs, paired with a separate alert for silent quality drops. |

### Criterion 5: Grafana Dashboards & Live Demo (`mcp-grafana`) (20 Marks)
*Focus: Clear visualization and real-time root-cause diagnosis during live chaos injection.*

| Option | Approach | Pros & Fit for Our Repo |
| :--- | :--- | :--- |
| **Option A (Recommended)** | **Two Provisioned Dashboards (`LLM Executive & Cost/SLO` + `RAG, Agent & Chaos Drilldown`) + `mcp-grafana` Triage Runbook** | Separates high-level SLIs, USD/INR cost, and `v1` vs `v2` comparisons from deep trace/exemplar/tail-sampling panels; enables fast visual + `mcp-grafana` correlation during live chaos injection. |
| **Option B** | **Single Unified Golden-Signals Dashboard + Interactive `mcp-grafana` Explore Triage** | Faster to maintain as one JSON dashboard covering RED, tokens/cost, silent failures, and MCP retries, using `mcp-grafana` (`query_prometheus`, `query_loki_logs`, Tempo queries) for all drilldown during the live fault demo. |
