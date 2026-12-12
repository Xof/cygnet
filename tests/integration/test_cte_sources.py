# test_cte_sources.py — Real-PG coverage for CTE / LATERAL table sources
# (#59, #68).  The FakeDB unit tests pin the emitted SQL; these check that PG
# accepts it and returns the rows the stamped column names promise: the
# column-alias list for fn() projections, renamed and mixed-case columns, a
# bare inner SELECT with a JOIN, hydration of bare SELECTs over pseudo-sources,
# WITH on UPDATE / DELETE, and recursive_cte(union=True) on cyclic data.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import Column, DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
@cygnet.table("cs_acc")
class CAcc:
    id: Annotated[int, DBKey]
    name: str
    user_name: Annotated[str, Column("uname")]


@dataclasses.dataclass
@cygnet.table("cs_ev")
class CEv:
    id: Annotated[int, DBKey]
    acc_id: int
    body: str


@dataclasses.dataclass
@cygnet.table("cs_edge")
class CEdge:
    id: Annotated[int, DBKey]
    src: int
    dst: int


@dataclasses.dataclass
@cygnet.table("cs_kl")
class CKl:
    id: Annotated[int, DBKey]
    klass: Annotated[str, Column("class")]


A = cygnet.Table(CAcc)
K = cygnet.Table(CKl)
E = cygnet.Table(CEv)
G = cygnet.Table(CEdge)


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute(
        "CREATE TEMP TABLE cs_acc (id SERIAL PRIMARY KEY, name TEXT NOT NULL, "
        "uname TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE cs_ev (id SERIAL PRIMARY KEY, acc_id INTEGER NOT NULL, "
        "body TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE cs_edge (id SERIAL PRIMARY KEY, src INTEGER NOT NULL, "
        "dst INTEGER NOT NULL)"
    )
    await conn.execute(
        'CREATE TEMP TABLE cs_kl (id SERIAL PRIMARY KEY, "class" TEXT NOT NULL)'
    )
    # A broken recursive query must fail the test, not hang the suite.
    await conn.execute("SET statement_timeout = '10s'")
    yield PsycopgDB(conn)


@pytest.fixture
async def seeded(db):
    """acc 1=Fred (two events), 2=Lonely (none); edges form the cycle 1->2->1."""
    await db.execute("TRUNCATE cs_acc, cs_ev, cs_edge, cs_kl RESTART IDENTITY", [])
    await cygnet.create(db, CKl(id=None, klass="first"))
    for name, uname in (("Fred", "fflint"), ("Lonely", "lone")):
        await cygnet.create(db, CAcc(id=None, name=name, user_name=uname))
    for body in ("first", "second"):
        await cygnet.create(db, CEv(id=None, acc_id=1, body=body))
    for src, dst in ((1, 2), (2, 1)):
        await cygnet.create(db, CEdge(id=None, src=src, dst=dst))
    return db


def _count(db: PsycopgDB, columns: list[str]) -> cygnet.CTE:
    inner = cygnet.SELECT(db, cygnet.fn("count")(A.id)).FROM(A)
    return cygnet.cte("cnt", inner, columns=columns)


class TestAliasList:
    async def test_fn_projection_with_columns(self, seeded):
        c = _count(seeded, ["total"])
        assert await cygnet.SELECT(seeded, c.total).WITH(c).FROM(c) == [(2,)]

    async def test_mixed_case_column(self, seeded):
        c = _count(seeded, ["Total"])
        assert await cygnet.SELECT(seeded, c.Total).WITH(c).FROM(c) == [(2,)]

    async def test_lateral_columns_rename(self, seeded):
        inner = (
            cygnet.SELECT(seeded, cygnet.fn("count")(E.id))
            .FROM(E)
            .WHERE(E.acc_id == A.id)
        )
        lat = cygnet.lateral("n_ev", inner, columns=["n"])
        rows = await (
            cygnet.SELECT(seeded, A.name, lat.n)
            .FROM(A)
            .LEFT_JOIN_LATERAL(lat)
            .ORDER_BY(A.id)
        )
        assert rows == [("Fred", 2), ("Lonely", 0)]


