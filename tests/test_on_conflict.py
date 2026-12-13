# test_on_conflict.py — Unit tests for the ON CONFLICT clause family on
# InsertBuilder.  Covers SQL generation, the empty-RETURNING semantics
# split (raises without ON CONFLICT, returns None with it), and the
# scope restriction that ON CONFLICT only pairs with single-row VALUES.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import AppKey
from cygnet.builders import _OnConflictSpec
from tests.conftest import Account, AccountTable, Event, EventTable, FakeDB


@dataclasses.dataclass
@cygnet.table("tk")
class Counter:
    id: Annotated[str, AppKey]
    hits: int


CounterTable = cygnet.Table(Counter)


class TestOnConflictRender:
    async def test_do_nothing_no_target(self):
        """`ON CONFLICT_DO_NOTHING` shorthand: no target, no action body —
        any conflict on any unique constraint is silently skipped."""
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT_DO_NOTHING()
        )
        assert db.last_sql == (
            "INSERT INTO accounts (name, email) VALUES ($1, $2) "
            "ON CONFLICT DO NOTHING RETURNING id"
        )
        # No target parens between ON CONFLICT and DO NOTHING.
        assert "ON CONFLICT (" not in db.last_sql
        # RETURNING still emitted on DBKey models.
        assert "RETURNING id" in db.last_sql

    async def test_do_nothing_with_column_target(self):
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_NOTHING()
        )
        assert "ON CONFLICT (email) DO NOTHING" in db.last_sql

    async def test_do_nothing_with_constraint_target(self):
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT_CONSTRAINT("uq_accounts_email")
            .DO_NOTHING()
        )
        assert "ON CONFLICT ON CONSTRAINT uq_accounts_email DO NOTHING" in db.last_sql

    async def test_do_update_with_kwargs(self):
        """DO UPDATE with literal values from kwargs: SET col = $N."""
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="Updated Fred")
        )
        sql = db.last_sql
        assert "ON CONFLICT (email) DO UPDATE SET name = " in sql
        # The new SET param is the LAST $N because VALUES params come first.
        assert "Updated Fred" in db.last_params
        # The Updated Fred kwarg should be the last bound param.
        assert db.last_params[-1] == "Updated Fred"

    async def test_do_update_from_excluded(self):
        """SET col = EXCLUDED.col for the listed columns — the
        save()-style "use the new row's value" upsert pattern."""
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE_FROM_EXCLUDED(AccountTable.name, AccountTable.email)
        )
        sql = db.last_sql
        assert "DO UPDATE SET name = EXCLUDED.name, email = EXCLUDED.email" in sql

    async def test_multi_column_target(self):
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT(AccountTable.name, AccountTable.email)
            .DO_NOTHING()
        )
        assert "ON CONFLICT (name, email) DO NOTHING" in db.last_sql

    async def test_param_numbering_continues_after_values(self):
        """DO UPDATE SET kwargs append params AFTER VALUES, so $N
        numbering stays monotonic across the whole statement."""
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="x", email="y")
        )
        sql = db.last_sql
        # VALUES has 2 params (name + email; id is DBKey-None and excluded);
        # DO UPDATE adds 2 more, so the SET clause should reference $3, $4.
        assert "DO UPDATE SET name = $3, email = $4" in sql


