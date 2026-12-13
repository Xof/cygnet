# test_asyncpg_adapter.py — Integration tests for the asyncpg adapter.
#
# Proves AsyncpgDB satisfies Cygnet's adapter protocol against a real
# PostgreSQL the same way PsycopgDB does: SELECT round-trip + hydration,
# INSERT ... RETURNING PK populate, save() insert/upsert, AppKey models,
# follow_many, and cygnet.transaction() commit/rollback/nested savepoints.
# Requires CYGNET_TEST_DSN; uses a TEMP table so nothing persists.
from __future__ import annotations

import dataclasses
import os
from typing import Annotated

import pytest
import pytest_asyncio

import cygnet
from cygnet.annotations import AppKey, Column, DBKey

asyncpg = pytest.importorskip("asyncpg")
from cygnet.asyncpg_db import AsyncpgDB  # noqa: E402

pytestmark = [
    pytest.mark.integration,
    # asyncpg binds its connection to the event loop at connect time.
    # module loop scope ensures the fixture and all tests share one loop.
    pytest.mark.asyncio(loop_scope="module"),
]

DSN = os.environ.get("CYGNET_TEST_DSN", "")


@dataclasses.dataclass
class Gizmo:
    id: Annotated[int, DBKey]
    name: str
    qty: int


GizmoTable = cygnet.Table(Gizmo)


@dataclasses.dataclass
@cygnet.table("apg_codes")
class Code:
    id: Annotated[str, AppKey]
    label: str


@dataclasses.dataclass
@cygnet.table("apg_makers")
class Maker:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
@cygnet.table("apg_parts")
class Part:
    id: Annotated[int, DBKey]
    maker_id: Annotated[int | None, cygnet.ForeignKey(Maker)]
    name: str


# Both names are double-quoted on render ("pct%", "cost$1"), but the "%" and
# "$1" still sit in the SQL text.  A placeholder-rewriting adapter would
# corrupt either; asyncpg sends the text through unchanged.
@dataclasses.dataclass
@cygnet.table("apg_odd")
class Odd:
    id: Annotated[int | None, DBKey] = None
    pct: Annotated[int, Column("pct%")] = 0
    cost: Annotated[int, Column("cost$1")] = 0


CodeTable = cygnet.Table(Code)
MakerTable = cygnet.Table(Maker)
PartTable = cygnet.Table(Part)
OddTable = cygnet.Table(Odd)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    # One asyncpg connection + TEMP table shared across the module's tests.
    # Tests are order-independent: each filters by a distinct name/id, so rows
    # left behind (e.g. "Committed") don't affect the others — preserve that if
    # adding tests (no COUNT(*)-style assertions on whole-table contents).
    if not DSN:
        pytest.skip("CYGNET_TEST_DSN not set")
    conn = await asyncpg.connect(DSN)
    await conn.execute(
        "CREATE TEMP TABLE gizmos "
        "(id SERIAL PRIMARY KEY, name TEXT NOT NULL, qty INT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE apg_codes (id TEXT PRIMARY KEY, label TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE apg_makers (id SERIAL PRIMARY KEY, name TEXT NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE apg_parts (id SERIAL PRIMARY KEY, "
        "maker_id INT REFERENCES apg_makers(id), name TEXT NOT NULL)"
    )
    await conn.execute(
        'CREATE TEMP TABLE apg_odd (id SERIAL PRIMARY KEY, "pct%" INT, "cost$1" INT)'
    )
    yield AsyncpgDB(conn)
    await conn.close()


