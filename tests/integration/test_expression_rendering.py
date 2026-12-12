# test_expression_rendering.py — Live checks for expression rendering fixes
# (#55 operand grouping; #70.2-#70.4, #70.6 helper rendering).
#
# The unit suite pins the SQL text; these tests confirm PostgreSQL parses it
# and computes what the Python expression tree says, which is the property
# that actually broke (e.g. `(a + 1) * 2` returning 5 instead of 8).

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
import cygnet.fts as fts
import cygnet.functions as f
from cygnet.annotations import DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
class Num:
    id: Annotated[int, DBKey]
    a: int
    b: int
    c: int
    note: str | None


NumTable = cygnet.Table(Num)


@pytest.fixture
async def db(conn):
    await conn.execute("""
        CREATE TEMP TABLE nums (
            id   SERIAL PRIMARY KEY,
            a    INT NOT NULL,
            b    INT NOT NULL,
            c    INT NOT NULL,
            note TEXT
        )
    """)
    await conn.execute(
        "INSERT INTO nums (a, b, c, note) VALUES (3, 10, 4, NULL), (5, 1, 1, 'x')"
    )
    yield PsycopgDB(conn)
    await conn.execute("DROP TABLE IF EXISTS nums")


class TestOperandGroupingLive:
    async def test_sum_times_constant(self, db):
        rows = await (
            cygnet.SELECT(db, (NumTable.a + 1) * 2)
            .FROM(NumTable)
            .WHERE(NumTable.a == 3)
        )
        assert rows == [(8,)]

    async def test_right_nested_subtraction(self, db):
        rows = await (
            cygnet.SELECT(db, NumTable.a - (NumTable.b - NumTable.c))
            .FROM(NumTable)
            .WHERE(NumTable.a == 3)
        )
        assert rows == [(-3,)]

    async def test_comparison_of_comparison_parses(self, db):
        rows = await (
            cygnet.SELECT(db, NumTable.id)
            .FROM(NumTable)
            .WHERE((NumTable.a == 3) == False)  # noqa: E712
        )
        assert len(rows) == 1

    async def test_update_set_compound_rhs(self, db):
        await (
            cygnet.UPDATE(db)
            .SET(NumTable, c=(NumTable.a + 1) * 2)
            .WHERE(NumTable.a == 3)
        )
        rows = await cygnet.SELECT(db, NumTable.c).FROM(NumTable).WHERE(NumTable.a == 3)
        assert rows == [(8,)]


class TestHelperRenderingLive:
    async def test_current_timestamp(self, db):
        rows = await cygnet.SELECT(db, cygnet.is_not_null(f.current_timestamp())).FROM(
            NumTable
        )
        assert rows == [(True,), (True,)]

    async def test_current_timestamp_with_precision(self, db):
        rows = await (
            cygnet.SELECT(db, cygnet.is_not_null(f.current_timestamp(0)))
            .FROM(NumTable)
            .WHERE(NumTable.a == 3)
        )
        assert rows == [(True,)]

    async def test_suffix_compared_to_false(self, db):
        rows = await (
            cygnet.SELECT(db, NumTable.a)
            .FROM(NumTable)
            .WHERE(cygnet.is_null(NumTable.note) == False)  # noqa: E712
        )
        assert rows == [(5,)]

    async def test_plain_value_in_and(self, db):
        rows = await (
            cygnet.SELECT(db, NumTable.a).FROM(NumTable).WHERE((NumTable.a == 3) & True)
        )
        assert rows == [(3,)]

    async def test_inline_fts_config(self, db):
        rows = (
            await cygnet.SELECT(
                db,
                fts.matches(
                    fts.to_tsvector(cygnet.lit("'fierce ORMs'")), fts.web_query("orm")
                ),
            )
            .FROM(NumTable)
            .WHERE(NumTable.a == 3)
        )
        assert rows == [(True,)]
