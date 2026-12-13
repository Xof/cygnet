# test_set_op_contexts.py — Real-PG coverage for set-operation chains used as a
# CTE body, an IN subquery, a LATERAL subquery and an INSERT…SELECT source
# (unit counterpart: tests/test_set_op_contexts.py).  The data is chosen so
# that the wrong grouping of a mixed UNION / INTERSECT chain returns a visibly
# different set, which is what proves the precedence wrap (#60) survives each
# embedding rather than only that PG accepts the SQL.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
@cygnet.table("so_acc")
class SAcc:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
@cygnet.table("so_ev")
class SEv:
    id: Annotated[int, DBKey]
    acc_id: int
    body: str


@dataclasses.dataclass
@cygnet.table("so_dst")
class SDst:
    id: Annotated[int | None, DBKey]
    acc_id: int


Acc = cygnet.Table(SAcc)
Ev = cygnet.Table(SEv)
Dst = cygnet.Table(SDst)


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute("CREATE TEMP TABLE so_acc (id INTEGER PRIMARY KEY, name TEXT)")
    await conn.execute(
        "CREATE TEMP TABLE so_ev (id INTEGER PRIMARY KEY, acc_id INTEGER, body TEXT)"
    )
    await conn.execute(
        "CREATE TEMP TABLE so_dst (id SERIAL PRIMARY KEY, acc_id INTEGER NOT NULL)"
    )
    yield PsycopgDB(conn)


@pytest.fixture
async def seeded(db):
    """acc ids 1..5; events point at accounts 2, 4, 4 and the dangling 9."""
    await db.execute("TRUNCATE so_acc, so_ev, so_dst RESTART IDENTITY", [])
    for i in range(1, 6):
        await db.execute("INSERT INTO so_acc VALUES ($1, $2)", [i, f"n{i}"])
    for ev_id, acc_id in ((1, 2), (2, 4), (3, 4), (4, 9)):
        await db.execute(
            "INSERT INTO so_ev VALUES ($1, $2, $3)", [ev_id, acc_id, f"e{ev_id}"]
        )
    return db


def _low_accounts(db, upto=2):
    return cygnet.SELECT(db, Acc.id).FROM(Acc).WHERE(Acc.id <= upto)


def _late_event_accounts(db):
    return cygnet.SELECT(db, Ev.acc_id).FROM(Ev).WHERE(Ev.id >= 3)


def _mixed_chain(db):
    # (accounts UNION event-accounts) INTERSECT accounts<5, i.e. {1,2,3,4}.
    # Grouped the other way, a UNION (b INTERSECT c), it would also contain 5.
    all_acc = cygnet.SELECT(db, Acc.id).FROM(Acc)
    ev_acc = cygnet.SELECT(db, Ev.acc_id).FROM(Ev)
    under_five = cygnet.SELECT(db, Acc.id).FROM(Acc).WHERE(Acc.id < 5)
    return all_acc.UNION(ev_acc).INTERSECT(under_five)


class TestInCTE:
    async def test_union_body_feeds_outer_query(self, seeded):
        ids = cygnet.cte(
            "ids", _low_accounts(seeded).UNION(_late_event_accounts(seeded))
        )
        rows = await (
            cygnet.SELECT(seeded, ids.id)
            .WITH(ids)
            .FROM(ids)
            .WHERE(ids.id != 2)
            .ORDER_BY(ids.id)
        )
        assert rows == [(1,), (4,), (9,)]

    async def test_mixed_precedence_body_is_grouped_left_to_right(self, seeded):
        ids = cygnet.cte("ids", _mixed_chain(seeded))
        rows = await cygnet.SELECT(seeded, ids.id).WITH(ids).FROM(ids).ORDER_BY(ids.id)
        assert rows == [(1,), (2,), (3,), (4,)]

    async def test_compound_order_by_limit_inside_body(self, seeded):
        body = (
            _low_accounts(seeded)
            .UNION_ALL(_late_event_accounts(seeded))
            .ORDER_BY(Acc.id, DESC=True)
            .LIMIT(3)
        )
        ids = cygnet.cte("ids", body)
        rows = await cygnet.SELECT(seeded, ids.id).WITH(ids).FROM(ids)
        # {1,2} UNION ALL {4,9}: the compound ORDER BY/LIMIT keeps the top three of
        # all four rows, which only holds if it binds to the whole chain.
        assert sorted(rows) == [(2,), (4,), (9,)]

    async def test_columns_rename_two_column_set_op(self, seeded):
        left = cygnet.SELECT(seeded, Acc.id, Acc.name).FROM(Acc).WHERE(Acc.id == 1)
        right = cygnet.SELECT(seeded, Ev.acc_id, Ev.body).FROM(Ev).WHERE(Ev.id == 1)
        c = cygnet.cte("kv", left.UNION(right), columns=["k", "v"])
        rows = await cygnet.SELECT(seeded, c.k, c.v).WITH(c).FROM(c).ORDER_BY(c.k)
        assert rows == [(1, "n1"), (2, "e1")]


