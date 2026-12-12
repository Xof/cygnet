# test_mapping.py — Tests for row-to-object mapping in the executor.
#
# Verifies that raw database rows (tuples) are correctly hydrated into
# dataclass instances, including JOIN result decomposition (tuple-of-objects),
# LEFT JOIN NULL handling (None for unmatched right side), and columnar
# (explicit column) queries that return plain tuples.

from __future__ import annotations

import dataclasses
from typing import Annotated

import cygnet
from cygnet.annotations import DBKey
from tests.conftest import Account, AccountTable, FakeDB, LogEntry, LogTable


class TestRowMapping:
    async def test_maps_to_dataclass(self):
        db = FakeDB(rows=[(1, "Fred", "fred@example.com")])
        results = await cygnet.SELECT(db).FROM(AccountTable)
        assert len(results) == 1
        acc = results[0]
        assert isinstance(acc, Account)
        assert acc.id == 1
        assert acc.name == "Fred"
        assert acc.email == "fred@example.com"

    async def test_maps_multiple_rows(self):
        db = FakeDB(
            rows=[
                (1, "Fred", "fred@example.com"),
                (2, "Wilma", "wilma@example.com"),
            ]
        )
        results = await cygnet.SELECT(db).FROM(AccountTable)
        assert len(results) == 2
        assert results[1].name == "Wilma"

    async def test_empty_result(self):
        db = FakeDB(rows=[])
        results = await cygnet.SELECT(db).FROM(AccountTable)
        assert results == []

    async def test_inner_join_maps_to_tuples(self):
        db = FakeDB(rows=[(1, "Fred", "fred@example.com", 10, 1, "hello")])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert len(results) == 1
        acc, log = results[0]
        assert isinstance(acc, Account)
        assert isinstance(log, LogEntry)
        assert log.message == "hello"

    async def test_left_join_none_on_no_match(self):
        db = FakeDB(rows=[(1, "Fred", "fred@example.com", None, None, None)])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        acc, log = results[0]
        assert isinstance(acc, Account)
        assert log is None

    async def test_columnar_returns_tuples(self):
        db = FakeDB(rows=[(1, "Fred"), (2, "Wilma")])
        results = await cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(
            AccountTable
        )
        assert results == [(1, "Fred"), (2, "Wilma")]

    async def test_left_join_partial_null(self):
        """A LEFT JOIN row where some (not all) right-side columns are NULL
        should still produce an object, not None."""
        # LogEntry has 3 fields: id, account_id, message
        # Only message is NULL here — the row matched, it's not a miss.
        db = FakeDB(rows=[(1, "Fred", "fred@example.com", 10, 1, None)])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        acc, log = results[0]
        assert isinstance(acc, Account)
        assert isinstance(log, LogEntry)
        assert log.id == 10
        assert log.message is None

    async def test_right_join_none_on_left_miss(self):
        """S19: RIGHT JOIN with a left-side miss yields (None, right_obj).

        Left-side miss-detection mirrors the LEFT JOIN logic: when the
        FROM-table's PK is NULL in the result row, that signals the
        RIGHT JOIN preserved a row without an A-side match.
        """
        # FROM Account (3 fields) RIGHT JOIN Log (3 fields).
        # Left PK (Account.id) is NULL → left should map to None.
        db = FakeDB(rows=[(None, None, None, 10, 99, "stray")])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .RIGHT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        acc, log = results[0]
        assert acc is None
        assert isinstance(log, LogEntry)
        assert log.message == "stray"

    async def test_right_join_both_sides_present(self):
        """Sanity: a real match in RIGHT JOIN populates both sides."""
        db = FakeDB(rows=[(1, "Fred", "fred@example.com", 10, 1, "hello")])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .RIGHT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        acc, log = results[0]
        assert isinstance(acc, Account)
        assert isinstance(log, LogEntry)

    async def test_full_join_either_side_can_be_none(self):
        """S19: FULL JOIN — left, right, or both populated (never neither
        in the same row).  Three rows cover the three populated-shape
        cases.
        """
        db = FakeDB(
            rows=[
                # Both matched.
                (1, "Fred", "fred@example.com", 10, 1, "hello"),
                # Only left (no matching log).
                (2, "Wilma", "wilma@example.com", None, None, None),
                # Only right (no matching account).
                (None, None, None, 11, 99, "orphan"),
            ]
        )
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .FULL_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        # Row 0: both objects.
        assert isinstance(results[0][0], Account)
        assert isinstance(results[0][1], LogEntry)
        # Row 1: account, no log.
        assert isinstance(results[1][0], Account)
        assert results[1][1] is None
        # Row 2: no account, log only.
        assert results[2][0] is None
        assert isinstance(results[2][1], LogEntry)

    async def test_left_join_miss_uses_pk_column(self):
        """LEFT JOIN miss-detection looks at the right-side PK, not all-NULL.

        Constructing a row where the PK is NULL but other columns are not
        proves the implementation checks the PK slot specifically — under
        the old all-columns-NULL rule, this row would be misclassified as
        a real match (because not all values are None) and yield a LogEntry
        with id=None.  PG never returns NULL for a non-null PK column from a
        matched row, so PK=None is the unambiguous miss signal.
        """
        db = FakeDB(rows=[(1, "Fred", "fred@example.com", None, 99, "stray")])
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        acc, log = results[0]
        assert isinstance(acc, Account)
        assert log is None

    async def test_multi_join_mapping(self):
        """Multiple JOINs: each right-side table maps to its own object."""
        db = FakeDB(
            rows=[(1, "Fred", "fred@example.com", 10, 1, "hello", 20, 1, "world")]
        )
        results = await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert len(results) == 1
        acc, log1, log2 = results[0]
        assert isinstance(acc, Account)
        assert isinstance(log1, LogEntry)
        assert isinstance(log2, LogEntry)
        assert log1.message == "hello"
        assert log2.message == "world"


