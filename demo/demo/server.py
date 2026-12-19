import asyncio
import hashlib
import logging
import os
import re
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Response
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel, Field

from . import telemetry as tm
from .mcp_tools import router as mcp_router
from .pii import redact

# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

LLM_MODE = os.getenv("LLM_MODE", "mock").lower()
MCP_BASE_URL = os.getenv("MCP_BASE_URL", "http://127.0.0.1:8000")

# Pricing: $ per 1M tokens (configurable) and FX rate for INR cost.
PRICE_INPUT_PER_M = float(os.getenv("LLM_PRICE_INPUT_PER_M", "0.25"))
PRICE_OUTPUT_PER_M = float(os.getenv("LLM_PRICE_OUTPUT_PER_M", "2.0"))
USD_TO_INR = float(os.getenv("USD_TO_INR", "88.0"))

# Quality thresholds
RELEVANCE_FLOOR = float(os.getenv("RELEVANCE_FLOOR", "0.2"))
RERANK_WEIGHT = float(os.getenv("RERANK_WEIGHT", "0.5"))
GROUNDEDNESS_FLOOR = float(os.getenv("GROUNDEDNESS_FLOOR", "0.3"))

ACTIVE_CHAOS_PROFILE: str | None = None

# Operator-controlled, reversible remediation levers ("safe one-click fix").
DEFAULT_REMEDIATION: dict[str, Any] = {
    "force_prompt_version": None,  # e.g. "v1" to roll back a bad v2 rollout
    "max_mcp_attempts": None,  # clamp runaway MCP retry loops
    "retrieval_gate": False,  # skip the LLM when retrieval is empty / off-topic
    # Hybrid lexical rerank fixes off-topic retrieval from the hash embedding.
    "hybrid_rerank": os.getenv("RAG_HYBRID_RERANK", "false").lower() == "true",
}
REMEDIATION: dict[str, Any] = dict(DEFAULT_REMEDIATION)

tracer = trace.get_tracer("customer-support-demo", "1.0.0")
log = logging.getLogger("customer_support")


# ---------------------------------------------------------
# Customer Support Knowledge Base
# ---------------------------------------------------------

KNOWLEDGE_BASE = [
    {
        "id": "refund-policy",
        "title": "Refund Policy",
        "content": (
            "Customers can request a refund within 30 days of purchase. "
            "Refund requests must include the order ID. Approved refunds "
            "are returned to the original payment method within 5-7 business days."
        ),
    },
    {
        "id": "billing-sla",
        "title": "Billing Support SLA",
        "content": (
            "Billing queries receive an initial response within 24 business "
            "hours. Duplicate charges and failed payments are treated as "
            "high-priority billing incidents."
        ),
    },
    {
        "id": "pricing-tiers",
        "title": "Pricing Tiers",
        "content": (
            "Basic costs $19 per month and includes 1 user. Pro costs "
            "$49 per month and includes 5 users. Enterprise pricing is "
            "custom and includes dedicated support."
        ),
    },
    {
        "id": "ticket-escalation",
        "title": "Ticket Escalation",
        "content": (
            "Customers can request escalation when an issue remains "
            "unresolved after the initial support response. Critical "
            "account access and payment issues should be marked urgent."
        ),
    },
]


# ---------------------------------------------------------
# Request and response models
# ---------------------------------------------------------


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    prompt_version: str = "v1"
    user_id: str = "demo-user"
    session_id: str = "demo-session"
    email: str = "alex@example.com"
    phone: str = "+91-9876543210"
    pan: str = "ABCDE1234F"


class AgentRequest(AskRequest):
    customer_email: str | None = None
    issue: str = "Customer needs help with a billing question"


class ChaosRequest(BaseModel):
    profile: str | None = None


class RemediationRequest(BaseModel):
    action: str = Field(
        description=(
            "rollback_prompt | clamp_mcp_retries | enable_retrieval_gate | "
            "enable_hybrid_rerank | reset"
        )
    )
    dry_run: bool = False


VALID_CHAOS_PROFILES = {
    None,
    "slow_rag",
    "poor_retrieval",
    "rate_limit",
    "mcp_retry_loop",
    "silent_bad",
    "v2_regression",
}

VALID_PROMPT_VERSIONS = {"v1", "v2"}


