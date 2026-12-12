# test_identifier_quoting.py — Live PostgreSQL checks for #56: models whose
# column or table names are SQL keywords, mixed case, or contain spaces must
# round-trip.  Before the fix these statements failed with syntax errors
# ("order" unquoted), undefined-column errors (MixedCase folded to
# mixedcase), or silently lost DEFAULT handling (to_regclass('My Table')
# returning NULL).

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import Column, DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@cygnet.table("qcs")
@dataclasses.dataclass
class QCS:
    id: Annotated[int, DBKey]
    order_: Annotated[str, Column("order")]
    mixed: Annotated[str, Column("MixedCase")]


@cygnet.table("order")
@dataclasses.dataclass
class QOrder:
    id: Annotated[int, DBKey]
    v: int


@cygnet.table("My Table")
@dataclasses.dataclass
class QSpaced:
    id: Annotated[int, DBKey]
    order_id: int
    # NOT NULL with a DEFAULT: inserting None only works if column_defaults
    # resolved the table and the column was omitted so the DEFAULT fired.
    v: int | None


# Unreserved keywords (name, value, version) are emitted bare; "time" is a
# col_name keyword and "left" a type_func_name keyword, so both are quoted.
@cygnet.table("value")
@dataclasses.dataclass
class QValue:
    id: Annotated[int, DBKey]
    name: str
    version: int
    t: Annotated[str, Column("time")]
    lft: Annotated[str, Column("left")]


CT = cygnet.Table(QCS)
OT = cygnet.Table(QOrder)
ST = cygnet.Table(QSpaced)
VT = cygnet.Table(QValue)


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute(
        'CREATE TEMP TABLE qcs (id SERIAL PRIMARY KEY, "order" TEXT NOT NULL, '
        '"MixedCase" TEXT NOT NULL)'
    )
    await conn.execute('CREATE TEMP TABLE "order" (id SERIAL PRIMARY KEY, v INT)')
    await conn.execute(
        'CREATE TEMP TABLE "My Table" (id SERIAL PRIMARY KEY, order_id INT, '
        "v INT NOT NULL DEFAULT 42)"
    )
    await conn.execute(
        "CREATE TEMP TABLE value (id SERIAL PRIMARY KEY, name TEXT NOT NULL, "
        'version INT NOT NULL, "time" TEXT NOT NULL, "left" TEXT NOT NULL)'
    )
    adapter = PsycopgDB(conn)
    cygnet.flush_column_defaults(adapter)
    yield adapter


class TestReservedAndMixedCaseColumns:
    async def test_insert_select_update_roundtrip(self, db):
        obj = QCS(None, "first", "Mixed")  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(CT).VALUES(obj)
        assert obj.id is not None

        rows = await cygnet.SELECT(db).FROM(CT).WHERE(CT.order_ == "first")
        assert rows == [QCS(obj.id, "first", "Mixed")]

        await cygnet.UPDATE(db).SET(CT, order_="second").WHERE(CT.id == obj.id)
        fetched = await cygnet.get(db, CT, id=obj.id)
        assert fetched == QCS(obj.id, "second", "Mixed")

    async def test_save_upsert_and_create(self, db):
        obj = await cygnet.create(db, QCS(None, "c", "C"))  # type: ignore[arg-type]
        obj.mixed = "D"
        await cygnet.save(db, obj)
        assert await cygnet.get(db, CT, id=obj.id) == QCS(obj.id, "c", "D")

    async def test_bulk_values(self, db):
        objs = [QCS(None, "b1", "x"), QCS(None, "b2", "y")]  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(CT).BULK_VALUES(objs)
        rows = await (
            cygnet.SELECT(db, CT.mixed)
            .FROM(CT)
            .WHERE((CT.order_ == "b1") | (CT.order_ == "b2"))
            .ORDER_BY(CT.order_)
        )
        assert rows == [("x",), ("y",)]


class TestReservedAndSpacedTableNames:
    async def test_reserved_table_crud_join_and_defaults(self, db):
        o = QOrder(None, 7)  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(OT).VALUES(o)
        s = QSpaced(None, o.id, None)  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(ST).VALUES(s)
        assert s.v == 42

        rows = await cygnet.SELECT(db).FROM(OT).JOIN(ST, ON=ST.order_id == OT.id)
        assert rows == [(QOrder(o.id, 7), QSpaced(s.id, o.id, 42))]

        await (
            cygnet.DELETE(db)
            .FROM(OT)
            .USING(ST)
            .WHERE((OT.id == ST.order_id) & (ST.v == 42))
        )
        assert await cygnet.SELECT(db).FROM(OT) == []

    async def test_truncate(self, db):
        await cygnet.INSERT(db).INTO(OT).VALUES(QOrder(None, 1))  # type: ignore[arg-type]
        await cygnet.TRUNCATE(db, OT, ST)
        assert await cygnet.SELECT(db).FROM(OT) == []
        assert await cygnet.SELECT(db).FROM(ST) == []


class TestKeywordCategoryNames:
    async def test_bare_unreserved_and_quoted_other_keywords_roundtrip(self, db):
        v = QValue(None, "n1", 1, "t1", "l1")  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(VT).VALUES(v)
        await (
            cygnet.INSERT(db).INTO(VT).BULK_VALUES([QValue(None, "n2", 2, "t2", "l2")])  # type: ignore[arg-type]
        )
        await cygnet.UPDATE(db).SET(VT, version=5, t="t9").WHERE(VT.name == "n1")
        assert await cygnet.get(db, VT, id=v.id) == QValue(v.id, "n1", 5, "t9", "l1")
        # save() upserts every field, so v's stale version/time win again.
        v.lft = "l9"
        await cygnet.save(db, v)
        rows = await cygnet.SELECT(db).FROM(VT).ORDER_BY(VT.name)
        assert rows == [
            QValue(v.id, "n1", 1, "t1", "l9"),
            QValue(rows[1].id, "n2", 2, "t2", "l2"),
        ]
