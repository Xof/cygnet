# test_set_ops.py — Tests for DISTINCT ON, UNION / INTERSECT / EXCEPT
# (and their ALL variants), and the trailing-ORDER BY/LIMIT semantics
# that bind to the whole compound rather than the last operand.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
import cygnet.functions as f
from cygnet.annotations import DBKey
from tests.conftest import AccountTable, FakeDB


@dataclasses.dataclass
@cygnet.table("cities")
class City:
    id: Annotated[int, DBKey]
    name: str
    country: str


CityTable = cygnet.Table(City)


class TestDistinctOn:
    async def test_distinct_on_single_column(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .DISTINCT_ON(CityTable.country)
            .FROM(CityTable)
            .ORDER_BY(CityTable.country, CityTable.name)
        )
        assert "SELECT DISTINCT ON (cities.country) " in db.last_sql

    async def test_distinct_on_multiple_columns(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .DISTINCT_ON(CityTable.country, CityTable.name)
            .FROM(CityTable)
        )
        assert "DISTINCT ON (cities.country, cities.name) " in db.last_sql

    async def test_distinct_on_empty_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one column"):
            cygnet.SELECT(db).DISTINCT_ON()

    async def test_distinct_and_distinct_on_are_mutually_exclusive(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="mutually exclusive"):
            cygnet.SELECT(db).DISTINCT().DISTINCT_ON(CityTable.country)
        with pytest.raises(ValueError, match="mutually exclusive"):
            cygnet.SELECT(db).DISTINCT_ON(CityTable.country).DISTINCT()


class TestSetOps:
    async def test_union(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right)
        sql = db.last_sql
        assert sql == (
            "SELECT accounts.name FROM accounts UNION (SELECT cities.name FROM cities)"
        )

    async def test_union_all_preserves_duplicates(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION_ALL(right)
        assert db.last_sql == (
            "SELECT accounts.name FROM accounts "
            "UNION ALL (SELECT cities.name FROM cities)"
        )

    async def test_intersect_and_except(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        await left.INTERSECT(cygnet.SELECT(db, CityTable.name).FROM(CityTable))
        assert db.last_sql == (
            "SELECT accounts.name FROM accounts "
            "INTERSECT (SELECT cities.name FROM cities)"
        )

        db2 = FakeDB(rows=[])
        left2 = cygnet.SELECT(db2, AccountTable.name).FROM(AccountTable)
        await left2.EXCEPT_(cygnet.SELECT(db2, CityTable.name).FROM(CityTable))
        assert db2.last_sql == (
            "SELECT accounts.name FROM accounts EXCEPT (SELECT cities.name FROM cities)"
        )

    async def test_chained_set_ops(self):
        """`a UNION b UNION ALL c` chains in declaration order."""
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await a.UNION(b).UNION_ALL(c)
        sql = db.last_sql
        # Same-precedence operators chain in declaration order without
        # wrapping the left side.
        assert sql == (
            "SELECT accounts.name FROM accounts UNION (SELECT cities.name FROM cities) "
            "UNION ALL (SELECT accounts.email FROM accounts)"
        )

    async def test_compound_order_by_limit_applies_to_whole(self):
        """ORDER BY / LIMIT chained AFTER the set-op apply to the
        compound result, emitted at the end of the rendered SQL."""
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right).ORDER_BY(cygnet.lit("name")).LIMIT(10)
        sql = db.last_sql
        # Order: left SELECT, UNION, right SELECT, ORDER BY, LIMIT.
        assert sql.index(" UNION ") < sql.index(" ORDER BY ") < sql.index(" LIMIT ")

    async def test_set_op_param_numbering_monotonic(self):
        """Bind params from each operand are appended to a single shared
        list, so $N stays monotonic across the compound."""
        db = FakeDB(rows=[])
        left = (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .WHERE(AccountTable.id > 10)
        )
        right = (
            cygnet.SELECT(db, CityTable.name)
            .FROM(CityTable)
            .WHERE(CityTable.country == "DE")
        )
        await left.UNION(right)
        # Left consumes $1, right consumes $2.
        assert "(accounts.id > $1)" in db.last_sql
        assert "(cities.country = $2)" in db.last_sql
        assert db.last_params == [10, "DE"]

    async def test_set_op_with_explicit_columns_returns_tuples(self):
        """The compound result shape follows the leftmost SELECT's
        column shape: explicit columns → tuples."""
        rows = [("Fred",), ("Wilma",), ("Berlin",)]
        db = FakeDB(rows=rows)
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        result = await left.UNION(right)
        assert result == rows

    async def test_plain_operand_is_parenthesised(self):
        """B7 / OQ8: operands render wrapped in parens."""
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right)
        assert "UNION (SELECT cities.name FROM cities)" in db.last_sql

    async def test_operand_order_by_limit_scoped_by_parens(self):
        """B7 / OQ8: an operand's own ORDER BY / LIMIT must sit INSIDE its
        parentheses so it binds to that operand, not leak into the compound
        (which silently rebound it to the whole UNION, or duplicated the
        left's compound-level ORDER BY into a syntax error)."""
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = (
            cygnet.SELECT(db, CityTable.name)
            .FROM(CityTable)
            .ORDER_BY(CityTable.name)
            .LIMIT(5)
        )
        await left.UNION(right)
        assert (
            "UNION (SELECT cities.name FROM cities ORDER BY cities.name ASC LIMIT 5)"
        ) in db.last_sql

    async def test_nested_operand_set_op_is_grouped(self):
        """B7: a set-op used AS an operand keeps its own grouping via the
        operand parens — `z INTERSECT (x UNION y)`, not the flattened
        `(z INTERSECT x) UNION y` that PG infers from unparenthesised SQL."""
        db = FakeDB(rows=[])
        x = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        y = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        z = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await z.INTERSECT(x.UNION(y))
        assert (
            "INTERSECT (SELECT accounts.name FROM accounts "
            "UNION (SELECT cities.name FROM cities))"
        ) in db.last_sql