def fake_embedding(text: str, dimensions: int = 128) -> list[float]:
    """Generate a deterministic local embedding for offline retrieval."""

    vector = [0.0] * dimensions

    for word in re.findall(r"\w+", text.lower()):
        digest = hashlib.sha256(word.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % dimensions

        # Use the final digest bit to determine the direction.
        value = 1.0 if digest[4] % 2 == 0 else -1.0
        vector[index] += value

    # Normalize the vector.
    magnitude = sum(value * value for value in vector) ** 0.5

    if magnitude:
        vector = [value / magnitude for value in vector]

    return vector


def cosine_similarity(
    vector_a: list[float],
    vector_b: list[float],
) -> float:
    """Calculate cosine similarity between two vectors."""

    return sum(a * b for a, b in zip(vector_a, vector_b, strict=False))


def _bounded_prompt_version(value: str) -> str:
    # Never let free-form client input become a metric label value.
    return value if value in VALID_PROMPT_VERSIONS else "other"


# ---------------------------------------------------------
# Pipeline stage 1: Retrieve
# ---------------------------------------------------------


async def retrieve(question: str, route: str = "/rag") -> list[dict[str, str]]:
    """Retrieve relevant customer-support documents."""

    start = time.perf_counter()
    with tracer.start_as_current_span("retrieve knowledge_base") as span:
        span.set_attribute("gen_ai.operation.name", "retrieval")
        span.set_attribute("db.system.name", "in_memory_vector_index")
        span.set_attribute("rag.top_k", 2)
        span.set_attribute("rag.index_size", len(KNOWLEDGE_BASE))

        if ACTIVE_CHAOS_PROFILE == "slow_rag":
            await asyncio.sleep(2.1)

        with tracer.start_as_current_span("embeddings fake-embedding-128") as emb:
            emb.set_attribute("gen_ai.operation.name", "embeddings")
            emb.set_attribute("gen_ai.request.model", "fake-embedding-128")
            question_vector = fake_embedding(question)

        if ACTIVE_CHAOS_PROFILE == "poor_retrieval":
            irrelevant = {
                "id": "irrelevant-document",
                "title": "Unrelated Information",
                "content": "The weather forecast is sunny today.",
            }
            scored = [
                (
                    cosine_similarity(
                        question_vector,
                        fake_embedding(f"{irrelevant['title']} {irrelevant['content']}"),
                    ),
                    irrelevant,
                )
            ]
            documents = [irrelevant]
        else:
            scored = []
            for document in KNOWLEDGE_BASE:
                document_text = f"{document['title']} {document['content']}"
                score = cosine_similarity(question_vector, fake_embedding(document_text))
                scored.append((score, document))
            scored.sort(key=lambda item: item[0], reverse=True)
            documents = [document for score, document in scored[:2] if score > 0]

            if REMEDIATION["hybrid_rerank"]:
                # Hybrid retrieval: rerank by cosine + lexical relevance and drop
                # docs that share no key terms with the question.
                span.set_attribute("rag.rerank", "hybrid_lexical")
                reranked = sorted(
                    scored,
                    key=lambda item: item[0] + RERANK_WEIGHT * lexical_relevance(question, item[1]),
                    reverse=True,
                )
                relevant = [
                    d for _, d in reranked if lexical_relevance(question, d) >= RELEVANCE_FLOOR
                ][:2]
                documents = relevant or [d for s, d in reranked[:1] if s > 0]
                scored = [(s, d) for s, d in reranked if d in documents] or scored

        top_score = max(0.0, round(scored[0][0], 4)) if (scored and documents) else 0.0
        relevance = round(max((lexical_relevance(question, d) for d in documents), default=0.0), 3)
        outcome = (
            "empty"
            if not documents
            else ("low_relevance" if relevance < RELEVANCE_FLOOR else "ok")
        )

        span.set_attribute("rag.docs_returned", len(documents))
        span.set_attribute("rag.top_score", top_score)
        span.set_attribute("rag.relevance", relevance)
        span.set_attribute("rag.outcome", outcome)
        span.set_attribute("rag.doc_ids", [d["id"] for d in documents])
        if outcome != "ok":
            span.add_event("rag.poor_retrieval", {"rag.outcome": outcome})

        elapsed = time.perf_counter() - start
        tm.RETRIEVAL_DURATION.record(elapsed, {"route": route})
        tm.RETRIEVALS.add(1, {"route": route, "outcome": outcome})
        tm.RETRIEVAL_TOP_SCORE.record(top_score, {"route": route})
        tm.RETRIEVAL_RELEVANCE.record(relevance, {"route": route})

        # Expose for the caller's root span / quality evaluation.
        _cur()["top_score"] = top_score
        _cur()["relevance"] = relevance
        _cur()["retrieval_outcome"] = outcome
        return documents


_Q_STOPWORDS = set(
    "the a an and or of to in on for is are be can your you our we with within this "
    "that it if as at by from after when should will not i my me what how why does do "
    "get need help long take there any explain included was".split()
)


def _stems(text: str) -> set[str]:
    # Crude 5-char prefix stemming: escalating~escalation, charged~charges.
    return {
        w[:5] for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _Q_STOPWORDS and len(w) > 2
    }


def lexical_relevance(question: str, document: dict[str, str]) -> float:
    """Share of the question's key terms that the document covers (0..1)."""
    q = _stems(question)
    if not q:
        return 0.0
    return len(q & _stems(f"{document['title']} {document['content']}")) / len(q)


# Per-request scratchpad (task-local via ContextVar so concurrent requests
# never mix). Only bounded, non-PII values live here.
_REQ_STATE: ContextVar[dict[str, Any]] = ContextVar("_REQ_STATE")


def _cur() -> dict[str, Any]:
    try:
        return _REQ_STATE.get()
    except LookupError:
        state: dict[str, Any] = {}
        _REQ_STATE.set(state)
        return state


# ---------------------------------------------------------
# Pipeline stage 2: Construct prompt
# ---------------------------------------------------------


def construct_prompt(
    question: str,
    documents: list[dict[str, str]],
    prompt_version: str = "v1",
) -> str:
    """Build the prompt using retrieved knowledge-base content."""

    with tracer.start_as_current_span("prompt.build") as span:
        context = "\n".join(
            f"{document['title']}: {document['content']}" for document in documents
        )

        if prompt_version == "v2":
            prompt = (
                "You are a customer support assistant. "
                "Answer the customer using the context below. "
                "Be detailed and repeat relevant information where possible. "
                "Provide a lengthy explanation.\n\n"
                f"Context:\n{context}\n\n"
                f"Customer question: {question}"
            )
        else:
            prompt = (
                "You are a helpful customer support assistant. "
                "Answer briefly using only the supplied context. "
                "If the context does not contain the answer, say so.\n\n"
                f"Context:\n{context}\n\n"
                f"Customer question: {question}"
            )

        # Prompt text is never exported (PII + cardinality); only its shape.
        span.set_attribute("prompt.version", prompt_version)
        span.set_attribute("prompt.template_id", f"support_answer_{prompt_version}")
        span.set_attribute("prompt.length_chars", len(prompt))
        span.set_attribute("prompt.context_docs", len(documents))
        return prompt


# ---------------------------------------------------------
# Pipeline stage 3: Infer
# ---------------------------------------------------------


async def infer(
    prompt: str,
    prompt_version: str = "v1",
) -> dict[str, Any]:
    """Generate an answer using mock, Ollama, or OpenAI mode."""

    start_time = time.perf_counter()
    input_tokens = output_tokens = 0

    if LLM_MODE == "mock":
        prompt_lower = prompt.lower()

        # Simulate poor retrieval: irrelevant context must not produce
        # a confident customer-support answer.
        if "weather forecast" in prompt_lower:
            answer = (
                "I could not find relevant information in the customer "
                "support knowledge base to answer that question."
            )
        elif "refund" in prompt_lower and "refund policy" in prompt_lower:
            answer = (
                "Refund requests can be submitted within 30 days of "
                "purchase. Approved refunds are returned within "
                "5-7 business days."
            )
        elif "billing" in prompt_lower or "payment" in prompt_lower:
            answer = (
                "Billing queries receive an initial response within "
                "24 business hours. Duplicate charges are high priority."
            )
        elif "pricing" in prompt_lower or "price" in prompt_lower:
            answer = (
                "Our Basic plan costs $19/month, Pro costs $49/month, "
                "and Enterprise pricing is custom."
            )
        elif "escalat" in prompt_lower:
            answer = (
                "You can request ticket escalation if your issue "
                "remains unresolved. Critical payment and account "
                "access issues should be marked urgent."
            )
        else:
            answer = (
                "I could not find enough information in the customer "
                "support knowledge base to answer that question."
            )

        # Simulated time-to-first-token for offline observability exercises.
        simulated_ttft_ms = 120.0 if prompt_version == "v1" else 360.0

        await asyncio.sleep(simulated_ttft_ms / 1000)

        multiplier = 3 if prompt_version == "v2" else 1
        input_tokens = (len(prompt.split()) // 2) * multiplier
        output_tokens = len(answer.split()) * multiplier
        token_count = max(1, len(prompt.split()) // 2 + len(answer.split())) * multiplier

    elif LLM_MODE == "ollama":
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                os.getenv("OLLAMA_URL", "http://localhost:11434/api/generate"),
                json={
                    "model": os.getenv("OLLAMA_MODEL", "llama3.2"),
                    "prompt": prompt,
                    "stream": False,
                },
            )
            response.raise_for_status()
            result = response.json()

        answer = result.get("response", "")
        input_tokens = result.get("prompt_eval_count", 0)
        output_tokens = result.get("eval_count", 0)
        token_count = input_tokens + output_tokens

    elif LLM_MODE == "openai":
        api_key = os.getenv("OPENAI_API_KEY")

        if not api_key:
            raise HTTPException(
                status_code=503,
                detail="OPENAI_API_KEY is required when LLM_MODE=openai",
            )

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            response.raise_for_status()
            result = response.json()

        answer = result["choices"][0]["message"]["content"]
        usage = result.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
        token_count = usage.get("total_tokens", input_tokens + output_tokens)

    else:
        raise HTTPException(
            status_code=500,
            detail=f"Unsupported LLM_MODE: {LLM_MODE}",
        )

    elapsed_ms = (time.perf_counter() - start_time) * 1000

    return {
        "answer": answer,
        "tokens": token_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "ttft_ms": (simulated_ttft_ms if LLM_MODE == "mock" else round(elapsed_ms, 2)),
        "model": LLM_MODE,
    }


def _model_name() -> str:
    if LLM_MODE == "openai":
        return os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    if LLM_MODE == "ollama":
        return os.getenv("OLLAMA_MODEL", "llama3.2")
    return "mock-llm"


def _system_name() -> str:
    return {"openai": "openai", "ollama": "ollama"}.get(LLM_MODE, "mock")


async def traced_infer(prompt: str, prompt_version: str, route: str) -> dict[str, Any]:
    """Wrap inference in a gen_ai `chat` span and record token/cost/TTFT metrics."""

    model = _model_name()
    with tracer.start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.system", _system_name())
        span.set_attribute("gen_ai.provider.name", _system_name())
        span.set_attribute("gen_ai.request.model", model)
        span.set_attribute("prompt.version", prompt_version)

        result = await infer(prompt, prompt_version)

        total = int(result.get("tokens", 0) or 0)
        input_tokens = int(result.get("input_tokens") or 0)
        output_tokens = int(result.get("output_tokens") or 0)
        if not input_tokens and not output_tokens and total:
            input_tokens = total // 2
            output_tokens = total - input_tokens

        cost_usd = (
            input_tokens * PRICE_INPUT_PER_M + output_tokens * PRICE_OUTPUT_PER_M
        ) / 1_000_000
        cost_inr = cost_usd * USD_TO_INR
        ttft_s = float(result.get("ttft_ms", 0) or 0) / 1000

        span.set_attribute("gen_ai.response.model", model)
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        span.set_attribute("gen_ai.response.finish_reasons", ["stop"])
        span.set_attribute("llm.ttft_ms", ttft_s * 1000)
        span.set_attribute("llm.cost_usd", round(cost_usd, 8))
        span.set_attribute("llm.cost_inr", round(cost_inr, 6))
        span.add_event("gen_ai.first_token", {"llm.ttft_ms": ttft_s * 1000})

        labels = {"route": route, "prompt_version": prompt_version}
        cost_labels = {"model": model, "prompt_version": prompt_version}
        tm.TTFT.record(ttft_s, labels)
        tm.TOKENS.add(input_tokens, {**cost_labels, "type": "input"})
        tm.TOKENS.add(output_tokens, {**cost_labels, "type": "output"})
        tm.COST_USD.add(cost_usd, cost_labels)
        tm.COST_INR.add(cost_inr, cost_labels)

        _cur()["cost_inr"] = cost_inr
        _cur()["tokens"] = input_tokens + output_tokens
        return result


# ---------------------------------------------------------
# Quality evaluation: catch HTTP 200 "silent" failures
# ---------------------------------------------------------

_STOPWORDS = set(
    "the a an and or of to in on for is are be can your you our we with within "
    "this that it if as at by from after when should will not".split()
)
_FALLBACK_PHRASES = ("could not find", "i don't know", "i do not know", "unable to answer")


def _content_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$]+", text.lower()) if w not in _STOPWORDS}


def evaluate_answer(
    answer: str, documents: list[dict[str, str]], relevance: float | None = None
) -> tuple[str | None, float]:
    """Return (soft_failure_reason | None, groundedness 0..1)."""
    if not answer or not answer.strip():
        return "empty", 0.0
    if not documents:
        return "no_context", 0.0
    if any(p in answer.lower() for p in _FALLBACK_PHRASES):
        return "fallback", 0.0
    if relevance is not None and relevance < RELEVANCE_FLOOR:
        # Confident answer built on context that doesn't match the question:
        # the classic silent RAG hallucination.
        return "off_topic", 0.0

    context_words = _content_words(" ".join(f"{d['title']} {d['content']}" for d in documents))
    answer_words = _content_words(answer)
    groundedness = len(answer_words & context_words) / max(1, len(answer_words))
    if groundedness < GROUNDEDNESS_FLOOR:
        return "ungrounded", round(groundedness, 3)
    return None, round(groundedness, 3)


def record_quality(
    route: str, prompt_version: str, answer: str, documents: list[dict[str, str]]
) -> str | None:
    with tracer.start_as_current_span("quality.evaluate") as span:
        reason, groundedness = evaluate_answer(answer, documents, _cur().get("relevance"))
        span.set_attribute("llm.quality.groundedness", groundedness)
        span.set_attribute("llm.soft_failure", reason is not None)
        span.set_attribute("llm.quality.answer_chars", len(answer or ""))
        tm.GROUNDEDNESS.record(groundedness, {"route": route, "prompt_version": prompt_version})
        if reason:
            span.set_attribute("llm.soft_failure.reason", reason)
            span.add_event("llm.soft_failure", {"reason": reason})
            tm.SOFT_FAILURES.add(
                1, {"route": route, "prompt_version": prompt_version, "reason": reason}
            )
        _cur()["groundedness"] = groundedness
        return reason


# ---------------------------------------------------------
# Pipeline stage 4: Execute MCP tool
# ---------------------------------------------------------


async def execute_mcp_tool(
    tool_name: str,
    payload: dict[str, Any],
    incoming_traceparent: str | None = None,
) -> dict[str, Any]:
    """Call the local MCP-style HTTP tool router.

    W3C traceparent is injected from the *current* span context (the
    `execute_tool` span), so the MCP server span becomes its child and the
    whole /agent request is one connected trace.
    """

    allowed_tools = {
        "lookup_policy",
        "lookup_pricing",
        "create_ticket",
    }

    if tool_name not in allowed_tools:
        raise HTTPException(status_code=400, detail="Unknown MCP tool")

    url = f"{MCP_BASE_URL}/mcp/tools/{tool_name}"
    headers: dict[str, str] = {}
    propagate.inject(headers)  # traceparent + tracestate

    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(url, json=payload, headers=headers)

    if response.is_error:
        raise HTTPException(
            status_code=response.status_code,
            detail="MCP tool request failed",
        )

    return response.json()


# ---------------------------------------------------------
# Request-level instrumentation (root span + RED metrics)
# ---------------------------------------------------------


@contextmanager
def observe_request(route: str, operation: str, request: AskRequest):
    """Root application span for an AI request + RED metrics with exemplars."""
    _REQ_STATE.set({})
    start = time.perf_counter()
    state: dict[str, Any] = {"status": 200, "prompt_version": "v1"}
    kind_name = "invoke_agent customer_support" if operation == "agent" else f"{operation} customer_support"

    with tracer.start_as_current_span(kind_name) as span:
        span.set_attribute("http.route", route)
        span.set_attribute("gen_ai.operation.name", "invoke_agent" if operation == "agent" else "chat")
        span.set_attribute("gen_ai.agent.name", "customer_support")
        # Identifiers live on traces only (hashed), never on metric labels.
        span.set_attribute(
            "enduser.pseudo_id", hashlib.sha256(request.user_id.encode()).hexdigest()[:16]
        )
        span.set_attribute(
            "session.pseudo_id", hashlib.sha256(request.session_id.encode()).hexdigest()[:16]
        )

        # Layer-1 PII handling: redact the question before it touches telemetry.
        safe_question, counts = redact(request.question)
        for field in (request.email, request.phone, request.pan):
            _, c = redact(field)
            counts.update(c)
        for entity, n in counts.items():
            tm.PII_REDACTIONS.add(n, {"entity": entity, "layer": "app"})
        span.set_attribute("pii.redacted_count", sum(counts.values()))
        span.set_attribute("app.question_redacted", safe_question[:300])

        try:
            yield span, state
        except HTTPException as exc:
            state["status"] = exc.status_code
            span.set_attribute("http.response.status_code", exc.status_code)
            span.set_attribute("error.type", str(exc.status_code))
            span.set_status(Status(StatusCode.ERROR, f"HTTP {exc.status_code}"))
            log.warning(
                "request failed route=%s status=%s",
                route,
                exc.status_code,
                extra={"app_route": route, "app_status": exc.status_code},
            )
            raise
        except Exception as exc:  # pragma: no cover - defensive
            state["status"] = 500
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise
        finally:
            pv = _bounded_prompt_version(state["prompt_version"])
            status = str(state["status"])
            elapsed = time.perf_counter() - start
            span.set_attribute("prompt.version", pv)
            span.set_attribute("http.response.status_code", int(status))
            for key, attr in (
                ("top_score", "rag.top_score"),
                ("relevance", "rag.relevance"),
                ("retrieval_outcome", "rag.outcome"),
                ("groundedness", "llm.quality.groundedness"),
                ("cost_inr", "llm.cost_inr"),
                ("tokens", "llm.total_tokens"),
                ("mcp_retry_count", "mcp.retry_count"),
            ):
                if key in _cur():
                    span.set_attribute(attr, _cur()[key])
            # Recorded while the span is current -> exemplar carries trace_id.
            tm.REQUESTS.add(1, {"route": route, "prompt_version": pv, "status": status})
            tm.REQUEST_DURATION.record(elapsed, {"route": route, "prompt_version": pv})


def _effective_prompt_version(requested: str) -> str:
    if REMEDIATION["force_prompt_version"]:
        return REMEDIATION["force_prompt_version"]
    return "v2" if ACTIVE_CHAOS_PROFILE == "v2_regression" else requested


def _apply_answer_faults(result: dict[str, Any], prompt_version: str) -> None:
    # The planted v2 regression only manifests when v2 is actually served.
    if ACTIVE_CHAOS_PROFILE == "v2_regression" and prompt_version == "v2":
        result["answer"] = "Your request has been processed. Please contact support."
    if ACTIVE_CHAOS_PROFILE == "silent_bad":
        result["answer"] = ""


async def answer_pipeline(
    route: str, request: AskRequest, span, state
) -> tuple[dict[str, Any], list[dict[str, str]], str]:
    if ACTIVE_CHAOS_PROFILE == "rate_limit":
        raise HTTPException(status_code=429, detail="Simulated rate limit")

    prompt_version = _effective_prompt_version(request.prompt_version)
    state["prompt_version"] = prompt_version

    documents = await retrieve(request.question, route)

    gate_reason = None
    if REMEDIATION["retrieval_gate"] and _cur().get("retrieval_outcome") in (
        "empty",
        "low_relevance",
    ):
        gate_reason = _cur()["retrieval_outcome"]

    if gate_reason:
        # LLM-only-when-needed: don't pay for inference on unusable context.
        tm.INFERENCE_SKIPPED.add(1, {"route": route, "reason": gate_reason})
        span.add_event("llm.inference_skipped", {"reason": gate_reason})
        span.set_attribute("llm.inference_skipped", True)
        result = {
            "answer": (
                "I could not find relevant information in the customer support "
                "knowledge base to answer that question. A human agent will follow up."
            ),
            "tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "ttft_ms": 0.0,
            "model": LLM_MODE,
        }
    else:
        prompt = construct_prompt(request.question, documents, prompt_version)
        result = await traced_infer(prompt, prompt_version, route)

    return result, documents, prompt_version


def _finish(route: str, prompt_version: str, result: dict[str, Any], documents) -> str | None:
    reason = record_quality(route, prompt_version, result.get("answer", ""), documents)
    log_fn = log.warning if reason else log.info
    log_fn(
        "request completed route=%s prompt_version=%s quality=%s relevance=%s",
        route,
        prompt_version,
        reason or "good",
        _cur().get("relevance"),
        extra={
            "app_route": route,
            "app_prompt_version": prompt_version,
            "app_quality": reason or "good",
            "app_top_score": _cur().get("top_score"),
            "app_relevance": _cur().get("relevance"),
            "app_groundedness": _cur().get("groundedness"),
        },
    )
    return reason


# ---------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    tm.setup_telemetry("customer-support-demo")
    yield


app = FastAPI(
    title="Customer Support AI Demo",
    description="Offline-first LLM observability workshop application",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(mcp_router)
tm.instrument_app(app)


@app.middleware("http")
async def trace_id_header(request, call_next):
    response = await call_next(request)
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        response.headers["x-trace-id"] = format(ctx.trace_id, "032x")
    return response


# ---------------------------------------------------------
# Health endpoint
# ---------------------------------------------------------


@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "llm_mode": LLM_MODE,
        "chaos_profile": ACTIVE_CHAOS_PROFILE,
        "remediation": REMEDIATION,
    }


# ---------------------------------------------------------
# Ask endpoint
# ---------------------------------------------------------


@app.post("/ask")
async def ask(request: AskRequest):
    """Basic customer-support question endpoint."""
    route = "/ask"
    with observe_request(route, "ask", request) as (span, state):
        result, documents, prompt_version = await answer_pipeline(route, request, span, state)
        _apply_answer_faults(result, prompt_version)
        _finish(route, prompt_version, result, documents)
        return {
            **result,
            "retrieved_documents": len(documents),
            "prompt_version": prompt_version,
        }


# ---------------------------------------------------------
# RAG endpoint
# ---------------------------------------------------------


@app.post("/rag")
async def rag(request: AskRequest):
    route = "/rag"
    with observe_request(route, "rag", request) as (span, state):
        result, documents, prompt_version = await answer_pipeline(route, request, span, state)
        _apply_answer_faults(result, prompt_version)
        _finish(route, prompt_version, result, documents)
        return {
            **result,
            "sources": [document["id"] for document in documents],
            "prompt_version": prompt_version,
        }


# ---------------------------------------------------------
# Agent endpoint
# ---------------------------------------------------------


@app.post("/agent")
async def agent(
    request: AgentRequest,
    traceparent: str | None = Header(default=None),
):
    route = "/agent"
    with observe_request(route, "agent", request) as (span, state):
        result, documents, prompt_version = await answer_pipeline(route, request, span, state)

        question_lower = request.question.lower()

        if "price" in question_lower or "pricing" in question_lower:
            tool_name = "lookup_pricing"
            tool_payload: dict[str, Any] = {"tier": "pro"}
        elif "ticket" in question_lower or "escalat" in question_lower:
            tool_name = "create_ticket"
            tool_payload = {
                "customer_email": request.customer_email or request.email,
                "issue": request.issue,
                "priority": "normal",
            }
        else:
            tool_name = "lookup_policy"
            tool_payload = {"topic": request.question}

        tool_result = None

        retry_count = 3 if ACTIVE_CHAOS_PROFILE == "mcp_retry_loop" else 1
        if REMEDIATION["max_mcp_attempts"]:
            retry_count = min(retry_count, int(REMEDIATION["max_mcp_attempts"]))

        previous_outcome = None
        for attempt in range(1, retry_count + 1):
            with tracer.start_as_current_span(
                f"execute_tool {tool_name}", kind=SpanKind.INTERNAL
            ) as tool_span:
                tool_span.set_attribute("gen_ai.operation.name", "execute_tool")
                tool_span.set_attribute("gen_ai.tool.name", tool_name)
                tool_span.set_attribute("gen_ai.tool.type", "mcp_http")
                tool_span.set_attribute("mcp.attempt", attempt)
                if attempt > 1:
                    tm.MCP_RETRIES.add(1, {"tool": tool_name})
                    event = {"mcp.attempt": attempt, "previous_outcome": previous_outcome or ""}
                    tool_span.add_event("mcp.retry", event)
                    span.add_event("mcp.retry", {**event, "gen_ai.tool.name": tool_name})
                t0 = time.perf_counter()
                outcome = "success"
                try:
                    tool_result = await execute_mcp_tool(
                        tool_name,
                        tool_payload,
                        incoming_traceparent=traceparent,
                    )
                except HTTPException:
                    outcome = "error"
                    tool_span.set_status(Status(StatusCode.ERROR, "MCP tool request failed"))
                    raise
                finally:
                    tool_span.set_attribute("mcp.outcome", outcome)
                    tm.MCP_CALLS.add(1, {"tool": tool_name, "outcome": outcome})
                    tm.MCP_DURATION.record(time.perf_counter() - t0, {"tool": tool_name})
                previous_outcome = outcome

        _cur()["mcp_retry_count"] = retry_count - 1
        span.set_attribute("gen_ai.tool.name", tool_name)
        if retry_count > 1:
            log.warning(
                "mcp retry loop tool=%s attempts=%s",
                tool_name,
                retry_count,
                extra={"app_tool": tool_name, "app_attempts": retry_count},
            )

        _apply_answer_faults(result, prompt_version)
        _finish(route, prompt_version, result, documents)

        return {
            **result,
            "tool_name": tool_name,
            "tool_result": tool_result,
            "mcp_calls": retry_count,
            "prompt_version": prompt_version,
        }


# ---------------------------------------------------------
# Chaos profile administration
# ---------------------------------------------------------


@app.post("/admin/chaos")
async def set_chaos(request: ChaosRequest):
    global ACTIVE_CHAOS_PROFILE

    if request.profile not in VALID_CHAOS_PROFILES:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Unknown chaos profile",
                "available_profiles": sorted(
                    profile for profile in VALID_CHAOS_PROFILES if profile
                ),
            },
        )

    ACTIVE_CHAOS_PROFILE = request.profile

    return {
        "active_profile": ACTIVE_CHAOS_PROFILE,
        "message": (
            "Chaos profile disabled"
            if ACTIVE_CHAOS_PROFILE is None
            else f"Chaos profile '{ACTIVE_CHAOS_PROFILE}' enabled"
        ),
    }


