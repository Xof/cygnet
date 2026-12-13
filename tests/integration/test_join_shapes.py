# test_join_shapes.py — Real-PG coverage for multi-table join shapes (#57,
# #69).  The FakeDB unit tests pin the row mapping and the emitted SQL; these
# check that PG accepts the auto-aliased FOLLOW joins and that a source
# NULL-extended by a later RIGHT/FULL join hydrates to None, not to an object
# made of NULLs.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import DBKey
from cygnet.psycopg_db import PsycopgDB

pytestmark = pytest.mark.integration


@dataclasses.dataclass
@cygnet.table("js_a")
class JA:
    id: Annotated[int, DBKey]


@dataclasses.dataclass
@cygnet.table("js_b")
class JB:
    id: Annotated[int, DBKey]
    a_id: int


@dataclasses.dataclass
@cygnet.table("js_c")
class JC:
    id: Annotated[int, DBKey]
    b_id: int


@dataclasses.dataclass
@cygnet.table("js_node")
class JNode:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int | None, cygnet.ForeignKey(JNode)]
    label: str


@dataclasses.dataclass
@cygnet.table("Js_Member")
class JMember:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
@cygnet.table("js_ticket")
class JTicket:
    id: Annotated[int, DBKey]
    created_by: Annotated[int, cygnet.ForeignKey(JMember)]
    updated_by: Annotated[int | None, cygnet.ForeignKey(JMember)]


# The same physical js_node, schema-qualified: temp tables live in pg_temp,
# so no extra schema is needed to exercise a qualified name (#92, #93).
@dataclasses.dataclass
@cygnet.table("pg_temp.js_node")
class QNode:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int | None, cygnet.ForeignKey(JNode)]
    label: str


TA = cygnet.Table(JA)
TB = cygnet.Table(JB)
TC = cygnet.Table(JC)
NodeT = cygnet.Table(JNode)
MemberT = cygnet.Table(JMember)
TicketT = cygnet.Table(JTicket)
QNodeT = cygnet.Table(QNode)


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute("CREATE TEMP TABLE js_a (id INTEGER PRIMARY KEY)")
    await conn.execute(
        "CREATE TEMP TABLE js_b (id INTEGER PRIMARY KEY, a_id INTEGER NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE js_c (id INTEGER PRIMARY KEY, b_id INTEGER NOT NULL)"
    )
    await conn.execute(
        "CREATE TEMP TABLE js_node (id INTEGER PRIMARY KEY, "
        "parent_id INTEGER REFERENCES js_node(id), label TEXT NOT NULL)"
    )
    await conn.execute(
        'CREATE TEMP TABLE "Js_Member" (id INTEGER PRIMARY KEY, name TEXT NOT NULL)'
    )
    await conn.execute(
        "CREATE TEMP TABLE js_ticket (id INTEGER PRIMARY KEY, "
        'created_by INTEGER NOT NULL REFERENCES "Js_Member"(id), '
        'updated_by INTEGER REFERENCES "Js_Member"(id))'
    )
    # rc(1) points at a js_b row that does not exist: the RIGHT/FULL join
    # keeps it with js_a and js_b NULL-extended.
    await conn.execute("INSERT INTO js_a VALUES (1)")
    await conn.execute("INSERT INTO js_b VALUES (1, 1)")
    await conn.execute("INSERT INTO js_c VALUES (1, 999)")
    await conn.execute("INSERT INTO js_node VALUES (1, NULL, 'root'), (2, 1, 'child')")
    await conn.execute("""INSERT INTO "Js_Member" VALUES (1, 'ann'), (2, 'bob')""")
    await conn.execute("INSERT INTO js_ticket VALUES (1, 1, 2), (2, 2, NULL)")
    yield PsycopgDB(conn)


class TestLaterOuterJoinNullsEarlierSources:
    async def test_inner_then_right(self, db):
        rows = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .JOIN(TB, ON=TB.a_id == TA.id)
            .RIGHT_JOIN(TC, ON=TC.b_id == TB.id)
        )
        assert rows == [(None, None, JC(id=1, b_id=999))]

    async def test_inner_then_full(self, db):
        rows = await (
            cygnet.SELECT(db)
            .FROM(TA)
            .JOIN(TB, ON=TB.a_id == TA.id)
            .FULL_JOIN(TC, ON=TC.b_id == TB.id)
            .ORDER_BY(TA.id)
        )
        assert rows == [
            (JA(id=1), JB(id=1, a_id=1), None),
            (None, None, JC(id=1, b_id=999)),
        ]


