# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``to_native``: a previewed Athena statement in its single federated source's own dialect, or why not.

Ported with the transpiler from the fork's ``translate_sql`` tests.
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier2.nl_to_sql.native_transpile import to_native

pytestmark = pytest.mark.unit

_DEMO_ATHENA_SQL = (
    "SELECT COUNT(DISTINCT p.order_id) "
    'FROM "demodatasource_1a2b3c4d5e6f7a8b"."sales".orders p '
    "WHERE p.status = 'Active' AND p.region = 'NA'"
)
_DEMO_EXPECTED_NATIVE = (
    "SELECT COUNT(DISTINCT p.order_id) "
    "FROM demo_catalog.sales.orders AS p "
    "WHERE p.status = 'Active' AND p.region = 'NA'"
)
_DEMO_SOURCE = {
    "sourceId": "ds-databricks",
    "sourceSubType": "DATABRICKS_SQL_WAREHOUSE",
    "athenaDataCatalogName": "demodatasource_1a2b3c4d5e6f7a8b",
    "discoveredSchemas": ["sales"],
    "configuration": {"databricksCatalog": "demo_catalog", "databaseName": "sales"},
}


class TestToNative:
    def test_databricks_single_source_rewrites_to_native_catalog_and_dialect(self):
        result = to_native(
            _DEMO_ATHENA_SQL,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )

        assert result.applied is True
        assert result.dialect == "databricks"
        assert result.catalog == "demo_catalog"
        assert result.reason is None
        # Exact native output per the contract — asserted via AST equality, not
        # string equality (sqlglot's whitespace/AS rendering is its own).
        assert sqlglot.parse_one(result.sql, read="databricks") == sqlglot.parse_one(
            _DEMO_EXPECTED_NATIVE, read="databricks"
        )

    def test_cross_source_is_refused(self):
        result = to_native(
            "SELECT * FROM a JOIN b ON a.id = b.id",
            dialect="athena",
            routing={"a": {"datasourceId": "ds-1"}, "b": {"datasourceId": "ds-2"}},
            sources={},
        )

        assert result.applied is False
        assert result.reason == "cross_source"
        assert result.sql == "SELECT * FROM a JOIN b ON a.id = b.id"  # untouched

    def test_unrouted_join_table_is_refused(self):
        sql = "SELECT * FROM orders JOIN customers ON orders.id = customers.id"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is False
        assert result.reason == "incomplete_routing"
        assert result.sql == sql

    def test_explicit_other_athena_catalog_is_refused(self):
        sql = "SELECT * FROM other_catalog.sales.orders"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is False
        assert result.reason == "source_catalog_mismatch"
        assert result.sql == sql

    def test_explicit_unregistered_schema_is_refused(self):
        sql = "SELECT * FROM demodatasource_1a2b3c4d5e6f7a8b.restricted.orders"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is False
        assert result.reason == "source_schema_mismatch"
        assert result.sql == sql

    def test_nested_cte_is_refused_when_writer_would_hoist_its_scope(self):
        sql = "SELECT * FROM orders WHERE EXISTS (WITH orders AS (SELECT 1 AS x) SELECT 1 FROM orders)"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is False
        assert result.reason == "cte_scope_unsupported"
        assert result.sql == sql

    def test_top_level_cte_keeps_physical_table_mapping(self):
        sql = "WITH recent AS (SELECT * FROM sales.orders) SELECT * FROM recent"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is True
        assert "demo_catalog.sales.orders" in result.sql
        assert "FROM recent" in result.sql

    def test_unsupported_native_construct_fails_closed(self):
        sql = "SELECT * FROM sales.orders FOR UPDATE"
        result = to_native(
            sql,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": _DEMO_SOURCE},
        )
        assert result.applied is False
        assert result.reason == "transpile_failed:UnsupportedError"
        assert result.sql == sql

    def test_non_transpilable_engine_fails_closed(self):
        # A CUSTOM_CONNECTOR has no known native dialect -> engine_not_transpilable.
        source = {**_DEMO_SOURCE, "sourceSubType": "CUSTOM_CONNECTOR"}
        result = to_native(
            _DEMO_ATHENA_SQL,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": source},
        )

        assert result.applied is False
        assert result.reason == "engine_not_transpilable"

    def test_no_native_catalog_fails_closed(self):
        source = {**_DEMO_SOURCE, "configuration": {"databaseName": "sales"}}  # no databricksCatalog
        result = to_native(
            _DEMO_ATHENA_SQL,
            dialect="athena",
            routing={"orders": {"datasourceId": "ds-databricks"}},
            sources={"ds-databricks": source},
        )

        assert result.applied is False
        assert result.reason == "no_native_catalog"

    def test_direct_jdbc_dialect_is_already_native(self):
        result = to_native(
            "SELECT 1 FROM t",
            dialect="postgres",
            routing={"t": {"datasourceId": "ds-pg"}},
            sources={
                "ds-pg": {
                    "sourceId": "ds-pg",
                    "queryEngine": "JDBC",
                    "queryable": True,
                    "configuration": {"engine": "POSTGRESQL"},
                }
            },
        )

        assert result.applied is False
        assert result.reason is None
        assert result.is_direct_jdbc is True

    def test_direct_jdbc_legacy_engine_default_is_postgres(self):
        result = to_native(
            "SELECT 1 FROM t",
            dialect="postgres",
            routing={"t": {"datasourceId": "ds-pg"}},
            sources={
                "ds-pg": {
                    "sourceId": "ds-pg",
                    "queryEngine": "JDBC",
                    "queryable": True,
                    "configuration": {},
                }
            },
        )

        assert result.reason is None
        assert result.is_direct_jdbc is True

    def test_direct_jdbc_requires_verified_source_and_matching_dialect(self):
        sql = "SELECT 1 FROM t"
        routing = {"t": {"datasourceId": "ds-pg"}}
        missing = to_native(sql, dialect="postgres", routing=routing, sources={})
        assert missing.reason == "source_unverified"
        assert missing.is_direct_jdbc is False

        wrong_engine = to_native(
            sql,
            dialect="postgres",
            routing=routing,
            sources={
                "ds-pg": {
                    "sourceId": "ds-pg",
                    "queryEngine": "JDBC",
                    "queryable": True,
                    "configuration": {"engine": "MYSQL"},
                }
            },
        )
        assert wrong_engine.reason == "source_dialect_mismatch"
        assert wrong_engine.is_direct_jdbc is False

    def test_direct_jdbc_cross_source_is_refused(self):
        sql = "SELECT * FROM orders JOIN customers ON orders.id = customers.id"
        result = to_native(
            sql,
            dialect="postgres",
            routing={
                "orders": {"datasourceId": "ds-pg"},
                "customers": {"datasourceId": "ds-databricks"},
            },
            sources={},
        )
        assert result.applied is False
        assert result.reason == "cross_source"
        assert result.is_direct_jdbc is False

    def test_direct_jdbc_unrouted_table_is_refused(self):
        result = to_native(
            "SELECT * FROM orders JOIN customers ON orders.id = customers.id",
            dialect="postgres",
            routing={"orders": {"datasourceId": "ds-pg"}},
            sources={},
        )
        assert result.reason == "incomplete_routing"
        assert result.is_direct_jdbc is False