class TestAsyncpgAdapter:
    async def test_insert_returning_and_select(self, db):
        g = Gizmo(id=None, name="Widget", qty=3)
        await cygnet.INSERT(db).INTO(GizmoTable).VALUES(g)
        assert g.id is not None  # RETURNING populated the PK

        rows = await cygnet.SELECT(db).FROM(GizmoTable).WHERE(GizmoTable.id == g.id)
        assert len(rows) == 1
        assert rows[0] == Gizmo(id=g.id, name="Widget", qty=3)
        assert isinstance(rows[0], Gizmo)  # hydrated to a dataclass, not a Record

    async def test_transaction_commit(self, db):
        async with cygnet.transaction(db):
            g = Gizmo(id=None, name="Committed", qty=1)
            await cygnet.INSERT(db).INTO(GizmoTable).VALUES(g)
        found = await cygnet.get(db, GizmoTable, id=g.id)
        assert found is not None and found.name == "Committed"

    async def test_transaction_rollback(self, db):
        g = Gizmo(id=None, name="RolledBack", qty=9)
        with pytest.raises(RuntimeError, match="boom"):
            async with cygnet.transaction(db):
                await cygnet.INSERT(db).INTO(GizmoTable).VALUES(g)
                raise RuntimeError("boom")
        # The row must not have persisted.
        matches = (
            await cygnet.SELECT(db)
            .FROM(GizmoTable)
            .WHERE(GizmoTable.name == "RolledBack")
        )
        assert matches == []

    async def test_save_inserts_then_upserts(self, db):
        # DBKey None -> INSERT ... RETURNING; DBKey set -> ON CONFLICT
        # DO UPDATE against the same row.
        g = Gizmo(id=None, name="Saved", qty=1)
        await cygnet.save(db, g)
        assert g.id is not None
        first_id = g.id
        g.qty = 5
        await cygnet.save(db, g)
        assert g.id == first_id
        found = await cygnet.get(db, GizmoTable, id=first_id)
        assert found == Gizmo(id=first_id, name="Saved", qty=5)

    async def test_appkey_create_save_and_get(self, db):
        await cygnet.create(db, Code(id="apg-k1", label="first"))
        # save() on an existing AppKey row takes the upsert path.
        await cygnet.save(db, Code(id="apg-k1", label="second"))
        found = await cygnet.get(db, CodeTable, id="apg-k1")
        assert found == Code(id="apg-k1", label="second")

    async def test_follow_many(self, db):
        m1 = Maker(id=None, name="Acme")
        m2 = Maker(id=None, name="Globex")
        await cygnet.create(db, m1)
        await cygnet.create(db, m2)
        parts = [
            Part(id=None, maker_id=m1.id, name="bolt"),
            Part(id=None, maker_id=m2.id, name="nut"),
            Part(id=None, maker_id=m1.id, name="washer"),
            Part(id=None, maker_id=None, name="orphan"),
        ]
        for p in parts:
            await cygnet.create(db, p)
        makers = await cygnet.follow_many(db, parts, PartTable.maker_id)
        assert [m and m.name for m in makers] == ["Acme", "Globex", "Acme", None]
        # A shared FK value is fetched once and re-associated.
        assert makers[0] is makers[2]

    async def test_identifiers_containing_percent_and_dollar(self, db):
        obj = Odd(pct=5, cost=7)
        await cygnet.create(db, obj)
        assert obj.id is not None
        await cygnet.UPDATE(db).SET(OddTable, cost=8).WHERE(OddTable.id == obj.id)
        found = await cygnet.get(db, OddTable, id=obj.id)
        assert found == Odd(id=obj.id, pct=5, cost=8)

    async def test_commit_of_aborted_transaction_raises(self, db):
        # #95(a): a caught SQL error leaves the transaction aborted; PG runs
        # its COMMIT as ROLLBACK and reports no error, so the adapter must.
        g = Gizmo(id=None, name="AbortedCommit", qty=5)
        with pytest.raises(asyncpg.exceptions.InFailedSQLTransactionError):
            async with cygnet.transaction(db):
                await cygnet.INSERT(db).INTO(GizmoTable).VALUES(g)
                with pytest.raises(asyncpg.exceptions.DivisionByZeroError):
                    await db.execute("SELECT 1/0")
        assert db._in_transaction is False
        assert not db._conn.is_in_transaction()
        assert await cygnet.get(db, GizmoTable, id=g.id) is None

    async def test_commit_spelling_variant_of_aborted_transaction_raises(self, db):
        # #95(b): END is a commit too; the matcher must catch it.
        await db.execute("BEGIN")
        with pytest.raises(asyncpg.exceptions.DivisionByZeroError):
            await db.execute("SELECT 1/0")
        with pytest.raises(asyncpg.exceptions.InFailedSQLTransactionError):
            await db.execute("end;")
        assert not db._conn.is_in_transaction()

    async def test_nested_savepoint_rollback_keeps_outer_work(self, db):
        outer = Gizmo(id=None, name="SpOuter", qty=1)
        inner_ok = Gizmo(id=None, name="SpInnerOk", qty=2)
        inner_bad = Gizmo(id=None, name="SpInnerBad", qty=3)
        async with cygnet.transaction(db):
            await cygnet.INSERT(db).INTO(GizmoTable).VALUES(outer)
            # A nested block that completes is RELEASEd into the outer one.
            async with cygnet.transaction(db):
                await cygnet.INSERT(db).INTO(GizmoTable).VALUES(inner_ok)
            # A nested block that fails rolls back only to its savepoint.
            with pytest.raises(RuntimeError, match="inner"):
                async with cygnet.transaction(db):
                    await cygnet.INSERT(db).INTO(GizmoTable).VALUES(inner_bad)
                    raise RuntimeError("inner")
        rows = await cygnet.SELECT(db).FROM(GizmoTable)
        names = {g.name for g in rows if g.name.startswith("Sp")}
        assert names == {"SpOuter", "SpInnerOk"}
