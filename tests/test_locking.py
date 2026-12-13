# test_locking.py — Row-level locking clauses on SELECT.
#
# PG syntax: `FOR { UPDATE | NO KEY UPDATE | SHARE | KEY SHARE }
#                  [ OF table_name [, ...] ]
#                  [ NOWAIT | SKIP LOCKED ]`
# Cygnet exposes FOR_UPDATE / FOR_SHARE as separate verbs (matching the
# common cases) with kwargs covering OF / NOWAIT / SKIP LOCKED and the
# rarer NO KEY UPDATE / KEY SHARE variants.

from __future__ import annotations

import dataclasses
import re
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import DBKey
from tests.conftest import AccountTable, FakeDB, LogTable


class TestLockingRender:
    async def test_for_update_appends_clause(self):
        """Plain `.FOR_UPDATE()` emits FOR UPDATE at the very end of the
        SELECT — after ORDER BY / LIMIT / OFFSET."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE()
        sql = db.last_sql
        assert sql.endswith("FOR UPDATE")

    async def test_for_share_appends_clause(self):
        """`.FOR_SHARE()` is the read-only counterpart."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_SHARE()
        assert db.last_sql.endswith("FOR SHARE")

    async def test_for_update_with_nowait(self):
        """`nowait=True` adds NOWAIT — fail-fast when the row is locked."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE(nowait=True)
        assert db.last_sql.endswith("FOR UPDATE NOWAIT")

    async def test_for_update_with_skip_locked(self):
        """`skip_locked=True` adds SKIP LOCKED — silently skip locked rows.
        Common pattern for queue-worker designs."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE(skip_locked=True)
        assert db.last_sql.endswith("FOR UPDATE SKIP LOCKED")

    async def test_for_update_of_single_table(self):
        """`of=T` (single table) restricts the lock to one table in a
        join — accepts a bare TableProxy, not just a tuple."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .FOR_UPDATE(of=AccountTable)
        )
        assert db.last_sql.endswith("FOR UPDATE OF accounts")

    async def test_for_update_of_multiple_tables(self):
        """`of=[T1, T2]` (or tuple) restricts the lock to several tables;
        names are emitted in the listed order."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .FOR_UPDATE(of=[AccountTable, LogTable])
        )
        assert db.last_sql.endswith("FOR UPDATE OF accounts, log_entries")

    async def test_for_update_no_key_variant(self):
        """`no_key=True` downgrades to `FOR NO KEY UPDATE` — useful when the
        SELECT-then-UPDATE doesn't touch the PK, so concurrent FK-referencing
        inserts shouldn't block."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE(no_key=True)
        assert db.last_sql.endswith("FOR NO KEY UPDATE")

    async def test_for_share_key_variant(self):
        """`key=True` downgrades to `FOR KEY SHARE` — the weakest lock,
        blocks only FOR UPDATE / FOR NO KEY UPDATE on the row."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).FOR_SHARE(key=True)
        assert db.last_sql.endswith("FOR KEY SHARE")

    async def test_for_update_combined_options(self):
        """OF + NOWAIT compose; rendered in PG's required order."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .FOR_UPDATE(of=AccountTable, nowait=True)
        )
        assert db.last_sql.endswith("FOR UPDATE OF accounts NOWAIT")

    async def test_lock_appears_after_limit_offset(self):
        """Locking is the last clause in the SELECT pipeline — after
        ORDER BY, LIMIT, OFFSET."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(AccountTable.id)
            .LIMIT(10)
            .OFFSET(5)
            .FOR_UPDATE()
        )
        sql = db.last_sql
        # Sanity: the substring order matches the SQL clause order.
        assert sql.index("ORDER BY") < sql.index("LIMIT")
        assert sql.index("LIMIT") < sql.index("OFFSET")
        assert sql.index("OFFSET") < sql.index("FOR UPDATE")


class TestLockingValidation:
    async def test_nowait_and_skip_locked_mutually_exclusive(self):
        """PG rejects both at parse time; we reject client-side for a
        clearer error."""
        db = FakeDB()
        with pytest.raises(ValueError, match="mutually exclusive"):
            cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE(
                nowait=True, skip_locked=True
            )

    async def test_for_share_nowait_and_skip_locked_mutually_exclusive(self):
        """Same validation applies symmetrically to FOR_SHARE."""
        db = FakeDB()
        with pytest.raises(ValueError, match="mutually exclusive"):
            cygnet.SELECT(db).FROM(AccountTable).FOR_SHARE(
                nowait=True, skip_locked=True
            )

    async def test_double_lock_call_rejected(self):
        """A second FOR_UPDATE / FOR_SHARE on the same builder is rejected:
        only one lock slot, and the user almost certainly meant one of them."""
        db = FakeDB()
        with pytest.raises(ValueError, match="called twice"):
            cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE().FOR_SHARE()

    async def test_for_update_of_rejects_non_table_source(self):
        """The `of` list must contain TableProxy / CTE objects — anything
        else (e.g., a dataclass class) gets the standard helpful error."""
        db = FakeDB()
        with pytest.raises(TypeError, match="cygnet.Table"):
            from tests.conftest import Account

            cygnet.SELECT(db).FROM(AccountTable).FOR_UPDATE(of=Account)  # type: ignore[arg-type]


