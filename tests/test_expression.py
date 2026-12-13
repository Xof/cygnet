# test_expression.py — Tests for the SQLRenderable protocol, render_sql()
# implementations, and the operator factory functions (op, ops, is_null, etc.).
#
# These tests exercise the expression layer in isolation — no builders,
# no executor, no FakeDB.  Each test creates expressions directly and
# calls render_sql() with a fresh params list.

from __future__ import annotations

from typing import Any

import pytest

import cygnet
from cygnet.expression import PrefixOp, SQLRenderable, SuffixOp
from tests.conftest import AccountTable, LogTable, TaggedTable


class TestSQLRenderableProtocol:
    def test_protocol_is_satisfiable(self):
        """A class with render_sql(params) -> str satisfies the protocol."""

        class FakeExpr:
            def render_sql(self, params: list[Any]) -> str:
                return "fake"

        expr: SQLRenderable = FakeExpr()
        assert expr.render_sql([]) == "fake"


class TestColumnProxyRenderSQL:
    def test_renders_qualified_name(self):
        params: list = []
        sql = AccountTable.name.render_sql(params)
        assert sql == "accounts.name"
        assert params == []

    def test_renders_with_table_override(self):
        params: list = []
        sql = LogTable.message.render_sql(params)
        assert sql == "log_entries.message"
        assert params == []

    def test_renders_column_rename(self):
        params: list = []
        sql = TaggedTable.tag.render_sql(params)
        assert sql == "taggedaccounts.tag_name"
        assert params == []


class TestLiteralRenderSQL:
    def test_renders_raw_sql(self):
        params: list = []
        lit = cygnet.lit("COUNT(*)")
        sql = lit.render_sql(params)
        assert sql == "COUNT(*)"
        assert params == []

    def test_ignores_params(self):
        params = ["existing"]
        lit = cygnet.lit("NOW()")
        sql = lit.render_sql(params)
        assert sql == "NOW()"
        assert params == ["existing"]


class TestPredicateRenderSQL:
    def test_simple_predicate(self):
        params: list = []
        pred = AccountTable.name == "Fred"
        sql = pred.render_sql(params)
        assert sql == "accounts.name = $1"
        assert params == ["Fred"]

    def test_column_to_column(self):
        params: list = []
        pred = AccountTable.id == LogTable.account_id
        sql = pred.render_sql(params)
        assert sql == "accounts.id = log_entries.account_id"
        assert params == []

    def test_compound_and(self):
        params: list = []
        pred = (AccountTable.name == "Fred") & (AccountTable.id > 1)
        sql = pred.render_sql(params)
        assert sql == "(accounts.name = $1) AND (accounts.id > $2)"
        assert params == ["Fred", 1]


class TestPrefixOp:
    def test_renders_prefix(self):
        params: list = []
        expr = AccountTable.name == "Fred"
        prefix = PrefixOp(op="NOT", operand=expr)
        sql = prefix.render_sql(params)
        assert sql == "NOT (accounts.name = $1)"
        assert params == ["Fred"]

    def test_and_compound(self):
        params: list = []
        prefix = PrefixOp(op="NOT", operand=AccountTable.name == "Fred")
        compound = prefix & (AccountTable.id > 1)
        sql = compound.render_sql(params)
        assert sql == "(NOT (accounts.name = $1)) AND (accounts.id > $2)"
        assert params == ["Fred", 1]

    def test_or_compound(self):
        params: list = []
        prefix = PrefixOp(op="NOT", operand=AccountTable.name == "Fred")
        compound = prefix | (AccountTable.id > 1)
        sql = compound.render_sql(params)
        assert sql == "(NOT (accounts.name = $1)) OR (accounts.id > $2)"
        assert params == ["Fred", 1]


class TestSuffixOp:
    def test_renders_suffix(self):
        params: list = []
        suffix = SuffixOp(operand=AccountTable.email, op="IS NULL")
        sql = suffix.render_sql(params)
        assert sql == "accounts.email IS NULL"
        assert params == []

    def test_and_compound(self):
        params: list = []
        suffix = SuffixOp(operand=AccountTable.email, op="IS NULL")
        compound = suffix & (AccountTable.name == "Fred")
        sql = compound.render_sql(params)
        assert sql == "(accounts.email IS NULL) AND (accounts.name = $1)"
        assert params == ["Fred"]

    def test_or_compound(self):
        params: list = []
        suffix = SuffixOp(operand=AccountTable.email, op="IS NOT NULL")
        compound = suffix | (AccountTable.name == "Fred")
        sql = compound.render_sql(params)
        assert sql == "(accounts.email IS NOT NULL) OR (accounts.name = $1)"
        assert params == ["Fred"]