class TestInference:
    async def test_renamed_field_explicit_inner(self, seeded):
        c = cygnet.cte("rr", cygnet.SELECT(seeded, A.id, A.user_name).FROM(A))
        rows = await cygnet.SELECT(seeded, c.user_name).WITH(c).FROM(c).ORDER_BY(c.id)
        assert rows == [("fflint",), ("lone",)]

    async def test_renamed_field_bare_inner(self, seeded):
        c = cygnet.cte("rr", cygnet.SELECT(seeded).FROM(A))
        rows = await (
            cygnet.SELECT(seeded, c.id, c.user_name).WITH(c).FROM(c).ORDER_BY(c.id)
        )
        assert rows == [(1, "fflint"), (2, "lone")]

    async def test_keyword_column_name_infers_attr_name(self, seeded):
        c = cygnet.cte("kk", cygnet.SELECT(seeded).FROM(K))
        assert await cygnet.SELECT(seeded, c.klass).WITH(c).FROM(c) == [("first",)]
        [row] = await cygnet.SELECT(seeded).WITH(c).FROM(c)
        assert row.klass == "first"

    async def test_bare_inner_join_with_columns(self, seeded):
        inner = cygnet.SELECT(seeded).FROM(A).JOIN(E, ON=E.acc_id == A.id)
        c = cygnet.cte(
            "aj",
            inner,
            columns=["a_id", "a_name", "a_uname", "e_id", "acc_id", "body"],
        )
        rows = await (
            cygnet.SELECT(seeded, c.a_name, c.body).WITH(c).FROM(c).ORDER_BY(c.e_id)
        )
        assert rows == [("Fred", "first"), ("Fred", "second")]


class TestHydration:
    async def test_bare_select_from_cte(self, seeded):
        c = cygnet.cte("rr", cygnet.SELECT(seeded, A.id, A.name).FROM(A))
        rows = await cygnet.SELECT(seeded).WITH(c).FROM(c).ORDER_BY(c.id)
        assert [(r.id, r.name) for r in rows] == [(1, "Fred"), (2, "Lonely")]

    async def test_bare_select_join_lateral(self, seeded):
        inner = (
            cygnet.SELECT(seeded, E.body)
            .FROM(E)
            .WHERE(E.acc_id == A.id)
            .ORDER_BY(E.id, DESC=True)
            .LIMIT(1)
        )
        lat = cygnet.lateral("latest", inner)
        rows = await cygnet.SELECT(seeded).FROM(A).LEFT_JOIN_LATERAL(lat).ORDER_BY(A.id)
        (fred, fred_ev), (lonely, lonely_ev) = rows
        assert (fred.user_name, fred_ev.body) == ("fflint", "second")
        assert lonely.name == "Lonely"
        assert lonely_ev is None


class TestDmlWith:
    async def test_update_from_cte(self, seeded):
        src = cygnet.cte(
            "src",
            cygnet.SELECT(seeded, E.acc_id, E.body).FROM(E).WHERE(E.body == "second"),
        )
        await (
            cygnet.UPDATE(seeded)
            .WITH(src)
            .SET(A, name=src.body)
            .FROM(src)
            .WHERE(A.id == src.acc_id)
        )
        rows = await cygnet.SELECT(seeded, A.name).FROM(A).ORDER_BY(A.id)
        assert rows == [("second",), ("Lonely",)]

    async def test_delete_using_cte(self, seeded):
        src = cygnet.cte(
            "src", cygnet.SELECT(seeded, E.acc_id).FROM(E).WHERE(E.body == "first")
        )
        await (
            cygnet.DELETE(seeded).WITH(src).FROM(A).USING(src).WHERE(A.id == src.acc_id)
        )
        assert await cygnet.SELECT(seeded, A.name).FROM(A) == [("Lonely",)]


class TestRecursiveUnion:
    async def test_union_terminates_on_cycle(self, seeded):
        g = cygnet.recursive_cte("g", columns=["node"], union=True)
        g.anchor = cygnet.SELECT(seeded, cygnet.lit("1"))
        g.step = cygnet.SELECT(seeded, G.dst).FROM(G).JOIN(g, ON=G.src == g.node)
        rows = await cygnet.SELECT(seeded, g.node).WITH(g).FROM(g).ORDER_BY(g.node)
        assert rows == [(1,), (2,)]
