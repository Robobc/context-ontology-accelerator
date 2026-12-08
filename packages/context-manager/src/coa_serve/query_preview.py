# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wire contract for the first generated query, before any answer execution."""

from .models import ConfidenceScore, InvokeResponse, QueryResult
from .trace import TraceCollector


def is_preview(options: dict) -> bool:
    """Honor both the JSON option and its string form from tool clients."""
    flag = options.get("execute")
    return flag is False or flag == "false"


def is_tier1_metric_preview(options: dict) -> bool:
    """Preview a natural-language metric only when the caller pins Tier 1."""
    return options.get("tierOverride") == 1 and is_preview(options)


def is_tier2_sql_preview(options: dict) -> bool:
    """Preview model-written SQL only when the caller pins Tier 2."""
    return options.get("tierOverride") == 2 and is_preview(options)


def preview_response(
    tier: int,
    trace: TraceCollector,
    *,
    sql: str | None = None,
    sparql: str | None = None,
    confidence: float = 0.0,
    reason: str | None = None,
    extra: dict[str, object] | None = None,
) -> InvokeResponse:
    """Assemble an unexecuted response from artifacts the caller may see."""
    metadata: dict[str, object] = {"preview": "first-generated"}
    if reason:
        metadata["previewReason"] = reason
    if extra:
        metadata.update(extra)
    return InvokeResponse(
        result=QueryResult(
            tier=tier,
            confidence=ConfidenceScore(score=confidence),
            query_used=sql,
            sparql_generated=sparql,
            trace=trace.steps,
            metadata=metadata,
        )
    )
