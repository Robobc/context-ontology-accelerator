# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A pinned Tier-2 preview returns the model-written SQL, authorized, and runs nothing."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.exceptions import AccessDeniedError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.query_preview import is_tier2_sql_preview
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.nl_to_sql.sql_generator import DECLINED, NLtoSQLResult
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.tier2.strategy import StrategyOption, StructuredQueryTier

pytestmark = pytest.mark.unit

SQL = "SELECT id FROM orders"
PREVIEW = {"execute": False, "tierOverride": 2, "includeDebugInfo": True}


def harness(*, generated: NLtoSQLResult | None = None, view_schema: bool = True):
    """An orchestrator over the real NL→SQL strategy and firewall; only the model and the engine are mocked."""
    generator = AsyncMock()
    generator.generate.return_value = generated or NLtoSQLResult(sql=SQL, confidence=0.9, data_source_id="sales")
    executor = AsyncMock()
    executor.resolve_target_dialect.return_value = "trino"
    authorizer = MagicMock(wraps=NullCedarAuthorizer())
    authorizer.can_view_source.return_value = view_schema
    firewall = SQLFirewall(cedar_authorizer=authorizer)
    nl_to_sql = NLtoSQLStrategy(generator, firewall, executor, max_shots=2)
    # A second strategy that would read data if a preview ever fell through to it.
    ontop = MagicMock()
    ontop.name = StrategyOption.ONTOP
    ontop.resolve = AsyncMock()
    knowledge, agentic = AsyncMock(), AsyncMock()
    service = Orchestrator(
        metric_resolver=AsyncMock(),
        knowledge_retriever=knowledge,
        structured_query_tier=StructuredQueryTier([nl_to_sql, ontop]),
        agentic_retriever=agentic,
        query_executor=executor,
        firewall=firewall,
    )

    def nothing_read():
        executor.execute.assert_not_awaited()
        ontop.resolve.assert_not_awaited()
        knowledge.resolve.assert_not_awaited()
        agentic.resolve.assert_not_awaited()

    return service, generator, nothing_read


def request(profile: dict | None = None, **options):
    return InvokeRequest(query="orders", namespace="orders", profile=profile or {}, options={**PREVIEW, **options})


@pytest.mark.parametrize("flag", [False, "false"])
async def test_preview_returns_the_authorized_statement_and_reads_nothing(flag):
    service, generator, nothing_read = harness()
    result = (await service.resolve(request(execute=flag))).result
    assert result.tier == 2 and result.result_rows is None
    assert result.query_used == SQL
    assert result.metadata == {
        "preview": "first-generated",
        "dialect": "trino",
        "dataSourceId": "sales",
        "tables": ["orders"],
    }
    generator.generate.assert_awaited_once()
    nothing_read()


async def test_schema_rights_still_apply_to_a_tier2_preview():
    service, _, nothing_read = harness(view_schema=False)
    result = (await service.resolve(request())).result
    assert result.query_used is None and result.result_rows is None
    assert result.metadata == {"preview": "first-generated"}
    nothing_read()


async def test_a_caller_denied_the_query_is_denied_its_preview():
    service, _, nothing_read = harness()
    with pytest.raises(AccessDeniedError):
        await service.resolve(request(profile={"tableAllowlist": ["customers"]}))
    nothing_read()


@pytest.mark.parametrize("unsafe", ["DROP TABLE orders", "DELETE FROM orders", "SELECT 1; SELECT id FROM orders"])
async def test_an_unsafe_statement_is_not_returned(unsafe):
    service, _, nothing_read = harness(generated=NLtoSQLResult(sql=unsafe, confidence=0.9))
    result = (await service.resolve(request())).result
    assert result.query_used is None
    assert result.metadata == {"preview": "first-generated", "previewReason": "Tier 2 generated no statement."}
    nothing_read()


@pytest.mark.parametrize(
    ("generated", "reason"),
    [
        (NLtoSQLResult(sql="", error=DECLINED), "The schema cannot answer the question."),
        (NLtoSQLResult(sql="", error="no_tables_retrieved"), "Tier 2 generated no statement."),
    ],
)
async def test_no_statement_says_why_and_never_falls_through(generated, reason):
    service, _, nothing_read = harness(generated=generated)
    result = (await service.resolve(request())).result
    assert result.query_used is None and result.metadata["previewReason"] == reason
    nothing_read()


@pytest.mark.parametrize("strategy", ["ontop", "ontop_first", "best", "nl_to_sparql", "deep-reasoning"])
async def test_a_strategy_that_cannot_stop_before_execution_is_not_previewed(strategy):
    service, generator, nothing_read = harness()
    result = (await service.resolve(request(strategy=strategy))).result
    assert result.query_used is None
    assert result.metadata["previewReason"] == "Only the NL-to-SQL strategy can be previewed."
    generator.generate.assert_not_awaited()
    nothing_read()


async def test_preview_skips_the_vote_and_the_correction_shot():
    service, generator, nothing_read = harness()
    result = (await service.resolve(request(voteK=3))).result
    assert result.query_used == SQL
    generator.generate.assert_awaited_once()
    generator.correct.assert_not_awaited()
    nothing_read()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"execute": False, "tierOverride": 2}, True),
        ({"execute": "false", "tierOverride": 2}, True),
        ({"execute": False}, False),
        ({"execute": False, "tierOverride": 1}, False),
        ({"execute": False, "tierOverride": 3}, False),
        ({"execute": True, "tierOverride": 2}, False),
        ({"tierOverride": 2}, False),
    ],
)
def test_only_an_explicit_preview_on_a_pinned_tier2_is_a_preview(options, expected):
    assert is_tier2_sql_preview(options) is expected