class TestOpFunction:
    def test_infix_3arg(self):
        params: list = []
        pred = cygnet.op(AccountTable.name, "ILIKE", "%fred%")
        sql = pred.render_sql(params)
        assert sql == "accounts.name ILIKE $1"
        assert params == ["%fred%"]

    def test_prefix_2arg(self):
        params: list = []
        expr = cygnet.op("NOT", AccountTable.name == "Fred")
        sql = expr.render_sql(params)
        assert sql == "NOT (accounts.name = $1)"
        assert params == ["Fred"]

    def test_precreated_1arg(self):
        ILIKE = cygnet.op("ILIKE")
        params: list = []
        pred = ILIKE(AccountTable.name, "%fred%")
        sql = pred.render_sql(params)
        assert sql == "accounts.name ILIKE $1"
        assert params == ["%fred%"]

    def test_zero_args_raises(self):
        with pytest.raises(TypeError, match="requires 1, 2, or 3 arguments"):
            cygnet.op()

    def test_four_args_raises(self):
        with pytest.raises(TypeError, match="requires 1, 2, or 3 arguments"):
            cygnet.op("a", "b", "c", "d")


class TestOpsFunction:
    def test_suffix(self):
        params: list = []
        expr = cygnet.ops(AccountTable.email, "IS NULL")
        sql = expr.render_sql(params)
        assert sql == "accounts.email IS NULL"
        assert params == []


class TestIsNullIsNotNull:
    def test_is_null(self):
        params: list = []
        expr = cygnet.is_null(AccountTable.email)
        sql = expr.render_sql(params)
        assert sql == "accounts.email IS NULL"
        assert params == []

    def test_is_not_null(self):
        params: list = []
        expr = cygnet.is_not_null(AccountTable.email)
        sql = expr.render_sql(params)
        assert sql == "accounts.email IS NOT NULL"
        assert params == []


class TestOperatorNodeEquality:
    """#70.3: PrefixOp, SuffixOp and _Exists follow ADR 0009 like the other
    expression nodes — `==` builds SQL, and the nodes are unhashable."""

    def _exists(self) -> Any:
        from tests.conftest import FakeDB

        return cygnet.exists(cygnet.SELECT(FakeDB(), cygnet.lit("1")).FROM(LogTable))

    def test_suffix_eq_builds_predicate(self):
        result = cygnet.is_null(AccountTable.id) == cygnet.is_null(AccountTable.name)
        from cygnet.predicate import Predicate

        assert isinstance(result, Predicate)

    def test_nodes_are_unhashable(self):
        for node in (
            cygnet.is_null(AccountTable.id),
            ~(AccountTable.id == 1),
            self._exists(),
        ):
            with pytest.raises(TypeError, match="unhashable"):
                hash(node)

    def test_suffix_compared_to_false_renders(self):
        params: list = []
        sql = (cygnet.is_null(AccountTable.email) == False).render_sql(params)  # noqa: E712
        assert sql == "(accounts.email IS NULL) = $1"
        assert params == [False]

    def test_prefix_compared_to_false_renders(self):
        params: list = []
        sql = ((~(AccountTable.id == 1)) == False).render_sql(params)  # noqa: E712
        assert sql == "(NOT (accounts.id = $1)) = $2"

    def test_exists_compared_to_false_renders(self):
        params: list = []
        sql = (self._exists() == False).render_sql(params)  # noqa: E712
        assert sql == "(EXISTS (SELECT 1 FROM log_entries)) = $1"

    def test_suffix_ordering_comparison_renders(self):
        params: list = []
        sql = (cygnet.is_null(AccountTable.id) < 1).render_sql(params)
        assert sql == "(accounts.id IS NULL) < $1"

    async def test_where_suffix_eq_false(self):
        from tests.conftest import FakeDB

        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(cygnet.is_null(AccountTable.email) == False)  # noqa: E712
        )
        assert "WHERE ((accounts.email IS NULL) = $1)" in db.last_sql


