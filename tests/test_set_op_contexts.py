# test_set_op_contexts.py — set-operation chains (UNION / INTERSECT / EXCEPT)
# used as the body of a CTE, an IN subquery, a LATERAL subquery and the source
# of INSERT…SELECT, plus the `cte(columns=...)` width rule for set-op bodies.
#
# test_set_ops.py covers set ops at statement level.  Each context here renders
# the inner builder through a different path (WITH clause, SQLRenderable
# `render_sql`, join renderer, INSERT source), and every one must keep three
# things the top-level path guarantees: the mixed-precedence wrap (#60), the
# compound-level ORDER BY / LIMIT staying with the whole chain, and a single
# monotonic $N sequence across the whole statement.  Builders are mutable
# (UNION returns self), so every test builds its operands fresh.

from __future__ import annotations

import pytest

import cygnet
from tests.conftest import AccountTable, FakeDB, LogTable

A = AccountTable
L = LogTable


def _operands(db: FakeDB):
    """Three single-column operands, each with one bind so numbering shows."""
    a = cygnet.SELECT(db, A.id).FROM(A).WHERE(A.id > 1)
    b = cygnet.SELECT(db, L.account_id).FROM(L).WHERE(L.id > 2)
    c = cygnet.SELECT(db, A.id).FROM(A).WHERE(A.id < 9)
    return a, b, c


A_SQL = "SELECT accounts.id FROM accounts WHERE (accounts.id > $%d)"
B_SQL = "SELECT log_entries.account_id FROM log_entries WHERE (log_entries.id > $%d)"
C_SQL = "SELECT accounts.id FROM accounts WHERE (accounts.id < $%d)"


