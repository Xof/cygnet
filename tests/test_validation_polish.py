# test_validation_polish.py — #113: call-time validation and error-message
# polish left over from the #90-#99 grind (RETURNING, is_null wording,
# OVER order_by tuple shape, ordinal hint pinning, __cygnet_table__ type).

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import DBKey
from tests.conftest import AccountTable, FakeDB

_ORDINAL_HINT = "cygnet.lit('1')"


def _select() -> cygnet.builders.SelectBuilder:
    # Explicit columns: GROUP_BY refuses SELECT(db) with no column list.
    return cygnet.SELECT(FakeDB(), AccountTable.id).FROM(AccountTable)


class TestReturningCallTimeCheck:
    # 113.a: InsertBuilder has no RETURNING (cygnet adds it itself), so only
    # Update and Delete take caller-supplied columns.
    def test_update_returning_plain_value_raises_at_call(self):
        with pytest.raises(TypeError, match="RETURNING expects SQL expressions"):
            cygnet.UPDATE(FakeDB()).SET(AccountTable, name="x").RETURNING(1)

    def test_delete_returning_plain_value_raises_at_call(self):
        with pytest.raises(TypeError, match="RETURNING expects SQL expressions"):
            cygnet.DELETE(FakeDB()).FROM(AccountTable).RETURNING("id")

    def test_returning_renderable_still_accepted(self):
        cygnet.DELETE(FakeDB()).FROM(AccountTable).RETURNING(AccountTable.id)
        cygnet.UPDATE(FakeDB()).SET(AccountTable, name="x").RETURNING(AccountTable.id)


class TestIsNullMessage:
    # 113.b: the refusal is deliberately portable (stricter than psycopg),
    # so the message must not claim PostgreSQL itself always rejects it.
    def test_message_says_type_inference_may_fail(self):
        with pytest.raises(TypeError) as ei:
            cygnet.is_null(1)
        msg = str(ei.value)
        assert "may be unable to infer" in msg
        assert "known in Python" in msg
        assert "rejects" not in msg


class TestOverOrderByTupleShape:
    # 113.c
    @pytest.mark.parametrize(
        "entry", [(AccountTable.id,), (AccountTable.id, "ASC", "extra")]
    )
    def test_wrong_length_tuple_raises_cygnet_error(self, entry):
        with pytest.raises(TypeError, match=r"\(expr, \"ASC\|DESC"):
            cygnet.fn("row_number")().OVER(order_by=[entry])


class TestOrdinalHint:
    # 113.d: PG reads an integer constant as a column position only in
    # ORDER BY / GROUP BY / DISTINCT ON / window clauses, so only there is
    # the lit('1') hint useful.
    @pytest.mark.parametrize(
        "call",
        [
            lambda: _select().ORDER_BY(1),
            lambda: _select().GROUP_BY(1),
            lambda: _select().DISTINCT_ON(1),
            lambda: cygnet.fn("row_number")().OVER(partition_by=[1]),
            lambda: cygnet.fn("row_number")().OVER(order_by=[1]),
            lambda: cygnet.fn("row_number")().OVER(order_by=[(1, "ASC")]),
        ],
        ids=[
            "ORDER_BY",
            "GROUP_BY",
            "DISTINCT_ON",
            "OVER-partition",
            "OVER-order",
            "OVER-order-tuple",
        ],
    )
    def test_hint_present(self, call):
        with pytest.raises(TypeError, match="expects SQL expressions") as ei:
            call()
        assert _ORDINAL_HINT in str(ei.value)

    @pytest.mark.parametrize(
        "call",
        [
            lambda: _select().WHERE(1),
            lambda: cygnet.SELECT(FakeDB(), 1),
            lambda: _select().GROUP_BY(AccountTable.id).HAVING(1),
            lambda: cygnet.DELETE(FakeDB()).FROM(AccountTable).RETURNING(1),
            lambda: cygnet.UPDATE(FakeDB()).SET(AccountTable, name="x").RETURNING(1),
        ],
        ids=["WHERE", "SELECT", "HAVING", "RETURNING-delete", "RETURNING-update"],
    )
    def test_hint_absent(self, call):
        with pytest.raises(TypeError, match="expects SQL expressions") as ei:
            call()
        assert _ORDINAL_HINT not in str(ei.value)


class TestTableOverrideType:
    # 113.e: a class attribute set by hand bypasses @cygnet.table's check.
    @pytest.mark.parametrize("value", [42, b"t", ["t"]])
    def test_non_str_override_raises_cygnet_error(self, value):
        @dataclasses.dataclass
        class T113:
            id: Annotated[int, DBKey]

        T113.__cygnet_table__ = value  # type: ignore[attr-defined]
        with pytest.raises(TypeError, match=r"T113\.__cygnet_table__ must be a str"):
            cygnet.Table(T113)