class TestOnConflictValidation:
    async def test_on_conflict_requires_columns(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one column"):
            cygnet.INSERT(db).INTO(AccountTable).ON_CONFLICT()

    async def test_on_conflict_and_constraint_mutually_exclusive(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="mutually exclusive"):
            cygnet.INSERT(db).INTO(AccountTable).ON_CONFLICT(
                AccountTable.email
            ).ON_CONFLICT_CONSTRAINT("uq")

    async def test_do_nothing_without_target_uses_shorthand(self):
        """DO_NOTHING without preceding ON_CONFLICT/ON_CONFLICT_CONSTRAINT
        suggests the user meant ON_CONFLICT_DO_NOTHING."""
        db = FakeDB()
        with pytest.raises(ValueError, match="ON_CONFLICT_DO_NOTHING"):
            cygnet.INSERT(db).INTO(AccountTable).DO_NOTHING()

    async def test_do_update_requires_target(self):
        """PG can't do DO UPDATE without knowing the conflict target."""
        db = FakeDB()
        with pytest.raises(ValueError, match="preceding ON_CONFLICT"):
            cygnet.INSERT(db).INTO(AccountTable).DO_UPDATE(name="x")

    async def test_do_update_requires_fields(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one field"):
            cygnet.INSERT(db).INTO(AccountTable).ON_CONFLICT(
                AccountTable.email
            ).DO_UPDATE()

    async def test_do_update_unknown_field_raises(self):
        """Same field validation as UPDATE/SET — typos are rejected
        client-side, not silently dropped."""
        db = FakeDB(rows=[(1,)])
        with pytest.raises(ValueError, match="Unknown field"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(Account(id=None, name="Fred", email="fred@example.com"))
                .ON_CONFLICT(AccountTable.email)
                .DO_UPDATE(nmae="typo")
            )

    async def test_do_update_from_excluded_requires_cols(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one column"):
            cygnet.INSERT(db).INTO(AccountTable).ON_CONFLICT(
                AccountTable.email
            ).DO_UPDATE_FROM_EXCLUDED()

    async def test_on_conflict_rejected_with_bulk_values(self):
        """BULK_VALUES + ON_CONFLICT is out of scope (initial pass);
        raise rather than emit potentially-incorrect SQL."""
        db = FakeDB(rows=[(1,)])
        accs = [Account(id=None, name="Fred", email="fred@example.com")]
        with pytest.raises(ValueError, match="not yet supported"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .BULK_VALUES(accs)
                .ON_CONFLICT_DO_NOTHING()
            )

    async def test_on_conflict_rejected_with_select(self):
        db = FakeDB(rows=[(1,)])
        source = cygnet.SELECT(db, AccountTable.name, AccountTable.email).FROM(
            AccountTable
        )
        with pytest.raises(ValueError, match="not yet supported"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .SELECT(source)
                .ON_CONFLICT_DO_NOTHING()
            )


class TestOnConflictRuntime:
    async def test_empty_returning_returns_none(self):
        """ON CONFLICT DO NOTHING on a row that already exists: PG
        returns no rows for RETURNING, and Cygnet returns None instead
        of raising (which is what plain INSERT does on empty RETURNING)."""
        # Empty rows simulates the conflict-skipped case.
        db = FakeDB(rows=[])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        result = await (
            cygnet.INSERT(db).INTO(AccountTable).VALUES(acc).ON_CONFLICT_DO_NOTHING()
        )
        assert result is None
        # The object's PK is left as None — caller can detect the skip.
        assert acc.id is None

    async def test_normal_insert_still_raises_on_empty_returning(self):
        """Without ON CONFLICT, an empty RETURNING is still a bug —
        the Phase 2 silent-failure rule remains in force."""
        db = FakeDB(rows=[])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        with pytest.raises(RuntimeError, match="produced no row"):
            await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)

    async def test_appkey_with_do_nothing(self):
        """AppKey models don't emit RETURNING, so the empty-RETURNING
        question doesn't apply.  Just verify the SQL renders correctly."""
        db = FakeDB()
        await (
            cygnet.INSERT(db)
            .INTO(EventTable)
            .VALUES(Event(id="e1", name="Launch"))
            .ON_CONFLICT(EventTable.id)
            .DO_NOTHING()
        )
        assert "ON CONFLICT (id) DO NOTHING" in db.last_sql
        assert "RETURNING" not in db.last_sql


class TestOnConflictActionClobber:
    """S35: re-setting the ON CONFLICT action is rejected, mirroring the
    second-call rejection on FOR_UPDATE/FOR_SHARE.  Chaining two terminal
    actions previously clobbered the first silently."""

    async def test_do_update_then_do_nothing_raises(self):
        b = (
            cygnet.INSERT(FakeDB(rows=[(1,)]))
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="f@x.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="x")
        )
        with pytest.raises(ValueError, match="action already set"):
            b.DO_NOTHING()

    async def test_do_nothing_then_do_update_raises(self):
        b = (
            cygnet.INSERT(FakeDB(rows=[(1,)]))
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="f@x.com"))
            .ON_CONFLICT_DO_NOTHING()
        )
        with pytest.raises(ValueError, match="action already set"):
            b.DO_UPDATE(name="x")

    async def test_single_action_still_works(self):
        """Sanity: a single action is fine — the guard fires only on a
        second one."""
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="Fred", email="f@x.com"))
            .ON_CONFLICT(AccountTable.email)
            .DO_NOTHING()
        )
        assert "ON CONFLICT (email) DO NOTHING" in db.last_sql


