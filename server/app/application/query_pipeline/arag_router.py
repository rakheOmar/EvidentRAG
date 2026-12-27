from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from app.core.logging import enrich_wide_event


def _extract_routing_json(raw: str) -> dict[str, Any]:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", raw, re.DOTALL)
    if fenced is not None:
        try:
            return json.loads(fenced.group(1).strip())
        except json.JSONDecodeError:
            pass

    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(raw[start : end + 1])
        except json.JSONDecodeError:
            pass

    raise ValueError(f"Router returned no parseable JSON: {raw!r}")


ROUTER_SYSTEM_PROMPT = """\
You are an adaptive query router for a RAG system. Classify the user's query into one of these routes:

- "simple": Factual, single-step questions. "What is X?" or "How does X work?"
- "multi_hop": Multi-step reasoning requiring iterative retrieval. "What causes X, and how does that lead to Y?"
- "comparison": Questions comparing two or more entities. "Compare X and Y" or "What are the differences between X and Y?"
- "aggregation": Broad overview or summary questions. "Tell me about the main themes" or "Summarize the document"
- "conversation": Questions about the conversation itself, prior turns, what the user or assistant previously said, or requests to restate thread history.

For "multi_hop" and "comparison" routes, also decompose the query into sub-queries that retrieve for individual steps or entities.
For "aggregation", generate diverse reformulations that help retrieve broad coverage of the topic.
For "conversation", use [] for sub_queries because the answer should come from thread memory rather than retrieval.

Return a JSON object with:
- "route": one of "simple", "multi_hop", "comparison", "aggregation", "conversation"
- "sub_queries": an array of strings. Use [] for "simple". Use decomposed or reformulated sub-queries for the other routes when they help retrieval.
"""


MAX_SUB_QUERIES = 4


@dataclass
class RoutingResult:
    route: str = "simple"
    sub_queries: list[str] = field(default_factory=list)


class AragRouter:
    def __init__(self, llm_client) -> None:
        self._llm_client = llm_client

    async def classify(
        self, query_text: str, model: str | None = None
    ) -> RoutingResult:
        started_at = perf_counter()
        routing_context: dict[str, object] = {
            "query_length": len(query_text),
        }

        messages = [
            {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
            {"role": "user", "content": query_text},
        ]

        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span("arag_router.classify") as span:
            span.set_attribute("gen_ai.request.model", model or "default")
            span.set_attribute("evidentrag.query.length", len(query_text))
            try:
                raw = await self._llm_client.generate(messages, model=model)
                parsed = _extract_routing_json(raw)
                route = str(parsed.get("route", "simple")).lower()
                if route not in (
                    "simple",
                    "multi_hop",
                    "comparison",
                    "aggregation",
                    "conversation",
                ):
                    routing_context["invalid_route"] = route
                    route = "simple"
                raw_sub_queries = parsed.get("sub_queries", [])
                if isinstance(raw_sub_queries, list):
                    sub_queries = []
                    for sq in raw_sub_queries:
                        if not isinstance(sq, str):
                            continue
                        stripped = sq.strip()
                        if not stripped:
                            continue
                        sub_queries.append(stripped)
                        if len(sub_queries) >= MAX_SUB_QUERIES:
                            break
                else:
                    sub_queries = []
                routing_context["route"] = route
                routing_context["sub_query_count"] = len(sub_queries)
                routing_context["outcome"] = "success"
                span.set_attribute("evidentrag.route", route)
                span.set_attribute("evidentrag.sub_query.count", len(sub_queries))
                return RoutingResult(route=route, sub_queries=sub_queries)
            except Exception as exc:  # noqa: BLE001 - routing falls back on provider failure
                routing_context["outcome"] = "fallback"
                routing_context["error_type"] = type(exc).__name__
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                return RoutingResult(route="simple", sub_queries=[])
            finally:
                routing_context["duration_ms"] = round(
                    (perf_counter() - started_at) * 1000, 2
                )
                enrich_wide_event(routing=routing_context)