@dataclasses.dataclass
@cygnet.table("grants")
class Grant:
    id: Annotated[int, DBKey]
    user: str


GrantTable = cygnet.Table(Grant)


class TestSetOpPrecedence:
    """#60: chained set ops evaluate left to right even though PostgreSQL
    binds INTERSECT tighter than UNION / EXCEPT."""

    async def test_union_then_intersect_wraps_left_side(self):
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await a.UNION(b).INTERSECT(c)
        assert db.last_sql == (
            "(SELECT accounts.name FROM accounts"
            " UNION (SELECT cities.name FROM cities))"
            " INTERSECT (SELECT accounts.email FROM accounts)"
        )

    async def test_except_then_intersect_all_wraps_left_side(self):
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await a.EXCEPT_ALL(b).INTERSECT_ALL(c)
        assert db.last_sql.startswith(
            "(SELECT accounts.name FROM accounts EXCEPT ALL ("
        )
        assert db.last_sql.endswith(
            ") INTERSECT ALL (SELECT accounts.email FROM accounts)"
        )

    async def test_intersect_then_union_is_not_wrapped(self):
        """INTERSECT first already groups left to right in PG; no parens."""
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await a.INTERSECT(b).UNION(c)
        assert db.last_sql.startswith("SELECT accounts.name FROM accounts INTERSECT (")

    async def test_repeated_mixed_chain_wraps_each_time(self):
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        d = cygnet.SELECT(db, CityTable.country).FROM(CityTable)
        e = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        await a.UNION(b).INTERSECT(c).UNION(d).INTERSECT(e)
        assert db.last_sql == (
            "((SELECT accounts.name FROM accounts"
            " UNION (SELECT cities.name FROM cities))"
            " INTERSECT (SELECT accounts.email FROM accounts)"
            " UNION (SELECT cities.country FROM cities))"
            " INTERSECT (SELECT accounts.name FROM accounts)"
        )

    async def test_wrap_keeps_with_prefix_outside(self):
        """The WITH list must stay outside the parens so later operands can
        still reference the CTE."""
        db = FakeDB(rows=[])
        names = cygnet.cte(
            "names", cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        )
        a = cygnet.SELECT(db, names.name).FROM(names).WITH(names)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, names.name).FROM(names)
        await a.UNION(b).INTERSECT(c)
        assert db.last_sql.startswith(
            "WITH names(name) AS (SELECT accounts.name FROM accounts) "
            "(SELECT names.name"
        )
        assert db.last_sql.endswith(") INTERSECT (SELECT names.name FROM names)")

    async def test_compound_order_by_limit_stays_outside_wrap(self):
        db = FakeDB(rows=[])
        a = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        c = cygnet.SELECT(db, AccountTable.email).FROM(AccountTable)
        await a.UNION(b).INTERSECT(c).ORDER_BY(cygnet.lit("1")).LIMIT(3)
        assert db.last_sql.endswith(
            " INTERSECT (SELECT accounts.email FROM accounts) ORDER BY 1 LIMIT 3"
        )


