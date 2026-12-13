# test_windows.py — Tests for window functions: FunctionCall.OVER(...) and
# the curated window-function aliases in cygnet.functions.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
import cygnet.functions as f
from cygnet.annotations import DBKey
from cygnet.expression import WindowSpec


@dataclasses.dataclass
class Employee:
    id: Annotated[int, DBKey]
    name: str
    dept: str
    salary: int


EmployeeTable = cygnet.Table(Employee)


class TestWindowSQL:
    def test_row_number_over_partition_and_order(self):
        params: list = []
        expr = f.row_number().OVER(
            partition_by=[EmployeeTable.dept],
            order_by=[(EmployeeTable.salary, "DESC")],
        )
        sql = expr.render_sql(params)
        assert sql == (
            "row_number() OVER (PARTITION BY employees.dept "
            "ORDER BY employees.salary DESC)"
        )
        assert params == []

    def test_order_by_default_is_asc(self):
        """Bare order_by entries default to ASC."""
        params: list = []
        expr = f.rank().OVER(order_by=[EmployeeTable.salary])
        sql = expr.render_sql(params)
        assert sql == "rank() OVER (ORDER BY employees.salary ASC)"

    def test_literal_order_key_keeps_explicit_desc(self):
        """#70.1: OVER(order_by=[(lit(...), "DESC")]) must render the DESC."""
        expr = f.row_number().OVER(order_by=[(cygnet.lit("a"), "DESC")])
        assert expr.render_sql([]) == "row_number() OVER (ORDER BY a DESC)"

    def test_literal_order_key_default_has_no_suffix(self):
        """#70.1: a bare Literal key gets no implicit ASC appended."""
        expr = f.row_number().OVER(order_by=[cygnet.lit("a DESC")])
        assert expr.render_sql([]) == "row_number() OVER (ORDER BY a DESC)"

    def test_partition_only(self):
        params: list = []
        expr = f.count().OVER(partition_by=[EmployeeTable.dept])
        sql = expr.render_sql(params)
        assert sql == "count(*) OVER (PARTITION BY employees.dept)"

    def test_empty_over(self):
        """`func() OVER ()` — running window across all rows."""
        params: list = []
        expr = f.sum(EmployeeTable.salary).OVER()
        sql = expr.render_sql(params)
        assert sql == "sum(employees.salary) OVER ()"

    def test_lag_with_args(self):
        """LAG takes its column and offset; both are part of the function call,
        not the OVER clause."""
        params: list = []
        expr = f.lag(EmployeeTable.salary, 1).OVER(
            partition_by=[EmployeeTable.dept],
            order_by=[EmployeeTable.id],
        )
        sql = expr.render_sql(params)
        assert sql == (
            "lag(employees.salary, $1) OVER (PARTITION BY employees.dept "
            "ORDER BY employees.id ASC)"
        )
        assert params == [1]

    def test_frame_string(self):
        """A raw frame string is appended verbatim after PARTITION/ORDER."""
        params: list = []
        expr = f.sum(EmployeeTable.salary).OVER(
            order_by=[EmployeeTable.id],
            frame="ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
        )
        sql = expr.render_sql(params)
        expected_tail = (
            "ORDER BY employees.id ASC "
            "ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)"
        )
        assert sql.endswith(expected_tail)

    def test_window_in_select_list(self):
        """A WindowExpression slots into SELECT's columns alongside ColumnProxies."""
        from tests.conftest import FakeDB

        db = FakeDB(rows=[])

        async def _run():
            await cygnet.SELECT(
                db,
                EmployeeTable.name,
                f.row_number().OVER(
                    partition_by=[EmployeeTable.dept],
                    order_by=[(EmployeeTable.salary, "DESC")],
                ),
            ).FROM(EmployeeTable)

        import asyncio

        asyncio.run(_run())
        assert (
            "row_number() OVER (PARTITION BY employees.dept "
            "ORDER BY employees.salary DESC)" in db.last_sql
        )

    def test_window_compares_for_filtering(self):
        """A window expression supports comparisons → Predicate, so it can
        sit on the LHS of WHERE or HAVING.  PG won't let you reference a
        window in the same query's WHERE, but the AST composition still
        needs to work for nested subqueries."""
        params: list = []
        win = f.rank().OVER(order_by=[EmployeeTable.salary])
        pred = win <= 3
        sql = pred.render_sql(params)
        assert sql == "rank() OVER (ORDER BY employees.salary ASC) <= $1"
        assert params == [3]

    def test_aggregate_used_as_window(self):
        """Plain aggregates work as windows — sum() over partition."""
        params: list = []
        expr = f.sum(EmployeeTable.salary).OVER(
            partition_by=[EmployeeTable.dept],
        )
        sql = expr.render_sql(params)
        assert sql == "sum(employees.salary) OVER (PARTITION BY employees.dept)"

    def test_multiple_order_columns_with_mixed_directions(self):
        params: list = []
        expr = f.dense_rank().OVER(
            partition_by=[EmployeeTable.dept],
            order_by=[
                (EmployeeTable.salary, "DESC"),
                EmployeeTable.id,  # default ASC
            ],
        )
        sql = expr.render_sql(params)
        assert "ORDER BY employees.salary DESC, employees.id ASC" in sql