class TestLockingWithExistingFeatures:
    async def test_lock_with_where_clause(self):
        """Locking works alongside WHERE — params and lock clause stay
        independent."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.id == 42)
            .FOR_UPDATE(skip_locked=True)
        )
        sql = db.last_sql
        params = db.last_params
        assert "(accounts.id = $1)" in sql
        assert sql.endswith("FOR UPDATE SKIP LOCKED")
        # Lock clause adds no params.
        assert params == [42]

    async def test_lock_with_join_and_of_clause(self):
        """FOR_UPDATE OF restricts locking to a single table in a multi-table
        join — typical pattern when joining a lookup table just for projection."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, AccountTable.name, LogTable.message)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .FOR_UPDATE(of=LogTable, nowait=True)
        )
        sql = db.last_sql
        assert "INNER JOIN log_entries" in sql
        assert sql.endswith("FOR UPDATE OF log_entries NOWAIT")


class TestLockOfValidation:
    """S37: FOR_UPDATE/FOR_SHARE OF must name the FROM table or a joined
    table.  An unrelated table was a runtime PG error surfacing only at
    execution; reject it client-side, consistent with the nowait/skip_locked
    guard."""

    @pytest.mark.parametrize("verb", ["FOR_UPDATE", "FOR_SHARE"])
    async def test_of_cte_rejected(self, verb):
        """PG raises "FOR UPDATE cannot be applied to a WITH query" for a
        CTE named in OF, whether it is the FROM source or a joined one."""
        db = FakeDB(rows=[])
        c = cygnet.cte("c", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        with pytest.raises(TypeError, match="cannot name a CTE"):
            getattr(cygnet.SELECT(db, c.id).FROM(c), verb)(of=c)
        with pytest.raises(TypeError, match="cannot name a CTE"):
            getattr(
                cygnet.SELECT(db, AccountTable.id)
                .FROM(AccountTable)
                .JOIN(c, ON=AccountTable.id == c.id),
                verb,
            )(of=[AccountTable, c])

    async def test_of_lateral_accepted(self):
        """PG accepts OF naming a LATERAL subquery (it is not a WITH
        query), so the CTE rejection must not catch Lateral."""
        db = FakeDB(rows=[])
        recent = cygnet.lateral(
            "recent",
            cygnet.SELECT(db, LogTable.message)
            .FROM(LogTable)
            .WHERE(LogTable.account_id == AccountTable.id),
            columns=["message"],
        )
        sql, _ = (
            cygnet.SELECT(db, AccountTable.name, recent.message)
            .FROM(AccountTable)
            .JOIN_LATERAL(recent, ON=cygnet.lit(True))
            .FOR_UPDATE(of=recent)
        ).sql()
        assert sql.endswith("FOR UPDATE OF recent")

    async def test_of_unjoined_table_raises(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="not the FROM table or a joined table"):
            (
                cygnet.SELECT(db, AccountTable.name)
                .FROM(AccountTable)
                .FOR_UPDATE(of=LogTable)
            ).sql()

    def test_of_unjoined_qualified_table_names_both_forms(self):
        """#129.4: the error shows the qualified name when it differs."""
        with pytest.raises(ValueError, match=r"references 'nodes' \(audit\.nodes\)"):
            (
                cygnet.SELECT(FakeDB(), AccountTable.name)
                .FROM(AccountTable)
                .FOR_UPDATE(of=AuditNodeTable)
            ).sql()

    def test_of_unjoined_plain_table_names_once(self):
        with pytest.raises(ValueError) as ei:
            (
                cygnet.SELECT(FakeDB(), AccountTable.name)
                .FROM(AccountTable)
                .FOR_UPDATE(of=LogTable)
            ).sql()
        assert "references 'log_entries', which" in str(ei.value)

    async def test_of_joined_table_ok(self):
        db = FakeDB(rows=[])
        sql, _ = (
            cygnet.SELECT(db, AccountTable.name, LogTable.message)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .FOR_UPDATE(of=LogTable)
        ).sql()
        assert "FOR UPDATE OF log_entries" in sql

    async def test_of_from_table_ok(self):
        db = FakeDB(rows=[])
        sql, _ = (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .FOR_UPDATE(of=AccountTable)
        ).sql()
        assert "FOR UPDATE OF accounts" in sql


# --- #92: OF emits PG's reference name, never a schema-qualified one --------


@dataclasses.dataclass
@cygnet.table("audit.nodes")
class AuditNode:
    id: Annotated[int, DBKey]


AuditNodeTable = cygnet.Table(AuditNode)


class TestLockOfReferenceName:
    def test_schema_qualified_table_emits_bare_name(self):
        # PG: "FOR UPDATE must specify unqualified relation names".
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(AuditNodeTable)
            .FOR_UPDATE(of=AuditNodeTable)
            .sql()
        )
        assert sql == "SELECT audit.nodes.id FROM audit.nodes FOR UPDATE OF nodes"

    def test_aliased_schema_qualified_table_emits_alias(self):
        a = AuditNodeTable.AS("n")
        sql, _ = cygnet.SELECT(FakeDB()).FROM(a).FOR_SHARE(of=a).sql()
        assert sql.endswith("FROM audit.nodes AS n FOR SHARE OF n")


