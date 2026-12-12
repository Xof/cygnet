# test_operand_grouping.py — Compound operands keep their Python grouping (#55).
#
# PostgreSQL applies its own operator precedence to whatever text Cygnet
# emits, so a nested Predicate / PrefixOp / SuffixOp / EXISTS rendered bare
# as an operand silently regroups (`(a + 1) * 2` became `a + 1 * 2`).  These
# tests pin the rule: compound children are parenthesised wherever they are
# operands; atomic children (columns, function calls, bound parameters) and
# the self-parenthesising nodes (SelectBuilder, RowValue) and Literal text
# are emitted bare.

from __future__ import annotations

import cygnet
import cygnet.jsonb as jb
from tests.conftest import AccountTable, DocTable, FakeDB, LogTable


def _render(expr: object) -> tuple[str, list]:
    params: list = []
    return expr.render_sql(params), params  # type: ignore[attr-defined]


class TestArithmeticGrouping:
    def test_sum_times_constant(self):
        sql, params = _render((AccountTable.id + 1) * 2)
        assert sql == "(accounts.id + $1) * $2"
        assert params == [1, 2]

    def test_right_nested_subtraction(self):
        sql, params = _render(AccountTable.id - (LogTable.id - LogTable.account_id))
        assert sql == "accounts.id - (log_entries.id - log_entries.account_id)"
        assert params == []

    def test_sum_divided(self):
        sql, _ = _render((AccountTable.id + LogTable.id) / 2)
        assert sql == "(accounts.id + log_entries.id) / $1"

    def test_flat_operand_stays_bare(self):
        # A single-level comparison has only atomic operands: no parens.
        sql, _ = _render(AccountTable.id + 1)
        assert sql == "accounts.id + $1"

    def test_function_call_operand_stays_bare(self):
        sql, _ = _render(cygnet.fn("abs")(AccountTable.id) * 2)
        assert sql == "abs(accounts.id) * $1"


class TestOperatorHelperGrouping:
    def test_jsonb_delete_of_concat(self):
        sql, params = _render(jb.delete_key(jb.concat(DocTable.metadata, "{}"), "k"))
        assert sql == "(docs.metadata || $1) - $2"
        assert params == ["{}", "k"]

    def test_comparison_of_comparison(self):
        # Previously `accounts.id = $1 = $2`: a PostgreSQL syntax error.
        sql, params = _render((AccountTable.id == 1) == False)  # noqa: E712
        assert sql == "(accounts.id = $1) = $2"
        assert params == [1, False]

    def test_prefix_op_operand_is_wrapped(self):
        # NOT binds looser than =, so the NOT must be grouped explicitly.
        sql, _ = _render(cygnet.op(cygnet.op("NOT", AccountTable.id == 1), "=", True))
        assert sql == "(NOT (accounts.id = $1)) = $2"

    def test_exists_operand_is_wrapped(self):
        inner = cygnet.SELECT(FakeDB(), cygnet.lit("1")).FROM(LogTable)
        sql, _ = _render(cygnet.op(cygnet.exists(inner), "=", True))
        assert sql.startswith("(EXISTS (SELECT 1 FROM log_entries)) = $")


class TestNullRewriteGrouping:
    def test_compound_left_of_none_comparison(self):
        sql, params = _render((AccountTable.id == 1) == None)  # noqa: E711
        assert sql == "(accounts.id = $1) IS NULL"
        assert params == [1]

    def test_compound_left_of_not_none_comparison(self):
        sql, _ = _render((AccountTable.id + 1) != None)  # noqa: E711
        assert sql == "(accounts.id + $1) IS NOT NULL"

    def test_column_left_of_none_stays_bare(self):
        sql, _ = _render(AccountTable.email == None)  # noqa: E711
        assert sql == "accounts.email IS NULL"


class TestSuffixGrouping:
    def test_is_null_of_comparison(self):
        sql, _ = _render(cygnet.is_null(AccountTable.id == 1))
        assert sql == "(accounts.id = $1) IS NULL"

    def test_is_true_of_conjunction(self):
        pred = (AccountTable.id == 1) & (AccountTable.name == "x")
        sql, _ = _render(cygnet.ops(pred, "IS TRUE"))
        assert sql == "((accounts.id = $1) AND (accounts.name = $2)) IS TRUE"

    def test_is_null_of_column_stays_bare(self):
        sql, _ = _render(cygnet.is_null(AccountTable.email))
        assert sql == "accounts.email IS NULL"


class TestSelfParenthesisingOperandsNotWrapped:
    def test_in_subquery_is_not_double_wrapped(self):
        # Wrapping a SelectBuilder again would turn `IN (subquery)` into a
        # one-element IN list holding a scalar subquery.
        sub = cygnet.SELECT(FakeDB(), LogTable.account_id).FROM(LogTable)
        sql, _ = _render(cygnet.op(AccountTable.id, "IN", sub))
        assert sql == "accounts.id IN (SELECT log_entries.account_id FROM log_entries)"

    def test_row_value_is_not_double_wrapped(self):
        sql, _ = _render(cygnet.row(AccountTable.id, AccountTable.name) == None)  # noqa: E711
        assert sql == "(accounts.id, accounts.name) IS NULL"

    def test_in_list_is_not_double_wrapped(self):
        sql, _ = _render(cygnet.in_(AccountTable.id + 1, [1, 2]))
        assert sql == "(accounts.id + $1) IN ($2, $3)"

    def test_literal_is_never_wrapped(self):
        sql, _ = _render(cygnet.op(AccountTable.id, "=", cygnet.lit("ANY($1)")))
        assert sql == "accounts.id = ANY($1)"


class TestGroupingInStatements:
    async def test_update_set_rhs(self):
        db = FakeDB()
        await (
            cygnet.UPDATE(db)
            .SET(AccountTable, id=(AccountTable.id + 1) * 2)
            .WHERE(AccountTable.id == 1)
        )
        assert "SET id = (accounts.id + $1) * $2" in db.last_sql

    async def test_select_list_and_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, (AccountTable.id + 1) * 2)
            .FROM(AccountTable)
            .WHERE((AccountTable.id - 1) * 3 > 0)
        )
        assert db.last_sql == (
            "SELECT (accounts.id + $1) * $2 FROM accounts"
            " WHERE (((accounts.id - $3) * $4) > $5)"
        )