class TestCompoundOrderBy:
    """#60: after a set op PostgreSQL accepts only output-column names or
    ordinals in ORDER BY."""

    async def test_column_proxy_renders_unqualified(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right).ORDER_BY(AccountTable.name, DESC=True)
        assert db.last_sql.endswith(") ORDER BY name DESC")

    async def test_column_proxy_name_is_quoted_when_needed(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, GrantTable.user).FROM(GrantTable)
        right = cygnet.SELECT(db, GrantTable.user).FROM(GrantTable)
        await left.UNION(right).ORDER_BY(GrantTable.user)
        assert db.last_sql.endswith(' ORDER BY "user" ASC')

    async def test_literal_passes_through(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right).ORDER_BY(cygnet.lit("1"), DESC=True)
        assert db.last_sql.endswith(") ORDER BY 1 DESC")

    async def test_expression_raises(self):
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        builder = left.UNION(right).ORDER_BY(f.lower(AccountTable.name))
        with pytest.raises(ValueError, match="UNION/INTERSECT/EXCEPT"):
            builder.sql()

    async def test_foreign_renderable_with_direction_flag_raises(self):
        # #90: the compound pass-through must not be granted by a duck-typed
        # attribute; only a genuine Literal is the output-column escape hatch.
        class Sneaky:
            _renders_own_direction = True

            def render_sql(self, params):
                return "1; DROP TABLE accounts; --"

        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        builder = left.UNION(right).ORDER_BY(Sneaky())
        with pytest.raises(ValueError, match="UNION/INTERSECT/EXCEPT"):
            builder.sql()

    async def test_literal_subclass_still_passes_through(self):
        class MyLit(cygnet.Literal):
            pass

        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        right = cygnet.SELECT(db, CityTable.name).FROM(CityTable)
        await left.UNION(right).ORDER_BY(MyLit("1"))
        assert db.last_sql.endswith(") ORDER BY 1")

    async def test_nulls_on_literal_and_column(self):
        """#114.a: the compound ORDER BY path renders NULLS FIRST/LAST too."""
        db = FakeDB(rows=[])
        left = cygnet.SELECT(db, GrantTable.user).FROM(GrantTable)
        right = cygnet.SELECT(db, GrantTable.user).FROM(GrantTable)
        await (
            left.UNION(right)
            .ORDER_BY(cygnet.lit("1"), NULLS="FIRST")
            .ORDER_BY(GrantTable.user, DESC=True, NULLS="LAST")
        )
        assert db.last_sql.endswith(
            ' ORDER BY 1 ASC NULLS FIRST, "user" DESC NULLS LAST'
        )

    async def test_without_set_op_column_stays_qualified(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .ORDER_BY(AccountTable.name)
        )
        assert db.last_sql.endswith(" ORDER BY accounts.name ASC")