class TestDoUpdateRenderables:
    """#63.1: a DO_UPDATE value that is an expression renders in place (as
    UPDATE … SET does, ADR 0025) instead of being bound as a parameter."""

    def test_expression_value_renders_in_place(self):
        sql, params = (
            cygnet.INSERT(FakeDB())
            .INTO(CounterTable)
            .VALUES(Counter("a", 1))
            .ON_CONFLICT(CounterTable.id)
            .DO_UPDATE(hits=CounterTable.hits + 1)
            .sql()
        )
        assert sql == (
            "INSERT INTO tk (id, hits) VALUES ($1, $2) "
            "ON CONFLICT (id) DO UPDATE SET hits = tk.hits + $3"
        )
        assert params == ["a", 1, 1]

    def test_column_value_renders_qualified(self):
        sql, params = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name=AccountTable.email, email="x")
            .sql()
        )
        assert "DO UPDATE SET name = accounts.email, email = $3" in sql
        assert params == ["n", "e", "x"]


class TestOnConflictRequiresAction:
    """#63.2: a conflict target with no action used to be dropped silently,
    turning the statement into a plain INSERT."""

    def test_column_target_without_action_raises(self):
        b = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(AccountTable.email)
        )
        with pytest.raises(ValueError, match="requires an action"):
            b.sql()

    async def test_constraint_target_without_action_raises_on_await(self):
        db = FakeDB(rows=[(1,)])
        with pytest.raises(ValueError, match="requires an action"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(Account(id=None, name="n", email="e"))
                .ON_CONFLICT_CONSTRAINT("uq_accounts_email")
            )
        assert db.calls == []

    def test_target_only_with_bulk_values_hits_bulk_guard(self):
        b = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .BULK_VALUES([Account(id=None, name="n", email="e")])
            .ON_CONFLICT(AccountTable.email)
        )
        with pytest.raises(ValueError, match="not yet supported"):
            b.sql()

    def test_target_only_with_select_hits_select_guard(self):
        db = FakeDB()
        source = cygnet.SELECT(db, AccountTable.name, AccountTable.email).FROM(
            AccountTable
        )
        b = (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .SELECT(source)
            .ON_CONFLICT_CONSTRAINT("uq")
        )
        with pytest.raises(ValueError, match="not yet supported"):
            b.sql()


class TestOnConflictColumnsBelongToTarget:
    """#63.3: conflict-target and EXCLUDED columns must come from the INTO
    table; only their bare names are emitted, so a foreign column would
    silently name some other column (or none)."""

    def test_foreign_target_column_raises(self):
        b = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(EventTable.name)
            .DO_NOTHING()
        )
        with pytest.raises(ValueError, match="ON_CONFLICT target column 'name'"):
            b.sql()

    def test_foreign_excluded_column_raises(self):
        b = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE_FROM_EXCLUDED(EventTable.name)
        )
        with pytest.raises(ValueError, match="DO_UPDATE_FROM_EXCLUDED column 'name'"):
            b.sql()

    def test_aliased_view_of_target_model_is_accepted(self):
        # An alias shares the target's TableMeta; only the bare column name
        # is emitted, so it names the right column.
        a = AccountTable.AS("a")
        sql, _ = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(a.email)
            .DO_UPDATE_FROM_EXCLUDED(a.name)
            .sql()
        )
        assert "ON CONFLICT (email) DO UPDATE SET name = EXCLUDED.name" in sql