class TestPlainValueOperands:
    """#70.4: plain Python values in boolean positions bind as $N; in
    ordering / grouping / partition positions they are rejected, because a
    bound constant there would sort or group by nothing."""

    def test_and_with_plain_value_binds(self):
        params: list = []
        sql = ((AccountTable.id == 1) & True).render_sql(params)
        assert sql == "(accounts.id = $1) AND ($2)"
        assert params == [1, True]

    def test_or_with_plain_value_binds(self):
        params: list = []
        sql = ((AccountTable.id == 1) | False).render_sql(params)
        assert sql == "(accounts.id = $1) OR ($2)"
        assert params == [1, False]

    def test_prefix_with_plain_value_binds(self):
        params: list = []
        sql = cygnet.op("NOT", True).render_sql(params)
        assert sql == "NOT ($1)"
        assert params == [True]

    def test_suffix_with_plain_value_binds(self):
        # A suffix operator that implies its operand's type still binds a
        # plain value: PG resolves `$1 IS TRUE` as boolean.
        params: list = []
        assert cygnet.ops(True, "IS TRUE").render_sql(params) == "$1 IS TRUE"
        assert params == [True]

    @pytest.mark.parametrize(
        "build",
        [
            lambda: cygnet.is_null(1),
            lambda: cygnet.is_not_null("x"),
            lambda: cygnet.ops(1, "IS NULL"),
            lambda: cygnet.ops(1, "  is   not  null "),
            lambda: cygnet.ops(1, "ISNULL"),
            lambda: cygnet.ops(1, "notnull"),
        ],
    )
    def test_null_test_on_plain_value_raises(self, build):
        # #94(f): `$1 IS NULL` gives PG no type for $1, so it fails with
        # IndeterminateDatatype; refuse it when the expression is built.
        with pytest.raises(TypeError, match="IS NULL"):
            build()

    def test_null_test_on_renderable_still_works(self):
        params: list = []
        assert cygnet.is_null(cygnet.lit("NULL::int")).render_sql(params) == (
            "NULL::int IS NULL"
        )

    def test_over_partition_by_plain_value_raises(self):
        with pytest.raises(TypeError, match="partition_by"):
            cygnet.fn("row_number")().OVER(partition_by=[1])

    def test_over_order_by_plain_value_raises(self):
        with pytest.raises(TypeError, match="order_by"):
            cygnet.fn("row_number")().OVER(order_by=[1])

    def test_over_order_by_tuple_plain_value_raises(self):
        with pytest.raises(TypeError, match="order_by"):
            cygnet.fn("row_number")().OVER(order_by=[("name", "DESC")])

    def test_over_partition_by_one_shot_iterable_is_kept(self):
        # The validation pass must not consume a generator before the
        # WindowSpec is built from it.
        params: list = []
        sql = (
            cygnet.fn("row_number")()
            .OVER(partition_by=(c for c in [AccountTable.id]))
            .render_sql(params)
        )
        assert sql == "row_number() OVER (PARTITION BY accounts.id)"

    def test_over_with_renderables_still_works(self):
        params: list = []
        sql = (
            cygnet.fn("row_number")()
            .OVER(partition_by=[cygnet.lit("1")], order_by=[(AccountTable.id, "DESC")])
            .render_sql(params)
        )
        assert sql == "row_number() OVER (PARTITION BY 1 ORDER BY accounts.id DESC)"

    def test_order_by_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="ORDER_BY"):
            cygnet.SELECT(FakeDB()).FROM(AccountTable).ORDER_BY(1)

    def test_group_by_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="GROUP_BY"):
            cygnet.SELECT(FakeDB(), AccountTable.name).FROM(AccountTable).GROUP_BY(
                "name"
            )

    # #94(d): the same call-time check on every other position that renders
    # its argument directly; before it, these failed at render time with
    # AttributeError: 'int' object has no attribute 'render_sql'.
    def test_select_list_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="SELECT"):
            cygnet.SELECT(FakeDB(), AccountTable.name, 1)

    def test_select_where_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="WHERE"):
            cygnet.SELECT(FakeDB()).FROM(AccountTable).WHERE(1)  # type: ignore[arg-type]

    def test_update_where_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="WHERE"):
            cygnet.UPDATE(FakeDB()).SET(AccountTable, name="x").WHERE(True)  # type: ignore[arg-type]

    def test_delete_where_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="WHERE"):
            cygnet.DELETE(FakeDB()).FROM(AccountTable).WHERE(None)  # type: ignore[arg-type]

    def test_where_all_sentinel_still_accepted(self):
        from tests.conftest import FakeDB

        b = cygnet.DELETE(FakeDB()).FROM(AccountTable).WHERE(cygnet.all)
        assert b.sql()[0] == "DELETE FROM accounts"

    def test_having_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="HAVING"):
            cygnet.SELECT(FakeDB(), AccountTable.name).FROM(AccountTable).HAVING(1)  # type: ignore[arg-type]

    def test_distinct_on_plain_value_raises(self):
        from tests.conftest import FakeDB

        with pytest.raises(TypeError, match="DISTINCT_ON"):
            cygnet.SELECT(FakeDB()).FROM(AccountTable).DISTINCT_ON(1)  # type: ignore[arg-type]


class TestLogicalConnectivesOnNonPredicates:
    """#73.2: the AND/OR/NOT operators on expression types other than
    Predicate each build their own wrapper, so each needs its own pin."""

    def test_invert_is_null_wraps_in_not(self):
        # ~ is the general NOT wrapping, not a rewrite to IS NOT NULL.
        params: list = []
        sql = (~cygnet.is_null(AccountTable.email)).render_sql(params)
        assert sql == "NOT (accounts.email IS NULL)"
        assert params == []

    def test_function_call_and_or(self):
        starts = cygnet.fn("starts_with")(AccountTable.name, "F")
        params: list = []
        sql = (starts & (AccountTable.id == 1)).render_sql(params)
        assert sql == "(starts_with(accounts.name, $1)) AND (accounts.id = $2)"
        assert params == ["F", 1]
        params = []
        sql = (starts | (AccountTable.id == 1)).render_sql(params)
        assert sql == "(starts_with(accounts.name, $1)) OR (accounts.id = $2)"
        assert params == ["F", 1]
