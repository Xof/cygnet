# test_insert_defaults.py — Real-PG coverage for the INSERT / ON CONFLICT
# fixes in #58, #63 and #64.  The FakeDB unit tests pin the emitted SQL;
# these check that PG accepts it and stores what the DEFAULT rules promise:
# DEFAULT VALUES for an empty column list (single row, create, save, with
# ON CONFLICT), "(pk) VALUES (DEFAULT), …" for bulk, per-cell DEFAULT in
# bulk against a NOT NULL DEFAULT column, kwargs INSERT leaving unnamed
# columns to their DEFAULT on an adapter without column_defaults, and an
# expression in DO_UPDATE incrementing a counter.

from __future__ import annotations

import dataclasses
from typing import Annotated, Any

import pytest

import cygnet
from cygnet.annotations import AppKey, DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
@cygnet.table("gi_ws")
class GW:
    id: Annotated[int | None, DBKey] = None


@dataclasses.dataclass
@cygnet.table("gi_wd")
class GWD:
    id: Annotated[int | None, DBKey] = None
    status: str | None = None


@dataclasses.dataclass
@cygnet.table("gi_t2")
class GT2:
    id: Annotated[int | None, DBKey] = None
    name: str | None = None
    status: str | None = None


@dataclasses.dataclass
@cygnet.table("gi_tk")
class GTK:
    id: Annotated[str, AppKey]
    hits: int


GWT = cygnet.Table(GW)
GWDT = cygnet.Table(GWD)
GT2T = cygnet.Table(GT2)
GTKT = cygnet.Table(GTK)


class _NoDefaultsDB:
    """Delegates only the required protocol surface, so the executor sees
    no column_defaults (the AsyncpgDB / custom-adapter situation)."""

    def __init__(self, inner: PsycopgDB) -> None:
        self._inner = inner
        self._in_transaction = False
        self._transaction_task: Any = None

    async def execute(self, sql: str, params: list | None = None) -> list:
        return await self._inner.execute(sql, params)

    async def execute_one(self, sql: str, params: list | None = None) -> Any:
        return await self._inner.execute_one(sql, params)


@pytest.fixture
async def db(conn):
    await conn.execute("CREATE TEMP TABLE gi_ws (id SERIAL PRIMARY KEY)")
    await conn.execute(
        "CREATE TEMP TABLE gi_wd (id SERIAL PRIMARY KEY, "
        "status TEXT NOT NULL DEFAULT 'new')"
    )
    await conn.execute(
        "CREATE TEMP TABLE gi_t2 (id SERIAL PRIMARY KEY, name TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'new')"
    )
    await conn.execute(
        "CREATE TEMP TABLE gi_tk (id TEXT PRIMARY KEY, hits INT NOT NULL)"
    )
    yield PsycopgDB(conn)
    for t in ("gi_ws", "gi_wd", "gi_t2", "gi_tk"):
        await conn.execute(f"DROP TABLE IF EXISTS {t}")


async def _rows(db: PsycopgDB, sql: str) -> list:
    return await db.execute(sql, [])


class TestDefaultValues:
    """#58: an empty column list renders DEFAULT VALUES, which PG accepts."""

    async def test_insert_dbkey_only(self, db):
        obj = GW()
        pk = await cygnet.INSERT(db).INTO(GWT).VALUES(obj)
        assert pk is not None and obj.id == pk
        assert await _rows(db, "SELECT id FROM gi_ws") == [(pk,)]

    async def test_create_all_defaulted(self, db):
        obj = await cygnet.create(db, GWD())
        assert obj.id is not None and obj.status == "new"

    async def test_insert_values_all_defaulted(self, db):
        obj = GWD()
        await cygnet.INSERT(db).INTO(GWDT).VALUES(obj)
        assert obj.status == "new"
        assert await _rows(db, "SELECT status FROM gi_wd") == [("new",)]

    async def test_save_new_all_defaulted(self, db):
        obj = GWD()
        await cygnet.save(db, obj)
        assert obj.id is not None and obj.status == "new"

    async def test_default_values_with_on_conflict(self, db):
        obj = GW()
        pk = await cygnet.INSERT(db).INTO(GWT).VALUES(obj).ON_CONFLICT_DO_NOTHING()
        assert pk == obj.id and pk is not None

    async def test_bulk_dbkey_only(self, db):
        objs = [GW(), GW(), GW()]
        pks = await cygnet.INSERT(db).INTO(GWT).BULK_VALUES(objs)
        assert len(set(pks)) == 3
        assert [o.id for o in objs] == pks


class TestBulkPerCellDefault:
    """#64.1: a None cell in a NOT NULL DEFAULT column no longer raises
    NotNullViolation; the DEFAULT fires and the object is refreshed."""

    async def test_mixed_rows(self, db):
        objs = [GWD(), GWD(status="set"), GWD()]
        pks = await cygnet.INSERT(db).INTO(GWDT).BULK_VALUES(objs)
        assert [o.status for o in objs] == ["new", "set", "new"]
        stored = await _rows(db, "SELECT id, status FROM gi_wd ORDER BY id")
        assert stored == list(zip(pks, ["new", "set", "new"], strict=True))


class TestKwargsInsertUnnamedFields:
    """#64.2: without column_defaults, an unnamed NOT NULL DEFAULT column is
    left out of the INSERT, so PG applies the DEFAULT instead of a NULL."""

    async def test_unnamed_column_gets_default(self, db):
        plain = _NoDefaultsDB(db)
        pk = await cygnet.INSERT(plain).INTO(GT2T).VALUES(name="k")
        assert await _rows(db, f"SELECT name, status FROM gi_t2 WHERE id = {pk}") == [
            ("k", "new")
        ]


class TestDoUpdateExpression:
    """#63.1: DO_UPDATE(hits=T.hits + 1) renders in place and increments."""

    async def test_counter_upsert(self, db):
        for _ in range(3):
            await (
                cygnet.INSERT(db)
                .INTO(GTKT)
                .VALUES(GTK("a", 1))
                .ON_CONFLICT(GTKT.id)
                .DO_UPDATE(hits=GTKT.hits + 1)
            )
        assert await _rows(db, "SELECT id, hits FROM gi_tk") == [("a", 3)]