class TestWindowLogicalConnectives:
    """#73.2: WindowExpression carries its own &, | and ~ (they are not
    inherited from FunctionCall), so each needs a render pin."""

    def test_and_or_invert(self):
        w = f.rank().OVER(order_by=[EmployeeTable.salary])
        over = "rank() OVER (ORDER BY employees.salary ASC)"
        params: list = []
        sql = (w & (EmployeeTable.id == 1)).render_sql(params)
        assert sql == f"({over}) AND (employees.id = $1)"
        assert params == [1]
        params = []
        sql = (w | (EmployeeTable.id == 1)).render_sql(params)
        assert sql == f"({over}) OR (employees.id = $1)"
        assert params == [1]
        params = []
        assert (~w).render_sql(params) == f"NOT ({over})"
        assert params == []


class TestOverDirectionWhitelist:
    """#90: OVER(order_by=[(expr, dir)]) interpolates dir into SQL, so only the
    PostgreSQL sort-direction grammar may get through."""

    def test_injection_attempt_rejected(self):
        with pytest.raises(ValueError, match="direction"):
            f.row_number().OVER(
                order_by=[(EmployeeTable.salary, "ASC; DROP TABLE emp; --")]
            )

    @pytest.mark.parametrize("bad", [5, None, b"DESC", ("DESC",)])
    def test_non_str_direction_rejected(self, bad):
        with pytest.raises(TypeError, match="direction"):
            f.row_number().OVER(order_by=[(EmployeeTable.salary, bad)])

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            "DESCENDING",
            "NULLS FIRST",
            "NULLS LAST",
            "ASC NULLS",
            "DESC NULLS MIDDLE",
            "ASC ASC",
            "USING <",
            "DESC NULLS FIRST LAST",
            "de\N{LATIN SMALL LETTER LONG S}c",
            "asc\xa0nulls first",
        ],
    )
    def test_off_grammar_direction_rejected(self, bad):
        with pytest.raises(ValueError, match="direction"):
            f.row_number().OVER(order_by=[(EmployeeTable.salary, bad)])

    @pytest.mark.parametrize(
        ("given", "rendered"),
        [
            ("asc", "ASC"),
            (" Desc ", "DESC"),
            ("desc  nulls\tfirst", "DESC NULLS FIRST"),
            ("ASC NULLS LAST", "ASC NULLS LAST"),
            ("asc nulls first", "ASC NULLS FIRST"),
            ("DESC\nNULLS LAST", "DESC NULLS LAST"),
        ],
    )
    def test_valid_direction_rendered_canonically(self, given, rendered):
        expr = f.row_number().OVER(order_by=[(EmployeeTable.salary, given)])
        assert expr.render_sql([]) == (
            f"row_number() OVER (ORDER BY employees.salary {rendered})"
        )

    def test_str_subclass_renders_plain_canonical_text(self):
        class Shifty(str):
            def upper(self):
                return "DESC; DROP TABLE emp"

        expr = f.row_number().OVER(order_by=[(EmployeeTable.salary, Shifty("desc"))])
        assert expr.render_sql([]) == (
            "row_number() OVER (ORDER BY employees.salary DESC)"
        )

    def test_lowercase_asc_on_literal_still_skips_implicit_suffix(self):
        # Canonicalising "asc" to "ASC" keeps the Literal opt-out (#70.1)
        # working for case variants.
        expr = f.row_number().OVER(order_by=[(cygnet.lit("a DESC"), "asc")])
        assert expr.render_sql([]) == "row_number() OVER (ORDER BY a DESC)"

    def test_literal_with_nulls_clause_gets_suffix(self):
        expr = f.row_number().OVER(order_by=[(cygnet.lit("a"), "ASC NULLS FIRST")])
        assert expr.render_sql([]) == ("row_number() OVER (ORDER BY a ASC NULLS FIRST)")


class TestWindowSpecValidation:
    """#114.b: WindowSpec is a frozen dataclass that can be built directly,
    bypassing OVER()'s normalisation; it re-checks the interpolated
    direction itself."""

    @pytest.mark.parametrize(
        "direction", ["ASC", "DESC", "ASC NULLS FIRST", "DESC NULLS LAST"]
    )
    def test_canonical_direction_accepted(self, direction):
        spec = WindowSpec(
            partition_by=(), order_by=((EmployeeTable.salary, direction),), frame=None
        )
        assert spec.render_sql([]) == f"OVER (ORDER BY employees.salary {direction})"

    @pytest.mark.parametrize(
        "bad", ["asc", "DESC  NULLS LAST", "DESC; DROP TABLE emp", "", "NULLS FIRST"]
    )
    def test_non_canonical_direction_rejected(self, bad):
        with pytest.raises(ValueError, match="direction"):
            WindowSpec(
                partition_by=(), order_by=((EmployeeTable.salary, bad),), frame=None
            )

    @pytest.mark.parametrize("bad", [None, 1, b"ASC"])
    def test_non_str_direction_rejected(self, bad):
        with pytest.raises(TypeError, match="direction"):
            WindowSpec(
                partition_by=(), order_by=((EmployeeTable.salary, bad),), frame=None
            )

    def test_str_subclass_direction_rejected(self):
        class Shifty(str):
            def __format__(self, spec):
                return "ASC; DROP TABLE emp"

        with pytest.raises(TypeError, match="direction"):
            WindowSpec(
                partition_by=(),
                order_by=((EmployeeTable.salary, Shifty("ASC")),),
                frame=None,
            )

    def test_foreign_direction_flag_does_not_opt_out(self):
        """#114.c: only a genuine Literal skips the implicit ASC."""

        class Foreign:
            _renders_own_direction = True

            def render_sql(self, params):
                return "x"

        expr = f.row_number().OVER(order_by=[Foreign()])
        assert expr.render_sql([]) == "row_number() OVER (ORDER BY x ASC)"