class TestInSubquery:
    async def test_in_set_op(self, seeded):
        subq = _low_accounts(seeded).UNION(_late_event_accounts(seeded))
        rows = await (
            cygnet.SELECT(seeded, Acc.name)
            .FROM(Acc)
            .WHERE(cygnet.op(Acc.id, "IN", subq))
            .ORDER_BY(Acc.id)
        )
        assert rows == [("n1",), ("n2",), ("n4",)]

    async def test_not_in_mixed_precedence(self, seeded):
        rows = await (
            cygnet.SELECT(seeded, Acc.name)
            .FROM(Acc)
            .WHERE(cygnet.op(Acc.id, "NOT IN", _mixed_chain(seeded)))
        )
        assert rows == [("n5",)]

    async def test_outer_param_after_set_op_subquery(self, seeded):
        subq = _low_accounts(seeded).UNION(_late_event_accounts(seeded))
        rows = await (
            cygnet.SELECT(seeded, Acc.name)
            .FROM(Acc)
            .WHERE(cygnet.op(Acc.id, "IN", subq))
            .WHERE(Acc.name != "n1")
            .ORDER_BY(Acc.id)
        )
        assert rows == [("n2",), ("n4",)]


class TestInLateral:
    async def test_correlated_union_all_with_compound_order_and_limit(self, seeded):
        # Per account: events of the account plus events of the next account,
        # newest two.  Both operands correlate to the outer row.
        own = cygnet.SELECT(seeded, Ev.id).FROM(Ev).WHERE(Ev.acc_id == Acc.id)
        nxt = cygnet.SELECT(seeded, Ev.id).FROM(Ev).WHERE(Ev.acc_id == Acc.id + 1)
        lat = cygnet.lateral(
            "recent", own.UNION_ALL(nxt).ORDER_BY(Ev.id, DESC=True).LIMIT(2)
        )
        rows = await (
            cygnet.SELECT(seeded, Acc.id, lat.id)
            .FROM(Acc)
            .JOIN_LATERAL(lat)
            .ORDER_BY(Acc.id, lat.id, DESC=False)
        )
        assert sorted(rows) == [(1, 1), (2, 1), (3, 2), (3, 3), (4, 2), (4, 3)]

    async def test_left_join_lateral_keeps_accounts_without_rows(self, seeded):
        own = cygnet.SELECT(seeded, Ev.id).FROM(Ev).WHERE(Ev.acc_id == Acc.id)
        nxt = cygnet.SELECT(seeded, Ev.id).FROM(Ev).WHERE(Ev.acc_id == Acc.id + 1)
        lat = cygnet.lateral("recent", own.UNION(nxt))
        rows = await (
            cygnet.SELECT(seeded, Acc.id, lat.id)
            .FROM(Acc)
            .LEFT_JOIN_LATERAL(lat)
            .WHERE(Acc.id == 5)
        )
        assert rows == [(5, None)]


class TestAsInsertSource:
    async def _stored(self, db):
        rows = await db.execute("SELECT acc_id FROM so_dst ORDER BY acc_id", [])
        return [r[0] for r in rows]

    async def test_union_source_inserts_distinct_rows(self, seeded):
        src = _low_accounts(seeded).UNION(_late_event_accounts(seeded))
        pks = await cygnet.INSERT(seeded).INTO(Dst).SELECT(src, columns=["acc_id"])
        assert len(pks) == 4
        assert await self._stored(seeded) == [1, 2, 4, 9]

    async def test_mixed_precedence_source(self, seeded):
        pks = await (
            cygnet.INSERT(seeded)
            .INTO(Dst)
            .SELECT(_mixed_chain(seeded), columns=["acc_id"])
        )
        assert len(pks) == 4
        assert await self._stored(seeded) == [1, 2, 3, 4]