# --- #57: a RIGHT/FULL join nulls every source to its left -----------------
#
# Three-table chains.  PG associates joins left to right, so a RIGHT or FULL
# join at position k can NULL-extend the FROM table and every join before k,
# including INNER ones.  Each row below is shaped like what PG returns for
# that chain; columns are (ra.id, ra.v, rb.id, rb.a_id, rc.id, rc.b_id).


@dataclasses.dataclass
@cygnet.table("ra")
class RA:
    id: Annotated[int, DBKey]
    v: int


@dataclasses.dataclass
@cygnet.table("rb")
class RB:
    id: Annotated[int, DBKey]
    a_id: int


@dataclasses.dataclass
@cygnet.table("rc")
class RC:
    id: Annotated[int, DBKey]
    b_id: int


TA = cygnet.Table(RA)
TB = cygnet.Table(RB)
TC = cygnet.Table(RC)


class TestOuterJoinNullabilityChains:
    async def test_inner_then_right_nulls_inner_joined_table(self):
        db = FakeDB(rows=[(None, None, None, None, 1, 999)])
        results = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .JOIN(TB, ON=TB.a_id == TA.id)
            .RIGHT_JOIN(TC, ON=TC.b_id == TB.id)
        )
        a, b, c = results[0]
        assert a is None
        assert b is None
        assert c == RC(id=1, b_id=999)

    async def test_inner_then_full_nulls_inner_joined_table(self):
        db = FakeDB(
            rows=[
                (None, None, None, None, 1, 999),
                (1, 10, 1, 1, None, None),
            ]
        )
        results = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .JOIN(TB, ON=TB.a_id == TA.id)
            .FULL_JOIN(TC, ON=TC.b_id == TB.id)
        )
        assert results[0] == (None, None, RC(id=1, b_id=999))
        assert results[1] == (RA(id=1, v=10), RB(id=1, a_id=1), None)

    async def test_right_then_left_keeps_middle_table_required(self):
        # rb is preserved by its own RIGHT join and nothing later can NULL
        # it, so a NULL-PK chunk there is hydrated, not turned into None.
        db = FakeDB(rows=[(None, None, None, 7, None, None)])
        results = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .RIGHT_JOIN(TB, ON=TB.a_id == TA.id)
            .LEFT_JOIN(TC, ON=TC.b_id == TB.id)
        )
        a, b, c = results[0]
        assert a is None
        assert b == RB(id=None, a_id=7)  # type: ignore[arg-type]
        assert c is None

    async def test_full_then_inner_only_earlier_tables_can_miss(self):
        # rc is INNER-joined after the FULL join: it is not marked nullable,
        # so an all-NULL rc chunk still hydrates (the over-approximation runs
        # one way only: earlier sources, never later ones).
        db = FakeDB(
            rows=[
                (None, None, 1, 1, 1, 1),
                (1, 10, None, None, None, None),
            ]
        )
        results = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .FULL_JOIN(TB, ON=TB.a_id == TA.id)
            .JOIN(TC, ON=TC.b_id == TB.id)
        )
        assert results[0] == (None, RB(id=1, a_id=1), RC(id=1, b_id=1))
        assert results[1] == (
            RA(id=1, v=10),
            None,
            RC(id=None, b_id=None),  # type: ignore[arg-type]
        )

    async def test_left_then_right_unchanged(self):
        db = FakeDB(rows=[(None, None, None, None, 1, 999)])
        results = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .LEFT_JOIN(TB, ON=TB.a_id == TA.id)
            .RIGHT_JOIN(TC, ON=TC.b_id == TB.id)
        )
        assert results[0] == (None, None, RC(id=1, b_id=999))