class TestFollowAutoAlias:
    async def test_self_fk_follow(self, db):
        parent = NodeT.AS("js_node_parent_id")
        rows = await (
            cygnet.SELECT(db)
            .FROM(NodeT)
            .FOLLOW(NodeT.parent_id)
            .WHERE(parent.label == "root")
        )
        assert rows == [
            (
                JNode(id=2, parent_id=1, label="child"),
                JNode(id=1, parent_id=None, label="root"),
            )
        ]

    async def test_self_fk_left_follow(self, db):
        rows = await (
            cygnet.SELECT(db)
            .FROM(NodeT)
            .LEFT_FOLLOW(NodeT.parent_id)
            .ORDER_BY(NodeT.id)
        )
        assert rows == [
            (JNode(id=1, parent_id=None, label="root"), None),
            (
                JNode(id=2, parent_id=1, label="child"),
                JNode(id=1, parent_id=None, label="root"),
            ),
        ]

    async def test_two_fks_to_one_quoted_table(self, db):
        rows = await (
            cygnet.SELECT(db)
            .FROM(TicketT)
            .FOLLOW(TicketT.created_by)
            .LEFT_FOLLOW(TicketT.updated_by)
            .ORDER_BY(TicketT.id)
        )
        assert rows == [
            (JTicket(1, 1, 2), JMember(1, "ann"), JMember(2, "bob")),
            (JTicket(2, 2, None), JMember(2, "bob"), None),
        ]


class TestSchemaQualifiedReferenceNames:
    async def test_for_update_of_schema_qualified_table(self, db):
        rows = await (
            cygnet.SELECT(db).FROM(QNodeT).WHERE(QNodeT.id == 1).FOR_UPDATE(of=QNodeT)
        )
        assert rows == [QNode(1, None, "root")]

    async def test_follow_to_unqualified_namesake_is_aliased(self, db):
        # Without the alias PG rejects js_node as specified more than once.
        rows = await (
            cygnet.SELECT(db).FROM(QNodeT).FOLLOW(QNodeT.parent_id).ORDER_BY(QNodeT.id)
        )
        assert rows == [(QNode(2, 1, "child"), JNode(1, None, "root"))]


# A real second schema (not pg_temp): PG accepts two unaliased FROM items with
# one reference name only when they are different relations.
@dataclasses.dataclass
@cygnet.table("js_audit.js_node")
class AuditJNode:
    id: Annotated[int, DBKey]
    parent_id: int | None
    label: str


AuditJNodeT = cygnet.Table(AuditJNode)


class TestForUpdateOfAmbiguousReferenceName:
    """#117: FROM js_audit.js_node JOIN js_node ... FOR UPDATE OF js_node is
    accepted by PostgreSQL (observed on 18.6), which silently locks only the
    first FROM item of that name.  Cygnet rejects it before execution."""

    @pytest.fixture(autouse=True)
    async def audit_schema(self, db, conn):
        await conn.execute("CREATE SCHEMA js_audit")
        await conn.execute(
            "CREATE TABLE js_audit.js_node (id INTEGER PRIMARY KEY, "
            "parent_id INTEGER, label TEXT NOT NULL)"
        )
        await conn.execute("INSERT INTO js_audit.js_node VALUES (1, NULL, 'audit')")
        yield
        await conn.execute("DROP SCHEMA js_audit CASCADE")

    async def test_ambiguous_of_rejected_client_side(self, db):
        # Both sides schema-qualified so their column refs are unambiguous:
        # without the check this runs and locks js_audit.js_node, not the
        # pg_temp.js_node rows OF was given.
        q = (
            cygnet.SELECT(db, AuditJNodeT.label, QNodeT.label)
            .FROM(AuditJNodeT)
            .JOIN(QNodeT, ON=AuditJNodeT.id == QNodeT.id)
            .FOR_UPDATE(of=QNodeT)
        )
        with pytest.raises(ValueError, match="matches 2 FROM/JOIN entries"):
            await q

    async def test_aliased_namesake_executes(self, db):
        n = NodeT.AS("n")
        rows = await (
            cygnet.SELECT(db, AuditJNodeT.label, n.label)
            .FROM(AuditJNodeT)
            .JOIN(n, ON=AuditJNodeT.id == n.id)
            .FOR_UPDATE(of=n)
        )
        assert rows == [("audit", "root")]