class TestSetOpInCTE:
    async def test_union_body_threads_params_into_outer_where(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        ids = cygnet.cte("ids", a.UNION(b))
        sql, params = (
            cygnet.SELECT(db, ids.id).WITH(ids).FROM(ids).WHERE(ids.id != 7).sql()
        )
        assert sql == (
            f"WITH ids(id) AS ({A_SQL % 1} UNION ({B_SQL % 2})) "
            "SELECT ids.id FROM ids WHERE (ids.id != $3)"
        )
        assert params == [1, 2, 7]

    async def test_mixed_precedence_wraps_left_inside_the_with_body(self):
        db = FakeDB()
        a, b, c = _operands(db)
        ids = cygnet.cte("ids", a.UNION(b).INTERSECT(c))
        sql, params = cygnet.SELECT(db, ids.id).WITH(ids).FROM(ids).sql()
        assert sql == (
            f"WITH ids(id) AS (({A_SQL % 1} UNION ({B_SQL % 2})) "
            f"INTERSECT ({C_SQL % 3})) SELECT ids.id FROM ids"
        )
        assert params == [1, 2, 9]

    async def test_compound_order_by_limit_stay_inside_the_with_body(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        ids = cygnet.cte("ids", a.UNION_ALL(b).ORDER_BY(cygnet.lit("id")).LIMIT(3))
        sql, _ = cygnet.SELECT(db, ids.id).WITH(ids).FROM(ids).sql()
        assert sql == (
            f"WITH ids(id) AS ({A_SQL % 1} UNION ALL ({B_SQL % 2}) "
            "ORDER BY id LIMIT 3) SELECT ids.id FROM ids"
        )

    async def test_columns_inferred_from_left_operand(self):
        db = FakeDB()
        left = cygnet.SELECT(db, A.id, A.name).FROM(A)
        right = cygnet.SELECT(db, L.account_id, L.message).FROM(L)
        ids = cygnet.cte("ids", left.UNION(right))
        assert [f.attr_name for f in ids.fields] == ["id", "name"]

    async def test_two_ctes_one_with_set_op_number_params_in_order(self):
        db = FakeDB()
        a, b, c = _operands(db)
        first = cygnet.cte("first", a.UNION(b))
        second = cygnet.cte("second", cygnet.SELECT(db, A.id).FROM(A).EXCEPT_(c))
        sql, params = (
            cygnet.SELECT(db, first.id)
            .WITH(first, second)
            .FROM(first)
            .JOIN(second, ON=first.id == second.id)
            .sql()
        )
        assert sql.startswith("WITH first(id) AS (")
        assert (
            "second(id) AS (SELECT accounts.id FROM accounts EXCEPT "
            "(SELECT accounts.id FROM accounts WHERE (accounts.id < $3)))"
        ) in sql
        assert params == [1, 2, 9]


class TestSetOpInSubquery:
    async def test_in_subquery_renders_chain_inside_one_pair_of_parens(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        sql, params = (
            cygnet.SELECT(db)
            .FROM(A)
            .WHERE(cygnet.op(A.id, "IN", a.UNION(b)))
            .WHERE(A.name == "z")
            .sql()
        )
        assert (
            f"(accounts.id IN ({A_SQL % 1} UNION ({B_SQL % 2}))) "
            "AND (accounts.name = $3)"
        ) in sql
        assert params == [1, 2, "z"]

    async def test_not_in_subquery_with_mixed_precedence_is_grouped(self):
        db = FakeDB()
        a, b, c = _operands(db)
        sql, params = (
            cygnet.SELECT(db)
            .FROM(A)
            .WHERE(cygnet.op(A.id, "NOT IN", a.UNION(b).INTERSECT(c)))
            .sql()
        )
        assert (
            f"accounts.id NOT IN (({A_SQL % 1} UNION ({B_SQL % 2})) "
            f"INTERSECT ({C_SQL % 3}))"
        ) in sql
        assert params == [1, 2, 9]

    async def test_exists_over_set_op(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        sql, _ = cygnet.SELECT(db).FROM(A).WHERE(cygnet.exists(a.UNION(b))).sql()
        assert f"EXISTS ({A_SQL % 1} UNION ({B_SQL % 2}))" in sql


class TestSetOpInLateral:
    async def test_lateral_body_keeps_chain_order_by_limit_and_params(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        lat = cygnet.lateral("x", a.UNION(b).ORDER_BY(cygnet.lit("id")).LIMIT(2))
        sql, params = cygnet.SELECT(db, A.name, lat.id).FROM(A).JOIN_LATERAL(lat).sql()
        assert sql == (
            "SELECT accounts.name, x.id FROM accounts INNER JOIN LATERAL "
            f"({A_SQL % 1} UNION ({B_SQL % 2}) ORDER BY id LIMIT 2) x(id) ON true"
        )
        assert params == [1, 2]

    async def test_left_join_lateral_numbers_after_outer_where(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        lat = cygnet.lateral("x", a.UNION_ALL(b))
        sql, params = (
            cygnet.SELECT(db, A.name, lat.id)
            .FROM(A)
            .LEFT_JOIN_LATERAL(lat)
            .WHERE(A.name == "z")
            .sql()
        )
        assert f"LEFT JOIN LATERAL ({A_SQL % 1} UNION ALL ({B_SQL % 2})) x(id)" in sql
        assert sql.endswith("WHERE (accounts.name = $3)")
        assert params == [1, 2, "z"]


class TestSetOpAsInsertSource:
    async def test_insert_select_union_source(self):
        db = FakeDB()
        a, b, _ = _operands(db)
        sql, params = (
            cygnet.INSERT(db).INTO(L).SELECT(a.UNION(b), columns=["account_id"]).sql()
        )
        assert sql == (
            f"INSERT INTO log_entries (account_id) {A_SQL % 1} "
            f"UNION ({B_SQL % 2}) RETURNING id"
        )
        assert params == [1, 2]

    async def test_insert_select_columns_inferred_from_left_operand(self):
        db = FakeDB()
        left = cygnet.SELECT(db, A.name, A.email).FROM(A)
        right = cygnet.SELECT(db, A.name, A.email).FROM(A).WHERE(A.id > 3)
        sql, params = cygnet.INSERT(db).INTO(A).SELECT(left.UNION(right)).sql()
        assert sql.startswith("INSERT INTO accounts (name, email) SELECT ")
        assert params == [3]

    async def test_insert_select_mixed_precedence_wraps_left(self):
        db = FakeDB()
        a, b, c = _operands(db)
        sql, params = (
            cygnet.INSERT(db)
            .INTO(L)
            .SELECT(a.UNION(b).INTERSECT(c), columns=["account_id"])
            .sql()
        )
        assert sql == (
            f"INSERT INTO log_entries (account_id) ({A_SQL % 1} UNION ({B_SQL % 2})) "
            f"INTERSECT ({C_SQL % 3}) RETURNING id"
        )
        assert params == [1, 2, 9]

    async def test_insert_select_executes_and_returns_pks(self):
        db = FakeDB(rows=[(7,), (8,)])
        a, b, _ = _operands(db)
        pks = await cygnet.INSERT(db).INTO(L).SELECT(a.UNION(b), columns=["account_id"])
        assert pks == [7, 8]


class TestCTEWidthWithSetOps:
    """`cte(columns=...)` counts the LEFT operand's projection only (see the
    cte() docstring); PG itself enforces that the other operands agree."""

    @staticmethod
    def _two_vs_one(db):
        left = cygnet.SELECT(db, A.id, A.name).FROM(A)
        right = cygnet.SELECT(db, L.account_id).FROM(L)
        return left, right

    async def test_width_matching_left_operand_is_accepted(self):
        left, right = self._two_vs_one(FakeDB())
        c = cygnet.cte("c", left.UNION(right), columns=["a", "b"])
        assert [f.attr_name for f in c.fields] == ["a", "b"]

    async def test_width_matching_only_right_operand_is_rejected(self):
        left, right = self._two_vs_one(FakeDB())
        with pytest.raises(ValueError, match=r"names 1 column\(s\) but .* projects 2"):
            cygnet.cte("c", left.UNION(right), columns=["a"])

    async def test_width_counts_chain_from_leftmost_operand(self):
        db = FakeDB()
        left, right = self._two_vs_one(db)
        extra = cygnet.SELECT(db, A.id, A.name, A.email).FROM(A)
        chain = left.UNION(right).EXCEPT_(extra)
        with pytest.raises(ValueError, match=r"names 3 column\(s\) but .* projects 2"):
            cygnet.cte("c", chain, columns=["a", "b", "c"])

    async def test_bare_left_operand_counts_all_model_fields(self):
        db = FakeDB()
        bare = cygnet.SELECT(db).FROM(A)  # id, name, email
        other = cygnet.SELECT(db, A.id).FROM(A)
        with pytest.raises(ValueError, match=r"names 1 column\(s\) but .* projects 3"):
            cygnet.cte("c", bare.UNION(other), columns=["only"])
        ok = cygnet.cte(
            "c",
            cygnet.SELECT(db).FROM(A).UNION(cygnet.SELECT(db).FROM(A)),
            columns=["x", "y", "z"],
        )
        assert len(ok.fields) == 3

    async def test_bare_right_operand_does_not_widen_the_count(self):
        db = FakeDB()
        left = cygnet.SELECT(db, A.id).FROM(A)
        right = cygnet.SELECT(db).FROM(A)
        c = cygnet.cte("c", left.UNION(right), columns=["only"])
        assert [f.attr_name for f in c.fields] == ["only"]

    async def test_lateral_applies_the_same_left_operand_rule(self):
        left, right = self._two_vs_one(FakeDB())
        with pytest.raises(ValueError, match=r"names 1 column\(s\) but .* projects 2"):
            cygnet.lateral("x", left.UNION(right), columns=["a"])
        lat = cygnet.lateral("x", left.UNION(right), columns=["a", "b"])
        assert [f.attr_name for f in lat.fields] == ["a", "b"]

    async def test_explicit_columns_alias_the_set_op_in_rendered_sql(self):
        db = FakeDB()
        left, right = self._two_vs_one(db)
        c = cygnet.cte("c", left.UNION(right), columns=["a", "b"])
        sql, _ = cygnet.SELECT(db, c.a).WITH(c).FROM(c).sql()
        assert sql.startswith("WITH c(a, b) AS (SELECT accounts.id, accounts.name FROM")