class TestOnConflictResidualErrors:
    """#73.2: error paths the builder methods cannot reach on their own
    (the spec invariants) or that only fire at render time (target and
    EXCLUDED columns are not type-checked when chained)."""

    def test_spec_update_without_set_values_raises(self):
        # The builder methods always supply one of the two, so only a
        # directly constructed spec can omit both.
        with pytest.raises(ValueError, match="requires SET values"):
            _OnConflictSpec(target=(AccountTable.email,), action="update")

    def test_spec_update_with_both_set_forms_raises(self):
        # Via the builder, _require_no_action rejects the second action
        # call first, so this invariant is only reachable on the spec.
        with pytest.raises(ValueError, match="mutually exclusive"):
            _OnConflictSpec(
                target=(AccountTable.email,),
                action="update",
                set_kwargs={"name": "x"},
                excluded_cols=(AccountTable.name,),
            )

    async def test_non_column_conflict_target_raises(self):
        db = FakeDB(rows=[(1,)])
        with pytest.raises(TypeError, match="ON_CONFLICT target must be a ColumnProxy"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(Account(id=None, name="Fred", email="f@example.com"))
                .ON_CONFLICT("email")
                .DO_NOTHING()
            )

    async def test_non_column_excluded_target_raises(self):
        db = FakeDB(rows=[(1,)])
        with pytest.raises(TypeError, match="DO_UPDATE_FROM_EXCLUDED target must be"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(Account(id=None, name="Fred", email="f@example.com"))
                .ON_CONFLICT(AccountTable.email)
                .DO_UPDATE_FROM_EXCLUDED("name")
            )


