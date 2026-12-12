# test_predicate.py — Tests for Predicate tree construction and SQL rendering.
#
# Exercises all comparison operators (==, !=, <, >, <=, >=), compound
# predicates (& / |), nesting, column-to-column comparisons (no params),
# and parameter accumulation across multiple render_sql() calls.

from __future__ import annotations

import pytest

from tests.conftest import AccountTable, LogTable


class TestPredicate:
    def test_equality_renders(self):
        params: list = []
        sql = (AccountTable.name == "Fred").render_sql(params)
        assert sql == "accounts.name = $1"
        assert params == ["Fred"]

    def test_inequality_renders(self):
        params: list = []
        sql = (AccountTable.name != "Fred").render_sql(params)
        assert sql == "accounts.name != $1"
        assert params == ["Fred"]

    def test_lt_gt(self):
        params: list = []
        sql = (AccountTable.id > 5).render_sql(params)
        assert sql == "accounts.id > $1"
        assert params == [5]

    def test_and_compound(self):
        params: list = []
        pred = (AccountTable.name == "Fred") & (AccountTable.id > 1)
        sql = pred.render_sql(params)
        assert sql == "(accounts.name = $1) AND (accounts.id > $2)"
        assert params == ["Fred", 1]

    def test_or_compound(self):
        params: list = []
        pred = (AccountTable.name == "Fred") | (AccountTable.name == "Wilma")
        sql = pred.render_sql(params)
        assert sql == "(accounts.name = $1) OR (accounts.name = $2)"
        assert params == ["Fred", "Wilma"]

    def test_nested_compound(self):
        params: list = []
        pred = ((AccountTable.name == "Fred") & (AccountTable.id > 1)) | (
            AccountTable.email == "x@example.com"
        )
        sql = pred.render_sql(params)
        assert sql == (
            "((accounts.name = $1) AND (accounts.id > $2)) OR (accounts.email = $3)"
        )
        assert params == ["Fred", 1, "x@example.com"]

    def test_lt_renders(self):
        params: list = []
        sql = (AccountTable.id < 5).render_sql(params)
        assert sql == "accounts.id < $1"
        assert params == [5]

    def test_le_renders(self):
        params: list = []
        sql = (AccountTable.id <= 5).render_sql(params)
        assert sql == "accounts.id <= $1"
        assert params == [5]

    def test_ge_renders(self):
        params: list = []
        sql = (AccountTable.id >= 5).render_sql(params)
        assert sql == "accounts.id >= $1"
        assert params == [5]

    def test_column_to_column_renders_as_columns(self):
        """Both sides should render as column refs, not parameters."""
        params: list = []
        pred = AccountTable.id == LogTable.account_id
        sql = pred.render_sql(params)
        assert sql == "accounts.id = log_entries.account_id"
        assert params == []

    def test_params_accumulate_across_predicates(self):
        params: list = []
        p1 = (AccountTable.name == "Fred").render_sql(params)
        p2 = (AccountTable.id == 1).render_sql(params)
        assert "$1" in p1
        assert "$2" in p2
        assert params == ["Fred", 1]

    def test_invert_negates(self):
        """~predicate produces NOT (predicate) — Pythonic equivalent of
        cygnet.op('NOT', ...)."""
        params: list = []
        sql = (~(AccountTable.id == 1)).render_sql(params)
        assert sql == "NOT (accounts.id = $1)"
        assert params == [1]

    def test_invert_combines_with_and(self):
        """An inverted predicate must still participate in & / |."""
        params: list = []
        pred = ~(AccountTable.name == "Fred") & (AccountTable.id > 1)
        sql = pred.render_sql(params)
        assert sql == "(NOT (accounts.name = $1)) AND (accounts.id > $2)"
        assert params == ["Fred", 1]

    def test_double_invert_renders_double_not(self):
        """~~p emits NOT (NOT (p)) without simplification."""
        params: list = []
        sql = (~~(AccountTable.id == 1)).render_sql(params)
        assert sql == "NOT (NOT (accounts.id = $1))"
        assert params == [1]