# ---------------------------------------------------------
# Safe, auditable remediation ("one-click fix")
# ---------------------------------------------------------

_REMEDIATION_ACTIONS: dict[str, dict[str, Any]] = {
    "rollback_prompt": {"force_prompt_version": "v1"},
    "clamp_mcp_retries": {"max_mcp_attempts": 1},
    "enable_retrieval_gate": {"retrieval_gate": True},
    "enable_hybrid_rerank": {"hybrid_rerank": True},
    "reset": dict(DEFAULT_REMEDIATION),
}


@app.post("/admin/remediation")
async def remediate(request: RemediationRequest, response: Response):
    change = _REMEDIATION_ACTIONS.get(request.action)
    if change is None:
        raise HTTPException(
            status_code=400,
            detail={"message": "Unknown action", "actions": sorted(_REMEDIATION_ACTIONS)},
        )
    before = dict(REMEDIATION)
    after = {**before, **change}
    diff = {k: {"before": before[k], "after": after[k]} for k in after if before[k] != after[k]}
    if not request.dry_run:
        REMEDIATION.update(change)
        tm.REMEDIATIONS.add(1, {"action": request.action})
        log.warning(
            "remediation applied action=%s diff=%s",
            request.action,
            diff,
            extra={"app_action": request.action, "app_event": "remediation"},
        )
    return {"action": request.action, "dry_run": request.dry_run, "diff": diff, "state": after}