class TestDoUpdateWhere:
    """#115: WHERE after DO_UPDATE / DO_UPDATE_FROM_EXCLUDED sets PG's
    `ON CONFLICT ... DO UPDATE SET ... WHERE <cond>`; anywhere else on an
    INSERT it keeps #91's TypeError."""

    def test_where_after_do_update_renders_after_set(self):
        sql, params = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="x")
            .WHERE(AccountTable.name == "old")
            .sql()
        )
        # WHERE params number after the SET params and the clause sits
        # before RETURNING.
        assert sql == (
            "INSERT INTO accounts (name, email) VALUES ($1, $2) "
            "ON CONFLICT (email) DO UPDATE SET name = $3 "
            "WHERE (accounts.name = $4) RETURNING id"
        )
        assert params == ["n", "e", "x", "old"]

    def test_where_after_expression_set_numbers_after_set(self):
        sql, params = (
            cygnet.INSERT(FakeDB())
            .INTO(CounterTable)
            .VALUES(Counter("a", 1))
            .ON_CONFLICT(CounterTable.id)
            .DO_UPDATE(hits=CounterTable.hits + 10)
            .WHERE(CounterTable.hits < 100)
            .sql()
        )
        assert sql == (
            "INSERT INTO tk (id, hits) VALUES ($1, $2) "
            "ON CONFLICT (id) DO UPDATE SET hits = tk.hits + $3 "
            "WHERE (tk.hits < $4)"
        )
        assert params == ["a", 1, 10, 100]

    def test_where_after_do_update_from_excluded(self):
        sql, params = (
            cygnet.INSERT(FakeDB())
            .INTO(CounterTable)
            .VALUES(Counter("a", 1))
            .ON_CONFLICT(CounterTable.id)
            .DO_UPDATE_FROM_EXCLUDED(CounterTable.hits)
            .WHERE(CounterTable.hits < cygnet.lit("EXCLUDED.hits"))
            .sql()
        )
        assert sql == (
            "INSERT INTO tk (id, hits) VALUES ($1, $2) "
            "ON CONFLICT (id) DO UPDATE SET hits = EXCLUDED.hits "
            "WHERE (tk.hits < EXCLUDED.hits)"
        )
        assert params == ["a", 1]

    def test_where_with_constraint_target(self):
        sql, _ = (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
            .ON_CONFLICT_CONSTRAINT("uq_accounts_email")
            .DO_UPDATE(name="x")
            .WHERE(AccountTable.name == "old")
            .sql()
        )
        assert (
            "ON CONFLICT ON CONSTRAINT uq_accounts_email DO UPDATE SET name = $3 "
            "WHERE (accounts.name = $4)"
        ) in sql

    async def test_skipped_update_returns_none(self):
        # A false DO UPDATE WHERE skips the row, so RETURNING is empty; that
        # is a normal ON CONFLICT outcome, not a driver fault.
        db = FakeDB(rows=[])
        acc = Account(id=None, name="n", email="e")
        result = await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(acc)
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="x")
            .WHERE(AccountTable.name == "old")
        )
        assert result is None
        assert acc.id is None

    def _base(self):
        return (
            cygnet.INSERT(FakeDB())
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="n", email="e"))
        )

    def test_where_without_on_conflict_keeps_91_error(self):
        with pytest.raises(TypeError, match="INSERT has no WHERE"):
            self._base().WHERE(AccountTable.id == 1)

    def test_where_after_target_only_keeps_91_error(self):
        b = self._base().ON_CONFLICT(AccountTable.email)
        with pytest.raises(TypeError, match="INSERT has no WHERE"):
            b.WHERE(AccountTable.id == 1)

    def test_where_before_action_hints_at_order(self):
        """#129.2: ON_CONFLICT().WHERE().DO_UPDATE() names the ordering rule."""
        b = self._base().ON_CONFLICT(AccountTable.email)
        with pytest.raises(
            TypeError,
            match=(
                r"INSERT has no WHERE.*only after DO_UPDATE / DO_UPDATE_FROM.*"
                r"\.ON_CONFLICT\(\.\.\.\)\.DO_UPDATE\(\.\.\.\)\.WHERE\(\.\.\.\)"
            ),
        ):
            b.WHERE(AccountTable.id == 1)

    def test_where_with_no_conflict_clause_has_no_order_hint(self):
        with pytest.raises(TypeError) as ei:
            self._base().WHERE(AccountTable.id == 1)
        assert "only after DO_UPDATE" not in str(ei.value)

    def test_where_after_do_nothing_keeps_91_error(self):
        b = self._base().ON_CONFLICT(AccountTable.email).DO_NOTHING()
        with pytest.raises(TypeError, match="INSERT has no WHERE"):
            b.WHERE(AccountTable.id == 1)

    def test_where_after_shorthand_do_nothing_keeps_91_error(self):
        b = self._base().ON_CONFLICT_DO_NOTHING()
        with pytest.raises(TypeError, match="INSERT has no WHERE"):
            b.WHERE(AccountTable.id == 1)

    def test_second_where_raises(self):
        b = (
            self._base()
            .ON_CONFLICT(AccountTable.email)
            .DO_UPDATE(name="x")
            .WHERE(AccountTable.name == "a")
        )
        with pytest.raises(ValueError, match="DO UPDATE WHERE already set"):
            b.WHERE(AccountTable.name == "b")

    def test_plain_value_rejected(self):
        b = self._base().ON_CONFLICT(AccountTable.email).DO_UPDATE(name="x")
        with pytest.raises(TypeError, match="DO UPDATE WHERE expects SQL"):
            b.WHERE(True)  # type: ignore[arg-type]

    def test_all_sentinel_rejected(self):
        b = self._base().ON_CONFLICT(AccountTable.email).DO_UPDATE(name="x")
        with pytest.raises(TypeError, match="DO UPDATE WHERE expects SQL"):
            b.WHERE(cygnet.all)

    def test_spec_rejects_update_where_without_update_action(self):
        with pytest.raises(ValueError, match="requires DO_UPDATE"):
            _OnConflictSpec(
                target=(AccountTable.email,),
                action="nothing",
                update_where=AccountTable.name == "a",
            )

    def test_spec_rejects_non_renderable_update_where(self):
        with pytest.raises(TypeError, match="DO UPDATE WHERE expects SQL"):
            _OnConflictSpec(
                target=(AccountTable.email,),
                action="update",
                set_kwargs={"name": "x"},
                update_where=5,
            )