# --- #117: OF is matched to FROM/JOIN by reference name, and must be unique --


@dataclasses.dataclass
@cygnet.table("nodes")
class PlainNode:
    id: Annotated[int, DBKey]


PlainNodeTable = cygnet.Table(PlainNode)

# Two names equal in their first 63 bytes: PG truncates both to one identifier.
_LONG = "n" * 63


@dataclasses.dataclass
@cygnet.table(_LONG + "_a")
class LongA:
    id: Annotated[int, DBKey]


@dataclasses.dataclass
@cygnet.table(_LONG + "_b")
class LongB:
    id: Annotated[int, DBKey]


class TestLockOfMatchesByReferenceName:
    def test_unqualified_namesake_accepted_against_qualified_from(self):
        # PG resolves OF by reference name alone, so OF nodes locks the one
        # FROM item named "nodes", here audit.nodes.
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(AuditNodeTable)
            .FOR_UPDATE(of=PlainNodeTable)
            .sql()
        )
        assert sql == "SELECT audit.nodes.id FROM audit.nodes FOR UPDATE OF nodes"

    def test_names_equal_past_63_bytes_match(self):
        sql, _ = (
            cygnet.SELECT(FakeDB(), cygnet.Table(LongA).id)
            .FROM(cygnet.Table(LongA))
            .FOR_UPDATE(of=cygnet.Table(LongB))
            .sql()
        )
        assert sql.endswith(f"FOR UPDATE OF {_LONG}_b")

    @pytest.mark.parametrize("target", [AuditNodeTable, PlainNodeTable])
    def test_of_matching_two_entries_raises(self, target):
        # audit.nodes and nodes both occupy "nodes"; PG would silently lock
        # only the first of them.
        qualified = f" ({target._sql_name})" if target is AuditNodeTable else ""
        with pytest.raises(
            ValueError,
            match=rf"references 'nodes'{re.escape(qualified)}, which matches 2 "
            r"FROM/JOIN entries.*AS\(",
        ):
            (
                cygnet.SELECT(FakeDB())
                .FROM(AuditNodeTable)
                .JOIN(PlainNodeTable, ON=AuditNodeTable.id == PlainNodeTable.id)
                .FOR_UPDATE(of=target)
                .sql()
            )

    def test_aliasing_one_entry_resolves_ambiguity(self):
        n = PlainNodeTable.AS("n")
        sql, _ = (
            cygnet.SELECT(FakeDB(), AuditNodeTable.id)
            .FROM(AuditNodeTable)
            .JOIN(n, ON=AuditNodeTable.id == n.id)
            .FOR_UPDATE(of=AuditNodeTable)
            .sql()
        )
        assert sql.endswith(
            "INNER JOIN nodes AS n ON audit.nodes.id = n.id FOR UPDATE OF nodes"
        )

    def test_alias_hides_table_name(self):
        # FROM audit.nodes AS n occupies only "n"; PG rejects OF nodes.
        a = AuditNodeTable.AS("n")
        with pytest.raises(ValueError, match="not the FROM table or a joined table"):
            cygnet.SELECT(FakeDB()).FROM(a).FOR_UPDATE(of=PlainNodeTable).sql()