class TestArithmeticOperators:
    """Forward and reflected arithmetic overloads on the _InfixOps mixin.

    The reflected ops (__radd__/__rsub__/__rmul__/__rtruediv__/__rmod__) fire
    when a plain Python value sits on the LEFT (`10 - col`): Python can't use
    the int's __sub__, so it calls col.__rsub__(10).  For the non-commutative
    `-` / `/` / `%`, operand ORDER is load-bearing — `10 - col` must render the
    literal placeholder FIRST then the column ($1 - accounts.id), NOT swapped.
    These assertions pin that order so a copy-paste slip can't silently invert
    a result.
    """

    @pytest.mark.parametrize(
        ("expr", "expected_sql", "expected_params"),
        [
            # Forward ops: column on the left, value parameterised on the right.
            (AccountTable.id + 5, "accounts.id + $1", [5]),
            (AccountTable.id - 5, "accounts.id - $1", [5]),
            (AccountTable.id * 5, "accounts.id * $1", [5]),
            (AccountTable.id / 5, "accounts.id / $1", [5]),
            (AccountTable.id % 5, "accounts.id % $1", [5]),
            # Reflected ops: literal on the left, column on the right.  For the
            # non-commutative ops the placeholder must precede the column.
            (10 + AccountTable.id, "$1 + accounts.id", [10]),
            (10 - AccountTable.id, "$1 - accounts.id", [10]),
            (10 * AccountTable.id, "$1 * accounts.id", [10]),
            (10 / AccountTable.id, "$1 / accounts.id", [10]),
            (10 % AccountTable.id, "$1 % accounts.id", [10]),
        ],
    )
    def test_arithmetic_renders(self, expr, expected_sql, expected_params):
        params: list = []
        sql = expr.render_sql(params)
        assert sql == expected_sql
        assert params == expected_params


class TestNullComparison:
    """B6 / OQ7: `== None` / `!= None` must render as `IS [NOT] NULL`, never a
    NULL-bound `= $N` — SQL's `x = NULL` is always UNKNOWN, silently matching
    zero rows."""

    def test_eq_none_renders_is_null(self):
        params: list = []
        sql = (AccountTable.name == None).render_sql(params)  # noqa: E711
        assert sql == "accounts.name IS NULL"
        assert params == []

    def test_ne_none_renders_is_not_null(self):
        params: list = []
        sql = (AccountTable.name != None).render_sql(params)  # noqa: E711
        assert sql == "accounts.name IS NOT NULL"
        assert params == []

    def test_eq_none_via_runtime_variable(self):
        """The real-world trap: a variable that is None at runtime (invisible
        to a linter's E711)."""
        value = None
        params: list = []
        sql = (AccountTable.email == value).render_sql(params)
        assert sql == "accounts.email IS NULL"
        assert params == []

    def test_non_none_value_still_parameterised(self):
        """Guard against over-rewriting: a real value still binds a param."""
        params: list = []
        sql = (AccountTable.name == "Fred").render_sql(params)
        assert sql == "accounts.name = $1"
        assert params == ["Fred"]

    def test_none_in_compound_predicate(self):
        params: list = []
        pred = (AccountTable.name == None) & (AccountTable.id > 5)  # noqa: E711
        sql = pred.render_sql(params)
        assert sql == "(accounts.name IS NULL) AND (accounts.id > $1)"
        assert params == [5]

    def test_none_on_left_with_value_not_rewritten(self):
        """B6 edge: only a renderable-left / None-right pair is the
        `col IS NULL` idiom (what the comparison overloads produce, including
        the reflected `None == col`).  A literal None on the LEFT — reachable
        only via an explicit op()/Predicate — must NOT misattribute the
        right-hand value as the null-tested column; it stays an honest (if
        useless) literal compare."""
        from cygnet.predicate import Predicate

        params: list = []
        sql = Predicate(None, "=", 5).render_sql(params)
        assert sql == "$1 = $2"
        assert params == [None, 5]


def test_nested_operands_keep_the_expression_tree():
    import cygnet

    a, b, c = AccountTable.id, LogTable.id, LogTable.account_id
    params = []
    assert ((a + 1) * 2).render_sql(params) == "(accounts.id + $1) * $2"
    assert params == [1, 2]
    sql = (a - (b - c)).render_sql([])
    assert sql == "accounts.id - (log_entries.id - log_entries.account_id)"
    assert cygnet.is_null(a == 1).render_sql([]) == "(accounts.id = $1) IS NULL"
    assert (
        cygnet.is_null(~(a == 1)).render_sql([]) == "(NOT (accounts.id = $1)) IS NULL"
    )
    assert (
        cygnet.ops(cygnet.is_null(a), "IS TRUE").render_sql([])
        == "(accounts.id IS NULL) IS TRUE"
    )
    null_value, false_value = None, False
    assert ((a == 1) == null_value).render_sql([]) == "(accounts.id = $1) IS NULL"
    assert ((a == 1) == false_value).render_sql([]) == "(accounts.id = $1) = $2"
