# test_builders.py — Tests for SQL generation and execution across all builders.
#
# Each test class targets a SQL verb (SELECT, INSERT, UPDATE, DELETE, TRUNCATE)
# or a cross-cutting concern (literals, .sql(), create, save, get, operators).
# Tests use FakeDB to capture the generated SQL and params without hitting a
# database — the integration tests in tests/integration/ cover real PostgreSQL.

from __future__ import annotations

import dataclasses
from typing import Annotated, Any

import pytest

import cygnet
from cygnet.annotations import AppKey, DBKey
from tests.conftest import (
    Account,
    AccountTable,
    DefaultsFakeDB,
    Event,
    EventTable,
    FakeDB,
    LogTable,
    TaggedAccount,
    TaggedTable,
)


@dataclasses.dataclass
class Customer:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
class Order:
    id: Annotated[int, DBKey]
    customer_id: Annotated[int, cygnet.ForeignKey(Customer)]
    amount: float


CustomerTable = cygnet.Table(Customer)
OrderTable = cygnet.Table(Order)


class TestSelectSQL:
    async def test_simple_select_all(self):
        db = FakeDB(rows=[(1, "Fred", "fred@example.com")])
        await cygnet.SELECT(db).FROM(AccountTable)
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts"
        )

    async def test_select_with_where(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).WHERE(AccountTable.name == "Fred")
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (accounts.name = $1)"
        )
        assert db.last_params == ["Fred"]

    async def test_select_multiple_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.name == "Fred")
            .WHERE(AccountTable.id > 5)
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts "
            "WHERE (accounts.name = $1) AND (accounts.id > $2)"
        )
        assert db.last_params == ["Fred", 5]

    async def test_select_columnar(self):
        db = FakeDB(rows=[(1, "Fred")])
        await cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(AccountTable)
        assert db.last_sql == "SELECT accounts.id, accounts.name FROM accounts"

    async def test_inner_join(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert "INNER JOIN log_entries ON" in db.last_sql

    async def test_left_join(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert "LEFT JOIN log_entries ON" in db.last_sql

    async def test_right_join(self):
        """S19: RIGHT JOIN emits PG's RIGHT JOIN syntax with the right-side
        table preserved.  Mostly redundant with LEFT_JOIN swapping the
        FROM table, but useful when the FROM anchor is fixed."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .RIGHT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert "RIGHT JOIN log_entries ON" in db.last_sql

    async def test_full_join(self):
        """S19: FULL JOIN (full outer join) — every row of both sides
        preserved; unmatched side yields NULL."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .FULL_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert "FULL JOIN log_entries ON" in db.last_sql

    async def test_aliased_from_renders_as_clause(self):
        """T.AS('alias') puts `tablename AS alias` in FROM and uses the
        alias on the left of the dot for column refs."""
        db = FakeDB(rows=[])
        AT = AccountTable.AS("a1")
        await cygnet.SELECT(db).FROM(AT).WHERE(AT.name == "Fred")
        assert "FROM accounts AS a1" in db.last_sql
        assert "a1.name = $1" in db.last_sql
        # The unaliased AccountTable must be unaffected — aliasing returns
        # a fresh proxy, never mutates the canonical one.
        assert "accounts.name" not in db.last_sql

    async def test_aliased_self_join_disambiguates_columns(self):
        """The motivating case: joining the same table twice via aliases
        produces non-ambiguous column references that PG can parse."""
        db = FakeDB(rows=[])
        L1 = LogTable.AS("l1")
        L2 = LogTable.AS("l2")
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(L1, ON=AccountTable.id == L1.account_id)
            .JOIN(L2, ON=AccountTable.id == L2.account_id)
        )
        sql = db.last_sql
        assert "INNER JOIN log_entries AS l1 ON" in sql
        assert "INNER JOIN log_entries AS l2 ON" in sql
        # Both joins should produce ON clauses scoped to their alias —
        # the unaliased "log_entries.account_id" must not appear.
        assert "log_entries.account_id" not in sql
        assert "l1.account_id" in sql
        assert "l2.account_id" in sql

    async def test_alias_is_not_cached(self):
        """Aliased proxies must not poison the singleton cache used for the
        canonical Table(cls) lookup."""
        AT1 = AccountTable.AS("x")
        AT2 = AccountTable.AS("y")
        # Each .AS() returns a fresh proxy (different aliases produce
        # different objects).
        assert AT1 is not AT2
        # The canonical proxy is unaffected — Table(Account) still returns
        # the same singleton across calls.
        assert cygnet.Table(Account) is AccountTable
        # And the canonical proxy has no alias.
        assert AccountTable._alias is None

    async def test_order_by_asc(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(AccountTable.name)
        assert db.last_sql.endswith("ORDER BY accounts.name ASC")

    async def test_order_by_desc(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(AccountTable.name, DESC=True)
        )
        assert db.last_sql.endswith("ORDER BY accounts.name DESC")

    async def test_limit(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).LIMIT(10)
        assert db.last_sql.endswith("LIMIT 10")

    async def test_group_by_requires_columns(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="GROUP_BY requires explicit"):
            cygnet.SELECT(db).FROM(AccountTable).GROUP_BY(AccountTable.name)

    async def test_group_by(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .GROUP_BY(AccountTable.name)
        )
        assert "GROUP BY accounts.name" in db.last_sql

    async def test_clause_order(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .GROUP_BY(AccountTable.name)
            .ORDER_BY(AccountTable.name)
            .LIMIT(5)
        )
        sql = db.last_sql
        assert sql.index("GROUP BY") < sql.index("ORDER BY") < sql.index("LIMIT")

    async def test_multiple_where_exact_sql(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.name == "Fred")
            .WHERE(AccountTable.id > 5)
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts "
            "WHERE (accounts.name = $1) AND (accounts.id > $2)"
        )

    async def test_multiple_order_by_columns(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(AccountTable.name, AccountTable.id)
        )
        assert db.last_sql.endswith("ORDER BY accounts.name ASC, accounts.id ASC")

    async def test_join_on_renders_column_refs(self):
        """JOIN ON should render column references, not parameter placeholders."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        )
        assert "ON accounts.id = log_entries.account_id" in db.last_sql
        assert db.last_params == []

    async def test_select_with_all(self):
        """SELECT with WHERE(cygnet.all) works — just omits WHERE clause."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).WHERE(cygnet.all)
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts"
        )
        assert db.last_params == []

    async def test_select_all_mixed_with_real_predicate_raises(self):
        """SELECT must reject cygnet.all combined with a real predicate, the
        same rule UPDATE/DELETE enforce.  Previously the _All sentinel was
        silently filtered out and the real predicate ran alone."""
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="cygnet.all cannot be combined"):
            await (
                cygnet.SELECT(db)
                .FROM(AccountTable)
                .WHERE(cygnet.all)
                .WHERE(AccountTable.id == 1)
            )

    async def test_select_without_from_raises(self):
        """Awaiting a SELECT without FROM must raise a clear ValueError, not
        the AttributeError-on-NoneType the user used to see."""
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="SELECT requires FROM"):
            await cygnet.SELECT(db)

    async def test_limit_rejects_negative(self):
        """LIMIT(-N) must fail at the call site, not in PostgreSQL."""
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="LIMIT must be non-negative"):
            cygnet.SELECT(db).FROM(AccountTable).LIMIT(-1)

    async def test_offset(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).LIMIT(10).OFFSET(20)
        assert db.last_sql.endswith("LIMIT 10 OFFSET 20")

    async def test_offset_rejects_negative(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="OFFSET must be non-negative"):
            cygnet.SELECT(db).FROM(AccountTable).OFFSET(-1)

    async def test_distinct(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).DISTINCT()
        assert db.last_sql.startswith("SELECT DISTINCT ")

    async def test_having(self):
        """HAVING follows GROUP BY and ANDs across chained calls."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .GROUP_BY(AccountTable.name)
            .HAVING(cygnet.lit("count(*) > 1"))
        )
        assert "GROUP BY accounts.name" in db.last_sql
        assert "HAVING (count(*) > 1)" in db.last_sql
        idx_group = db.last_sql.index("GROUP BY")
        idx_having = db.last_sql.index("HAVING")
        assert idx_having > idx_group

    async def test_having_rejects_cygnet_all(self):
        """S3: cygnet.all is for WHERE on UPDATE/DELETE — "all aggregate
        groups" isn't a meaningful HAVING.  Pre-S3 the sentinel silently
        rendered through; now it raises at builder time."""
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="HAVING does not accept cygnet.all"):
            cygnet.SELECT(db, AccountTable.name).FROM(AccountTable).GROUP_BY(
                AccountTable.name
            ).HAVING(cygnet.all)


class TestLiteralSQL:
    async def test_lit_in_where(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).WHERE(cygnet.lit("id > 10"))
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (id > 10)"
        )
        assert db.last_params == []

    async def test_lit_combined_with_predicate(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.name == "Fred")
            .WHERE(cygnet.lit("email IS NOT NULL"))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts "
            "WHERE (accounts.name = $1) AND (email IS NOT NULL)"
        )
        assert db.last_params == ["Fred"]

    async def test_lit_in_select_columns(self):
        db = FakeDB(rows=[("Fred", 1)])
        await cygnet.SELECT(db, AccountTable.name, cygnet.lit("1 AS one")).FROM(
            AccountTable
        )
        assert db.last_sql == "SELECT accounts.name, 1 AS one FROM accounts"
        assert db.last_params == []

    async def test_lit_only_select(self):
        db = FakeDB(rows=[(5,)])
        await cygnet.SELECT(db, cygnet.lit("COUNT(*)")).FROM(AccountTable)
        assert db.last_sql == "SELECT COUNT(*) FROM accounts"
        assert db.last_params == []

    async def test_lit_in_order_by(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(cygnet.lit("created_at DESC"))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts ORDER BY created_at DESC"
        )
        assert db.last_params == []

    async def test_lit_in_order_by_with_desc_appends_desc(self):
        """#70.1: an explicit DESC on a Literal sort key must not be dropped;
        dropping it silently reversed the requested order."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(cygnet.lit("name"), DESC=True)
        )
        assert db.last_sql.endswith(" ORDER BY name DESC")

    async def test_lit_in_order_by_default_has_no_suffix(self):
        """#70.1: only the implicit ASC is suppressed for a Literal, so a
        literal carrying its own direction still renders verbatim."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(cygnet.lit("name"))
        assert db.last_sql.endswith(" ORDER BY name")

    async def test_is_null_in_order_by_with_desc_applies_direction(self):
        """ORDER_BY with a SuffixOp and DESC=True must append DESC.

        Realistic case: NULLs-first ordering via `(col IS NULL) DESC`.  The
        previous implementation only appended ASC/DESC to ColumnProxy
        instances, silently dropping the direction for is_null/ops/op
        expressions.
        """
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(cygnet.is_null(AccountTable.name), DESC=True)
        )
        assert db.last_sql.endswith("ORDER BY accounts.name IS NULL DESC")

    @pytest.mark.parametrize(
        ("desc", "nulls", "suffix"),
        [
            (False, "FIRST", "ASC NULLS FIRST"),
            (False, "LAST", "ASC NULLS LAST"),
            (True, "FIRST", "DESC NULLS FIRST"),
            (True, "LAST", "DESC NULLS LAST"),
            (True, None, "DESC"),
        ],
    )
    async def test_order_by_nulls_renders_canonical_direction(
        self, desc, nulls, suffix
    ):
        """#114.a: ORDER_BY(NULLS=...) adds NULLS FIRST/LAST after the direction."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(AccountTable.name, AccountTable.id, DESC=desc, NULLS=nulls)
        )
        assert db.last_sql.endswith(
            f"ORDER BY accounts.name {suffix}, accounts.id {suffix}"
        )

    async def test_order_by_nulls_on_literal_appends_direction(self):
        """#114.a: NULLS is explicit, so a Literal sort key gets the full
        direction appended (only the bare implicit ASC is suppressed)."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(cygnet.lit("name"), NULLS="LAST")
        )
        assert db.last_sql.endswith(" ORDER BY name ASC NULLS LAST")

    @pytest.mark.parametrize(
        "bad", ["first", "Last", " LAST", "LAST ", "MIDDLE", "", "NULLS LAST"]
    )
    async def test_order_by_nulls_off_grammar_raises(self, bad):
        db = FakeDB(rows=[])
        builder = cygnet.SELECT(db).FROM(AccountTable)
        with pytest.raises(ValueError, match="NULLS"):
            builder.ORDER_BY(AccountTable.name, NULLS=bad)
        assert builder._order == []

    @pytest.mark.parametrize("bad", ["no", "", 0, 1, 0.0, None, ("DESC",)])
    async def test_order_by_desc_non_bool_raises(self, bad):
        """#129.1: DESC is strictly bool; "no" used to sort descending."""
        db = FakeDB(rows=[])
        builder = cygnet.SELECT(db).FROM(AccountTable)
        with pytest.raises(TypeError, match="ORDER_BY DESC must be a bool"):
            builder.ORDER_BY(AccountTable.name, DESC=bad)
        assert builder._order == []

    @pytest.mark.parametrize("bad", [1, True, b"LAST", ("LAST",)])
    async def test_order_by_nulls_non_str_raises(self, bad):
        db = FakeDB(rows=[])
        builder = cygnet.SELECT(db).FROM(AccountTable)
        with pytest.raises(TypeError, match=r"ORDER_BY NULLS must be"):
            builder.ORDER_BY(AccountTable.name, NULLS=bad)

    async def test_order_by_nulls_str_subclass_renders_plain_text(self):
        """The rendered suffix comes from cygnet's own constants, never from
        the caller's object, so a str subclass cannot smuggle SQL in."""

        class Shifty(str):
            def __str__(self):
                return "LAST; DROP TABLE accounts"

            __format__ = None  # type: ignore[assignment]

        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .ORDER_BY(AccountTable.name, NULLS=Shifty("LAST"))
        )
        assert db.last_sql.endswith("ORDER BY accounts.name ASC NULLS LAST")

    async def test_order_by_foreign_direction_flag_does_not_opt_out(self):
        """#114.c: only a genuine Literal skips the implicit ASC; a foreign
        renderable carrying the old duck-typed attribute gets the suffix."""

        class Foreign:
            _renders_own_direction = True

            def render_sql(self, params):
                return "x"

        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(AccountTable).ORDER_BY(Foreign())
        assert db.last_sql.endswith(" ORDER BY x ASC")

    async def test_lit_in_group_by(self):
        db = FakeDB(rows=[("Fred", 3)])
        await (
            cygnet.SELECT(db, AccountTable.name, cygnet.lit("COUNT(*) AS cnt"))
            .FROM(AccountTable)
            .GROUP_BY(cygnet.lit("name"))
        )
        assert "GROUP BY name" in db.last_sql
        assert db.last_params == []


class TestInsertSQL:
    async def test_insert_from_object(self):
        db = FakeDB(rows=[(42,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
        # id must be absent from the column list but present in RETURNING
        col_list = db.last_sql.split("VALUES")[0]
        assert "id" not in col_list
        assert "RETURNING id" in db.last_sql
        assert acc.id == 42

    async def test_insert_from_kwargs(self):
        db = FakeDB(rows=[(1,)])
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(name="Fred", email="fred@example.com")
        )
        assert "name" in db.last_sql
        assert "email" in db.last_sql
        assert "RETURNING id" in db.last_sql

    async def test_insert_appkey_none_raises(self):
        db = FakeDB()
        ev = Event(id=None, name="Launch")
        with pytest.raises(ValueError, match="AppKey"):
            await cygnet.INSERT(db).INTO(EventTable).VALUES(ev)

    async def test_insert_appkey_with_value(self):
        db = FakeDB(rows=[])
        ev = Event(id="evt-123", name="Launch")
        await cygnet.INSERT(db).INTO(EventTable).VALUES(ev)
        assert "evt-123" in db.last_params
        assert "RETURNING" not in db.last_sql

    async def test_insert_column_rename(self):
        """INSERT should use the DB column name, not the Python attr name."""
        db = FakeDB(rows=[(1,)])
        obj = TaggedAccount(account_id=None, tag="vip")
        await cygnet.INSERT(db).INTO(TaggedTable).VALUES(obj)
        assert "tag_name" in db.last_sql
        assert "tag" not in db.last_sql.split("(")[1].split("tag_name")[0]

    async def test_insert_explicit_dbkey_value(self):
        """Inserting a DBKey with an explicit (non-None) value includes it."""
        db = FakeDB(rows=[(42,)])
        acc = Account(id=42, name="Fred", email="fred@example.com")
        await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
        assert 42 in db.last_params

    async def test_values_obj_and_kwargs_raises(self):
        """Supplying both obj and kwargs raises — pick one."""
        db = FakeDB(rows=[(1,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        with pytest.raises(ValueError, match="either an object or kwargs"):
            cygnet.INSERT(db).INTO(AccountTable).VALUES(acc, name="Wilma")

    async def test_values_unknown_kwarg_raises(self):
        """A typo'd kwarg is rejected up front, not silently dropped."""
        db = FakeDB(rows=[(1,)])
        with pytest.raises(ValueError, match="Unknown field"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(nmae="Fred", email="fred@example.com")
            )

    async def test_bulk_values_emits_multi_row_insert(self):
        """BULK_VALUES emits a single INSERT with one VALUES tuple per object."""
        db = FakeDB(rows=[(1,), (2,), (3,)])
        accs = [
            Account(id=None, name="Fred", email="fred@example.com"),
            Account(id=None, name="Wilma", email="wilma@example.com"),
            Account(id=None, name="Barney", email="barney@example.com"),
        ]
        result = await cygnet.INSERT(db).INTO(AccountTable).BULK_VALUES(accs)
        assert "VALUES ($1, $2), ($3, $4), ($5, $6)" in db.last_sql
        assert "RETURNING id" in db.last_sql
        # Each object's PK should be populated in input order.
        assert accs[0].id == 1
        assert accs[1].id == 2
        assert accs[2].id == 3
        assert result == [1, 2, 3]

    async def test_bulk_values_empty_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one object"):
            cygnet.INSERT(db).INTO(AccountTable).BULK_VALUES([])

    async def test_bulk_values_wrong_type_raises(self):
        @dataclasses.dataclass
        class NotAccount:
            id: Annotated[int, DBKey]
            x: str

        db = FakeDB(rows=[(1,)])
        with pytest.raises(TypeError, match="expected Account"):
            await (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .BULK_VALUES([NotAccount(id=None, x="oops")])
            )

    async def test_bulk_values_with_appkey_no_returning(self):
        db = FakeDB()
        events = [
            Event(id="e1", name="Launch"),
            Event(id="e2", name="Liftoff"),
        ]
        result = await cygnet.INSERT(db).INTO(EventTable).BULK_VALUES(events)
        assert "VALUES ($1, $2), ($3, $4)" in db.last_sql
        assert "RETURNING" not in db.last_sql
        assert result is None

    async def test_bulk_values_combined_with_values_raises(self):
        db = FakeDB(rows=[(1,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        with pytest.raises(ValueError, match="cannot combine"):
            cygnet.INSERT(db).INTO(AccountTable).VALUES(acc).BULK_VALUES([acc])

    async def test_bulk_values_returning_count_mismatch_raises(self):
        # Adapter returned only 1 row for 2 objects — surfaces as RuntimeError.
        db = FakeDB(rows=[(1,)])
        accs = [
            Account(id=None, name="Fred", email="fred@example.com"),
            Account(id=None, name="Wilma", email="wilma@example.com"),
        ]
        with pytest.raises(RuntimeError, match="expected 2 RETURNING rows"):
            await cygnet.INSERT(db).INTO(AccountTable).BULK_VALUES(accs)

    async def test_insert_select_basic(self):
        """INSERT INTO target (cols) SELECT cols FROM source — column names
        inferred from the source's ColumnProxy projection."""
        db = FakeDB(rows=[(1,), (2,)])
        # Pretend we're cloning rows: SELECT name, email FROM accounts
        # → INSERT INTO accounts (name, email) SELECT name, email FROM accounts
        source = cygnet.SELECT(db, AccountTable.name, AccountTable.email).FROM(
            AccountTable
        )
        result = await cygnet.INSERT(db).INTO(AccountTable).SELECT(source)
        assert (
            "INSERT INTO accounts (name, email) "
            "SELECT accounts.name, accounts.email FROM accounts" in db.last_sql
        )
        assert "RETURNING id" in db.last_sql
        assert result == [1, 2]

    async def test_insert_select_with_explicit_columns(self):
        """User-supplied column list aligns with the source projection."""
        db = FakeDB(rows=[])
        source = cygnet.SELECT(
            db, cygnet.fn("upper")(AccountTable.name), AccountTable.email
        ).FROM(AccountTable)
        await (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .SELECT(source, columns=["name", "email"])
        )
        assert (
            "INSERT INTO accounts (name, email) "
            "SELECT upper(accounts.name), accounts.email FROM accounts" in db.last_sql
        )

    async def test_insert_select_column_inference_fails_on_opaque(self):
        """Source projecting fn() / lit() can't be inferred — must pass columns."""
        db = FakeDB(rows=[])
        source = cygnet.SELECT(db, cygnet.fn("count")(AccountTable.id)).FROM(
            AccountTable
        )
        with pytest.raises(ValueError, match="can't infer a target column"):
            await cygnet.INSERT(db).INTO(AccountTable).SELECT(source)

    async def test_insert_select_unknown_column_raises(self):
        db = FakeDB(rows=[])
        source = cygnet.SELECT(db, AccountTable.id).FROM(AccountTable)
        with pytest.raises(ValueError, match="Unknown columns"):
            await cygnet.INSERT(db).INTO(AccountTable).SELECT(source, columns=["nope"])

    async def test_insert_select_combined_with_values_raises(self):
        db = FakeDB(rows=[])
        source = cygnet.SELECT(db, AccountTable.id).FROM(AccountTable)
        with pytest.raises(ValueError, match="cannot combine"):
            (
                cygnet.INSERT(db)
                .INTO(AccountTable)
                .VALUES(name="x", email="y")
                .SELECT(source)
            )

    async def test_insert_select_param_numbering(self):
        """Inner SELECT's bind params are emitted before INSERT's column
        list (which has none of its own), so $N starts at 1 in the inner."""
        db = FakeDB(rows=[])
        source = (
            cygnet.SELECT(db, AccountTable.name, AccountTable.email)
            .FROM(AccountTable)
            .WHERE(AccountTable.id > 100)
        )
        await cygnet.INSERT(db).INTO(AccountTable).SELECT(source)
        assert "WHERE (accounts.id > $1)" in db.last_sql
        assert db.last_params == [100]


# ── DEFAULT-aware column omission ────────────────────────────────────────────
#
# PostgreSQL's `DEFAULT` clause only fires when the column is *absent* from
# the INSERT column list — sending an explicit `NULL` parameter suppresses
# it.  Cygnet historically emitted every non-DBKey-None field, so columns
# like `moved_at TIMESTAMPTZ DEFAULT now()` always landed as NULL and the
# schema default never fired.  The fix:
#
#   1. If the db adapter exposes an async `column_defaults(table_name)`
#      method, Cygnet calls it on the first INSERT against that table
#      and caches the resulting column-name set.
#   2. _extract_insert_fields omits a non-PK field from the INSERT when
#      (in-memory value is None) AND (column has a DEFAULT in schema).
#   3. RETURNING is extended to include the omitted columns so Cygnet
#      can patch the DB-generated values back onto the in-memory object.
#
# These tests use a FakeDB subclass that implements column_defaults so the
# code path is exercised without a real PG.  The integration tests in
# tests/integration/test_default_aware_insert.py cover the same flow
# against a real schema.


@dataclasses.dataclass
class Widget:
    """Test model with a DEFAULT-having column.  The schema would declare:
        created_at TIMESTAMPTZ DEFAULT now()
    Cygnet's introspection returns {"created_at"}; INSERT codegen omits
    the column when the in-memory value is None, and RETURNING populates
    it from the DB-generated default."""

    id: Annotated[int, DBKey]
    name: str = ""
    created_at: str | None = None


WidgetTable = cygnet.Table(Widget)


class TestInsertDefaultColumnOmission:
    async def test_default_column_omitted_when_none(self):
        """A non-PK None field with a schema DEFAULT is omitted from the
        INSERT column list so the DEFAULT fires server-side."""
        db = DefaultsFakeDB(
            rows=[(1, "2026-05-17T12:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        w = Widget(id=None, name="Gear", created_at=None)
        await cygnet.INSERT(db).INTO(WidgetTable).VALUES(w)
        # The column list before VALUES should NOT contain created_at —
        # that's the whole point: omit so DEFAULT fires.
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" not in col_list
        # name should still be in the column list (no DEFAULT, present
        # explicitly).
        assert "name" in col_list
        # RETURNING should now include both the PK and the omitted-default
        # column so Cygnet can patch the value back.
        assert "RETURNING id, created_at" in db.last_sql
        # The in-memory object should have the DB-generated value patched
        # in from the RETURNING row.
        assert w.id == 1
        assert w.created_at == "2026-05-17T12:00:00Z"

    async def test_default_column_explicit_value_emitted(self):
        """A non-None value on a DEFAULTed column is emitted explicitly —
        the application is overriding the default."""
        db = DefaultsFakeDB(
            rows=[(1,)],
            defaults={"widgets": {"created_at"}},
        )
        w = Widget(id=None, name="Gear", created_at="2020-01-01T00:00:00Z")
        await cygnet.INSERT(db).INTO(WidgetTable).VALUES(w)
        # created_at is in the column list AND the param list — the
        # caller-supplied value wins.
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" in col_list
        assert "2020-01-01T00:00:00Z" in db.last_params
        # No omitted columns -> RETURNING is just the PK (historical shape).
        assert "RETURNING id" in db.last_sql
        assert "created_at" not in db.last_sql.split("RETURNING")[1]

    async def test_no_defaults_unchanged_behaviour(self):
        """Tables with no DEFAULT-having columns get the historical SQL —
        every non-DBKey-None field is emitted, NULL included.  This is
        the back-compat guard: pre-existing consumers must see no
        behaviour change."""
        db = DefaultsFakeDB(rows=[(1,)], defaults={})
        # Account has no DEFAULTs; the schema-style omit shouldn't fire.
        acc = Account(id=None, name="Fred", email="fred@example.com")
        await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
        # name + email both emitted, NULLs (had any been present) would
        # also have been emitted.
        col_list = db.last_sql.split("VALUES")[0]
        assert "name" in col_list
        assert "email" in col_list
        assert "RETURNING id" in db.last_sql
        # The historical NULL-emission behaviour is preserved.

    async def test_fakedb_without_column_defaults_unchanged(self):
        """Plain FakeDB (no column_defaults method) is treated as "no
        defaults known" — historical behaviour for any custom adapter
        that doesn't opt in.  Lets the rest of the test suite run
        without modification."""
        db = FakeDB(rows=[(1,)])
        w = Widget(id=None, name="Gear", created_at=None)
        await cygnet.INSERT(db).INTO(WidgetTable).VALUES(w)
        # Every field including created_at is emitted (NULL).  RETURNING
        # is just the PK because there are no omitted defaults.
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" in col_list
        assert db.last_sql.endswith("RETURNING id")

    async def test_create_path_uses_defaults(self):
        """cygnet.create(db, obj) — the no-ON-CONFLICT INSERT variant —
        also picks up the DEFAULT-aware omit logic."""
        db = DefaultsFakeDB(
            rows=[(7, "2026-05-17T12:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        w = Widget(id=None, name="Cog", created_at=None)
        await cygnet.create(db, w)
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" not in col_list
        assert "RETURNING id, created_at" in db.last_sql
        assert w.id == 7
        assert w.created_at == "2026-05-17T12:00:00Z"

    async def test_kwargs_path_does_not_repopulate(self):
        """When VALUES is called with kwargs (no obj), the DEFAULT-omit
        logic still applies to the rendered SQL, but there's no in-memory
        object to patch — the DB-generated values are simply discarded.
        Caller-side, the PK is still returned from the awaited call."""
        db = DefaultsFakeDB(
            rows=[(5, "2026-05-17T12:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        result = await cygnet.INSERT(db).INTO(WidgetTable).VALUES(name="Bolt")
        # kwargs INSERT skipped created_at, so the column was omitted
        # exactly as the obj path does.
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" not in col_list
        # PK still flows back to the caller as the awaited result.
        assert result == 5

    async def test_appkey_omitted_default_none_row_raises(self):
        """S28: AppKey INSERT with omitted DEFAULT columns hits the
        execute_one branch.  When the driver returns None (without ON
        CONFLICT in scope), raise loudly — symmetric with the DBKey
        path.  Pre-S28 the AppKey branch silently setattr-looped over
        zero rows and returned None, masking a driver bug.
        """

        @dataclasses.dataclass
        class Doc:
            id: Annotated[str, AppKey]
            body: str
            created_at: str | None = None

        DocTbl = cygnet.Table(Doc)
        # rows=[] makes execute_one return None — the driver-bug shape.
        db = DefaultsFakeDB(rows=[], defaults={"docs": {"created_at"}})
        d = Doc(id="abc", body="hi", created_at=None)
        with pytest.raises(RuntimeError, match="produced no row"):
            await cygnet.INSERT(db).INTO(DocTbl).VALUES(d)

    async def test_default_introspection_cached_per_table(self):
        """Repeated INSERTs against the same table+adapter must only call
        column_defaults once — the cache amortises the introspection
        round-trip across the lifetime of the connection."""
        db = DefaultsFakeDB(
            rows=[(1, "ts")],
            defaults={"widgets": {"created_at"}},
        )
        # Count column_defaults invocations by wrapping the method.
        call_count = 0
        orig = db.column_defaults

        async def counting_column_defaults(table_name: str) -> set[str]:
            nonlocal call_count
            call_count += 1
            return await orig(table_name)

        db.column_defaults = counting_column_defaults  # type: ignore[method-assign]
        for _ in range(3):
            w = Widget(id=None, name="x", created_at=None)
            await cygnet.INSERT(db).INTO(WidgetTable).VALUES(w)
        # Three INSERTs, one introspection call — cache hit on subsequent
        # calls.  (Cache is keyed by id(db), table_name; a different db
        # instance would re-introspect, which is the intended behaviour
        # for fresh connections.)
        assert call_count == 1


# ── B2: cache invalidation ────────────────────────────────────────────────
#
# The cache at Executor._defaults_cache otherwise persists for the
# adapter's lifetime, which on a pooled long-running service can outlive
# the schema it was populated against.  cygnet.flush_column_defaults
# evicts entries so post-migration code sees the new DEFAULT shape on
# the very next INSERT.


class TestColumnDefaultsCacheFlush:
    async def _count_introspections(self, db: DefaultsFakeDB) -> tuple[list[int], Any]:
        """Wraps db.column_defaults to count calls; returns ([count], orig).

        Returns the count in a list so the caller can observe mutations
        from the closure without nonlocal gymnastics across helper calls.
        """
        counter = [0]
        orig = db.column_defaults

        async def wrapped(table_name: str) -> set[str]:
            counter[0] += 1
            return await orig(table_name)

        db.column_defaults = wrapped  # type: ignore[method-assign]
        return counter, orig

    async def test_flush_for_specific_adapter_re_introspects_next_insert(self):
        """After flush(db), the next INSERT against that adapter must
        re-call column_defaults — the cached entry is gone."""
        db = DefaultsFakeDB(
            rows=[(1, "ts")],
            defaults={"widgets": {"created_at"}},
        )
        counter, _ = await self._count_introspections(db)

        # Prime the cache via two INSERTs (second should hit cache).
        for _ in range(2):
            await (
                cygnet.INSERT(db)
                .INTO(WidgetTable)
                .VALUES(Widget(id=None, name="a", created_at=None))
            )
        assert counter[0] == 1, "cache wasn't priming on first INSERT"

        # Flush this adapter's cache; next INSERT must re-introspect.
        cygnet.flush_column_defaults(db)
        await (
            cygnet.INSERT(db)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="b", created_at=None))
        )
        assert counter[0] == 2, "flush didn't evict; next INSERT used stale cache"

    async def test_flush_no_arg_clears_all_adapters(self):
        """flush() with no argument clears the entire process-wide cache
        — covers the "I just ran a migration, invalidate everything" case."""
        db_a = DefaultsFakeDB(rows=[(1, "ts")], defaults={"widgets": {"created_at"}})
        db_b = DefaultsFakeDB(rows=[(2, "ts")], defaults={"widgets": {"created_at"}})
        counter_a, _ = await self._count_introspections(db_a)
        counter_b, _ = await self._count_introspections(db_b)

        # Prime both caches.
        await (
            cygnet.INSERT(db_a)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="a", created_at=None))
        )
        await (
            cygnet.INSERT(db_b)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="b", created_at=None))
        )
        assert counter_a[0] == 1 and counter_b[0] == 1

        # Global flush; both adapters re-introspect next time.
        cygnet.flush_column_defaults()
        await (
            cygnet.INSERT(db_a)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="a2", created_at=None))
        )
        await (
            cygnet.INSERT(db_b)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="b2", created_at=None))
        )
        assert counter_a[0] == 2 and counter_b[0] == 2, (
            "global flush didn't clear both adapters"
        )

    async def test_flush_unknown_adapter_is_noop(self):
        """Flushing an adapter that was never cached must not raise —
        callers shouldn't have to track "did I INSERT yet?" before flushing."""
        db = DefaultsFakeDB(
            rows=[(1, "ts")],
            defaults={"widgets": {"created_at"}},
        )
        # Never INSERTed; cache has no entry for this adapter.
        cygnet.flush_column_defaults(db)  # must not raise
        # Following INSERT still works.
        await (
            cygnet.INSERT(db)
            .INTO(WidgetTable)
            .VALUES(Widget(id=None, name="x", created_at=None))
        )
        # The probe still ran (created_at omitted, RETURNING-refreshed), so
        # the flush left the adapter usable rather than poisoning its cache.
        assert db.last_sql == (
            "INSERT INTO widgets (name) VALUES ($1) RETURNING id, created_at"
        )
        assert db.last_params == ["x"]


class TestUpdateSQL:
    async def test_update_kwargs(self):
        db = FakeDB()
        await (
            cygnet.UPDATE(db)
            .SET(AccountTable, name="Wilma")
            .WHERE(AccountTable.id == 1)
        )
        assert db.last_sql == "UPDATE accounts SET name = $1 WHERE (accounts.id = $2)"
        assert db.last_params == ["Wilma", 1]

    async def test_update_object(self):
        db = FakeDB()
        acc = Account(id=1, name="Wilma", email="wilma@example.com")
        await cygnet.UPDATE(db).SET(AccountTable, acc).WHERE(AccountTable.id == 1)
        assert "name" in db.last_sql
        assert "email" in db.last_sql
        # pk should not appear in SET clause, only in WHERE
        assert db.last_sql.count("id") == 1

    async def test_update_wrong_type_raises(self):
        db = FakeDB()

        @dataclasses.dataclass
        class Other:
            id: int

        with pytest.raises(TypeError, match="Expected Account"):
            await cygnet.UPDATE(db).SET(AccountTable, Other(id=1))

    async def test_update_empty_set_raises(self):
        """UPDATE with no fields to set is a bug, not a no-op."""
        db = FakeDB()
        with pytest.raises(ValueError, match="UPDATE SET requires at least one field"):
            await cygnet.UPDATE(db).SET(AccountTable).WHERE(AccountTable.id == 1)

    async def test_update_unknown_kwarg_raises(self):
        """A typo'd kwarg is rejected up front, not silently dropped."""
        db = FakeDB()
        with pytest.raises(ValueError, match="Unknown field"):
            await (
                cygnet.UPDATE(db)
                .SET(AccountTable, nmae="Wilma")
                .WHERE(AccountTable.id == 1)
            )

    async def test_update_returning_emits_returning(self):
        """UPDATE.RETURNING(cols) appends RETURNING and returns rows."""
        db = FakeDB(rows=[(1, "Frederick")])
        result = await (
            cygnet.UPDATE(db)
            .SET(AccountTable, name="Frederick")
            .WHERE(AccountTable.id == 1)
            .RETURNING(AccountTable.id, AccountTable.name)
        )
        assert "RETURNING accounts.id, accounts.name" in db.last_sql
        assert result == [(1, "Frederick")]

    async def test_update_without_returning_returns_none(self):
        """UPDATE without RETURNING preserves the historical None return."""
        db = FakeDB()
        result = await (
            cygnet.UPDATE(db).SET(AccountTable, name="x").WHERE(AccountTable.id == 1)
        )
        assert result is None
        assert "RETURNING" not in db.last_sql

    async def test_update_returning_empty_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="RETURNING requires at least one column"):
            cygnet.UPDATE(db).SET(AccountTable, name="x").WHERE(
                AccountTable.id == 1
            ).RETURNING()

    async def test_update_column_rename(self):
        """UPDATE SET should use the DB column name."""
        db = FakeDB()
        obj = TaggedAccount(account_id=1, tag="vip")
        await cygnet.UPDATE(db).SET(TaggedTable, obj).WHERE(TaggedTable.account_id == 1)
        assert "tag_name" in db.last_sql

    async def test_update_no_where_raises(self):
        """UPDATE with no WHERE must raise ValueError."""
        db = FakeDB()
        with pytest.raises(ValueError, match="requires a WHERE clause"):
            await cygnet.UPDATE(db).SET(AccountTable, name="x")

    async def test_update_with_all_skips_where(self):
        """UPDATE with WHERE(cygnet.all) generates SQL without WHERE clause."""
        db = FakeDB()
        await cygnet.UPDATE(db).SET(AccountTable, name="x").WHERE(cygnet.all)
        assert "WHERE" not in db.last_sql
        assert "UPDATE accounts SET" in db.last_sql

    async def test_update_all_mixed_with_predicates_raises(self):
        """cygnet.all combined with other predicates raises ValueError."""
        db = FakeDB()
        with pytest.raises(ValueError, match="cannot be combined"):
            await (
                cygnet.UPDATE(db)
                .SET(AccountTable, name="x")
                .WHERE(AccountTable.id == 1)
                .WHERE(cygnet.all)
            )


class TestSaveSQL:
    async def test_save_new_dbkey(self):
        db = FakeDB(rows=[(99,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        await cygnet.save(db, acc)
        assert db.last_sql == (
            "INSERT INTO accounts (name, email) VALUES ($1, $2) RETURNING id"
        )
        assert db.last_params == ["Fred", "fred@example.com"]
        assert acc.id == 99

    async def test_save_existing_dbkey(self):
        db = FakeDB()
        acc = Account(id=1, name="Fred", email="fred@example.com")
        await cygnet.save(db, acc)
        assert db.last_sql == (
            "INSERT INTO accounts (id, name, email) VALUES ($1, $2, $3) "
            "ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, "
            "email = EXCLUDED.email"
        )
        assert db.last_params == [1, "Fred", "fred@example.com"]

    async def test_save_appkey(self):
        db = FakeDB()
        ev = Event(id="evt-abc", name="Launch")
        await cygnet.save(db, ev)
        assert db.last_sql == (
            "INSERT INTO events (id, name) VALUES ($1, $2) "
            "ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name"
        )
        assert db.last_params == ["evt-abc", "Launch"]

    async def test_save_appkey_none_raises(self):
        db = FakeDB()
        ev = Event(id=None, name="Launch")
        with pytest.raises(ValueError, match="AppKey"):
            await cygnet.save(db, ev)

    async def test_save_no_pk_raises(self):
        """A no-PK class fails at TableMeta construction (called transitively
        from save()), not silently or at SQL emission."""

        @dataclasses.dataclass
        class Keyless:
            name: str

        db = FakeDB()
        with pytest.raises(TypeError, match="no primary key"):
            await cygnet.save(db, Keyless(name="x"))

    async def test_save_pk_only_model(self):
        """save() on a model with only a PK should produce valid SQL."""

        @dataclasses.dataclass
        class PKOnly:
            id: Annotated[str, AppKey]

        db = FakeDB()
        await cygnet.save(db, PKOnly(id="abc"))
        # With no non-PK column to update, the upsert re-assigns the PK so
        # the statement stays valid PG (DO UPDATE SET needs at least one).
        assert db.last_sql == (
            "INSERT INTO pkonlys (id) VALUES ($1) "
            "ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id"
        )
        assert db.last_params == ["abc"]

    async def test_save_column_rename_in_upsert(self):
        """Upsert SQL should use DB column names throughout."""
        db = FakeDB()
        obj = TaggedAccount(account_id=1, tag="vip")
        await cygnet.save(db, obj)
        assert "tag_name" in db.last_sql
        assert db.last_sql == (
            "INSERT INTO taggedaccounts (account_id, tag_name) VALUES ($1, $2) "
            "ON CONFLICT (account_id) DO UPDATE SET tag_name = EXCLUDED.tag_name"
        )


# ── B3: save() honours schema DEFAULTs (matches run_insert/run_create) ────
#
# The 2026-05-17 commit `a2156bf` taught run_insert and run_create to omit
# None-valued fields whose column carries a DEFAULT, then refresh via
# RETURNING.  run_save (the upsert path) was deliberately excluded — see
# the in-source comment that the comment-run pass flagged.  OQ1 resolved
# in favour of "match run_insert" so save() is now consistent with its
# siblings.  These tests pin the new behaviour.


class TestSaveDefaultAwareness:
    async def test_save_omits_defaulted_none_from_insert_columns(self):
        """Existing-PK save() with a DEFAULTed column = None: the column
        must be omitted from the INSERT column list so PG's DEFAULT
        clause fires on the new-row branch of the upsert.  The bug being
        regressed is that save() previously sent NULL explicitly,
        suppressing the DEFAULT."""
        db = DefaultsFakeDB(
            rows=[(5, "2026-01-01T00:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        obj = Widget(id=5, name="Bolt", created_at=None)
        await cygnet.save(db, obj)
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" not in col_list, (
            "created_at must be omitted from INSERT columns so DEFAULT fires"
        )

    async def test_save_omits_defaulted_none_from_set_clause(self):
        """Mirror of the column-list test, for the ON CONFLICT branch.
        If the column appears in SET, an upsert on an existing row would
        clobber the DB value to NULL — preserving the existing value
        requires keeping the column out of the SET clause entirely."""
        db = DefaultsFakeDB(
            rows=[(5, "2026-01-01T00:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        obj = Widget(id=5, name="Bolt", created_at=None)
        await cygnet.save(db, obj)
        set_clause = db.last_sql.split("DO UPDATE SET")[1].split("RETURNING")[0]
        assert "created_at" not in set_clause, (
            "created_at must not appear in SET — existing DEFAULT must be preserved"
        )

    async def test_save_returning_refreshes_obj(self):
        """When DEFAULT columns are omitted, RETURNING fetches their
        post-INSERT (or post-UPDATE-no-op) values and patches the
        in-memory object so the caller's view matches the DB."""
        db = DefaultsFakeDB(
            rows=[(5, "2026-01-01T00:00:00Z")],
            defaults={"widgets": {"created_at"}},
        )
        obj = Widget(id=5, name="Bolt", created_at=None)
        await cygnet.save(db, obj)
        assert "RETURNING id, created_at" in db.last_sql
        assert obj.created_at == "2026-01-01T00:00:00Z", (
            "obj.created_at must be refreshed from RETURNING after save()"
        )

    async def test_save_explicit_value_emits_and_updates(self):
        """A non-None value on a DEFAULTed column is the app overriding
        the default.  The column appears in both the INSERT list and the
        SET clause; the historical behaviour is preserved for explicitly
        set values."""
        db = DefaultsFakeDB(
            rows=[(5, "2020-01-01")],
            defaults={"widgets": {"created_at"}},
        )
        obj = Widget(id=5, name="Bolt", created_at="2020-01-01")
        await cygnet.save(db, obj)
        col_list = db.last_sql.split("VALUES")[0]
        assert "created_at" in col_list
        set_clause = db.last_sql.split("DO UPDATE SET")[1]
        assert "created_at = EXCLUDED.created_at" in set_clause
        assert "2020-01-01" in db.last_params

    async def test_save_with_no_defaults_unchanged_behaviour(self):
        """Plain FakeDB (no column_defaults) gets the historical SQL:
        every field emitted, no RETURNING, no obj mutation.  Back-compat
        guard — pre-existing FakeDB-based tests must keep passing."""
        db = FakeDB()
        obj = Account(id=1, name="Fred", email="fred@example.com")
        await cygnet.save(db, obj)
        # All fields in INSERT col list and SET clause; no RETURNING.
        col_list = db.last_sql.split("VALUES")[0]
        assert "name" in col_list and "email" in col_list
        assert "RETURNING" not in db.last_sql


# ── S25: aliased proxies are not valid for DML ──────────────────────────
#
# T.AS("a") is a SELECT-side conceit (self-joins, cross-joins on the same
# table); attempting INSERT / UPDATE / DELETE through an aliased proxy
# produces SQL whose target is unaliased (good) but whose WHERE / SET
# column refs carry the alias (bad — alias not in scope), so the
# resulting query fails at the server.  Builder-time guard makes the
# mistake loud locally.


class TestAliasedDMLRejected:
    async def test_insert_into_aliased_raises(self):
        AT = AccountTable.AS("a")
        db = FakeDB()
        with pytest.raises(ValueError, match="INSERT.*aliased.*'a'"):
            cygnet.INSERT(db).INTO(AT)

    async def test_update_set_aliased_raises(self):
        AT = AccountTable.AS("u")
        db = FakeDB()
        with pytest.raises(ValueError, match="UPDATE.*aliased.*'u'"):
            cygnet.UPDATE(db).SET(AT, name="x")

    async def test_delete_from_aliased_raises(self):
        AT = AccountTable.AS("d")
        db = FakeDB()
        with pytest.raises(ValueError, match="DELETE.*aliased.*'d'"):
            cygnet.DELETE(db).FROM(AT)

    async def test_unaliased_dml_still_works(self):
        """Sanity: the guard only fires on aliased proxies — the canonical
        ``Table(cls)`` proxy still passes through every DML method."""
        db = FakeDB(rows=[(1,)])
        # All three verbs accept the unaliased proxy and render against the
        # bare table name.
        assert cygnet.INSERT(db).INTO(AccountTable).VALUES(
            Account(id=None, name="x", email="e")
        ).sql() == (
            "INSERT INTO accounts (name, email) VALUES ($1, $2) RETURNING id",
            ["x", "e"],
        )
        assert cygnet.UPDATE(db).SET(AccountTable, name="x").WHERE(
            AccountTable.id == 1
        ).sql() == ("UPDATE accounts SET name = $1 WHERE (accounts.id = $2)", ["x", 1])
        assert cygnet.DELETE(db).FROM(AccountTable).WHERE(
            AccountTable.id == 1
        ).sql() == ("DELETE FROM accounts WHERE (accounts.id = $1)", [1])


class TestGetSQL:
    async def test_get_produces_correct_where(self):
        db = FakeDB(rows=[(1, "Fred", "fred@example.com")])
        result = await cygnet.get(db, AccountTable, id=1)
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email FROM accounts "
            "WHERE (accounts.id = $1)"
        )
        assert db.last_params == [1]
        assert isinstance(result, Account)
        assert result.name == "Fred"

    async def test_get_returns_none_when_missing(self):
        db = FakeDB(rows=[])
        result = await cygnet.get(db, AccountTable, id=999)
        assert result is None

    async def test_get_no_pk_raises(self):
        """The no-PK rejection now fires when the proxy is constructed,
        before get() ever runs."""

        @dataclasses.dataclass
        class Keyless:
            name: str

        with pytest.raises(TypeError, match="no primary key"):
            cygnet.Table(Keyless)

    async def test_get_wrong_kwarg_raises(self):
        """get() with a kwarg that doesn't match the PK attr names the model
        and the expected kwarg, rather than raising a bare KeyError."""
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match=r"Account\.get\(\) missing PK kwarg 'id'"):
            await cygnet.get(db, AccountTable, wrong_name=1)


class TestDeleteSQL:
    async def test_delete_with_where(self):
        db = FakeDB()
        await cygnet.DELETE(db).FROM(AccountTable).WHERE(AccountTable.id == 1)
        assert db.last_sql == "DELETE FROM accounts WHERE (accounts.id = $1)"
        assert db.last_params == [1]

    async def test_delete_returning_emits_returning(self):
        """DELETE.RETURNING(cols) appends RETURNING and returns deleted rows."""
        db = FakeDB(rows=[("fred@example.com",)])
        result = await (
            cygnet.DELETE(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.id == 1)
            .RETURNING(AccountTable.email)
        )
        assert "RETURNING accounts.email" in db.last_sql
        assert result == [("fred@example.com",)]

    async def test_delete_multiple_where(self):
        db = FakeDB()
        await (
            cygnet.DELETE(db)
            .FROM(AccountTable)
            .WHERE(AccountTable.name == "Fred")
            .WHERE(AccountTable.id > 5)
        )
        assert db.last_sql == (
            "DELETE FROM accounts WHERE (accounts.name = $1) AND (accounts.id > $2)"
        )
        assert db.last_params == ["Fred", 5]

    async def test_delete_with_all(self):
        db = FakeDB()
        await cygnet.DELETE(db).FROM(AccountTable).WHERE(cygnet.all)
        assert db.last_sql == "DELETE FROM accounts"
        assert db.last_params == []

    async def test_delete_no_where_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="requires a WHERE clause"):
            await cygnet.DELETE(db).FROM(AccountTable)

    async def test_delete_all_mixed_with_predicates_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="cannot be combined"):
            await (
                cygnet.DELETE(db)
                .FROM(AccountTable)
                .WHERE(AccountTable.id == 1)
                .WHERE(cygnet.all)
            )

    async def test_delete_with_lit(self):
        db = FakeDB()
        await cygnet.DELETE(db).FROM(AccountTable).WHERE(cygnet.lit("id > 10"))
        assert db.last_sql == "DELETE FROM accounts WHERE (id > 10)"
        assert db.last_params == []


class TestCreateSQL:
    async def test_create_dbkey(self):
        """create() with DBKey inserts with RETURNING, populates PK."""
        db = FakeDB(rows=[(42,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        result = await cygnet.create(db, acc)
        assert db.last_sql == (
            "INSERT INTO accounts (name, email) VALUES ($1, $2) RETURNING id"
        )
        assert "RETURNING id" in db.last_sql
        assert "ON CONFLICT" not in db.last_sql
        assert result.id == 42
        assert result is acc

    async def test_create_appkey(self):
        """create() with AppKey inserts without RETURNING."""
        db = FakeDB(rows=[])
        ev = Event(id="evt-123", name="Launch")
        result = await cygnet.create(db, ev)
        assert db.last_sql == "INSERT INTO events (id, name) VALUES ($1, $2)"
        assert "RETURNING" not in db.last_sql
        assert "ON CONFLICT" not in db.last_sql
        assert "evt-123" in db.last_params
        assert result is ev

    async def test_create_appkey_none_raises(self):
        """create() with AppKey and None value raises ValueError."""
        db = FakeDB()
        ev = Event(id=None, name="Launch")
        with pytest.raises(ValueError, match="AppKey"):
            await cygnet.create(db, ev)

    async def test_create_no_on_conflict(self):
        """create() must never generate ON CONFLICT."""
        db = FakeDB(rows=[(1,)])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        await cygnet.create(db, acc)
        assert "ON CONFLICT" not in db.last_sql
        assert "EXCLUDED" not in db.last_sql

    async def test_create_raises_if_returning_empty(self):
        """If RETURNING produces no row, create() must raise rather than
        leaving the object's PK silently None."""
        db = FakeDB(rows=[])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        with pytest.raises(RuntimeError, match="produced no row"):
            await cygnet.create(db, acc)


class TestInsertReturningGuards:
    async def test_insert_raises_if_returning_empty(self):
        """run_insert with DBKey + missing RETURNING row must raise."""
        db = FakeDB(rows=[])
        acc = Account(id=None, name="Fred", email="fred@example.com")
        with pytest.raises(RuntimeError, match="produced no row"):
            await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)


class TestBuilderSQL:
    def test_select_sql(self):
        db = FakeDB()
        sql, params = (
            cygnet.SELECT(db).FROM(AccountTable).WHERE(AccountTable.id == 1).sql()
        )
        assert sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (accounts.id = $1)"
        )
        assert params == [1]

    def test_select_sql_full_chain(self):
        db = FakeDB()
        sql, params = (
            cygnet.SELECT(db, AccountTable.name)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
            .WHERE(AccountTable.name == "Fred")
            .GROUP_BY(AccountTable.name)
            .ORDER_BY(AccountTable.name)
            .LIMIT(10)
            .sql()
        )
        assert "SELECT accounts.name FROM accounts" in sql
        assert "INNER JOIN log_entries ON" in sql
        assert sql == (
            "SELECT accounts.name FROM accounts INNER JOIN log_entries "
            "ON accounts.id = log_entries.account_id WHERE (accounts.name = $1) "
            "GROUP BY accounts.name ORDER BY accounts.name ASC LIMIT 10"
        )
        assert "GROUP BY accounts.name" in sql
        assert "ORDER BY accounts.name ASC" in sql
        assert "LIMIT 10" in sql
        assert params == ["Fred"]

    def test_delete_sql(self):
        db = FakeDB()
        sql, params = (
            cygnet.DELETE(db).FROM(AccountTable).WHERE(AccountTable.id == 1).sql()
        )
        assert sql == "DELETE FROM accounts WHERE (accounts.id = $1)"
        assert params == [1]

    def test_delete_sql_no_where_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="requires a WHERE clause"):
            cygnet.DELETE(db).FROM(AccountTable).sql()

    def test_delete_sql_with_all(self):
        db = FakeDB()
        sql, params = cygnet.DELETE(db).FROM(AccountTable).WHERE(cygnet.all).sql()
        assert sql == "DELETE FROM accounts"
        assert params == []

    def test_update_sql(self):
        db = FakeDB()
        sql, params = (
            cygnet.UPDATE(db)
            .SET(AccountTable, name="Wilma")
            .WHERE(AccountTable.id == 1)
            .sql()
        )
        assert "UPDATE accounts SET name = $1" in sql
        assert "WHERE (accounts.id = $2)" in sql
        assert params == ["Wilma", 1]

    def test_update_sql_no_where_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="requires a WHERE clause"):
            cygnet.UPDATE(db).SET(AccountTable, name="x").sql()

    def test_update_sql_empty_set_raises(self):
        """sql() must apply the same empty-SET safety rail as execution."""
        db = FakeDB()
        with pytest.raises(ValueError, match="UPDATE SET requires at least one field"):
            cygnet.UPDATE(db).SET(AccountTable).WHERE(AccountTable.id == 1).sql()

    def test_insert_sql_kwargs(self):
        db = FakeDB()
        sql, params = (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(name="Fred", email="fred@example.com")
            .sql()
        )
        assert "INSERT INTO accounts" in sql
        assert "RETURNING id" in sql
        assert "Fred" in params
        assert "fred@example.com" in params

    def test_insert_sql_object(self):
        db = FakeDB()
        acc = Account(id=None, name="Fred", email="fred@example.com")
        sql, params = cygnet.INSERT(db).INTO(AccountTable).VALUES(acc).sql()
        assert "INSERT INTO accounts" in sql
        assert "RETURNING id" in sql
        assert "Fred" in params

    def test_insert_sql_appkey_none_raises(self):
        db = FakeDB()
        ev = Event(id=None, name="Launch")
        with pytest.raises(ValueError, match="AppKey"):
            cygnet.INSERT(db).INTO(EventTable).VALUES(ev).sql()

    def test_insert_sql_appkey_no_returning(self):
        db = FakeDB()
        ev = Event(id="evt-123", name="Launch")
        sql, params = cygnet.INSERT(db).INTO(EventTable).VALUES(ev).sql()
        assert "INSERT INTO events" in sql
        assert "RETURNING" not in sql
        assert "evt-123" in params


class TestTruncateSQL:
    async def test_truncate_single_table(self):
        db = FakeDB()
        await cygnet.TRUNCATE(db, AccountTable)
        assert db.last_sql == "TRUNCATE TABLE accounts"

    async def test_truncate_multiple_tables(self):
        db = FakeDB()
        await cygnet.TRUNCATE(db, AccountTable, LogTable)
        assert db.last_sql == "TRUNCATE TABLE accounts, log_entries"

    async def test_truncate_cascade(self):
        db = FakeDB()
        await cygnet.TRUNCATE(db, AccountTable, cascade=True)
        assert db.last_sql == "TRUNCATE TABLE accounts CASCADE"

    async def test_truncate_multiple_cascade(self):
        db = FakeDB()
        await cygnet.TRUNCATE(db, AccountTable, LogTable, cascade=True)
        assert db.last_sql == "TRUNCATE TABLE accounts, log_entries CASCADE"

    async def test_truncate_no_tables_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="at least one table"):
            await cygnet.TRUNCATE(db)


class TestOperatorSQL:
    async def test_op_infix_in_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(cygnet.op(AccountTable.name, "ILIKE", "%fred%"))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (accounts.name ILIKE $1)"
        )
        assert db.last_params == ["%fred%"]

    async def test_is_null_in_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(cygnet.is_null(AccountTable.email))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (accounts.email IS NULL)"
        )
        assert db.last_params == []

    async def test_compound_op_in_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(cygnet.is_null(AccountTable.email) & (AccountTable.name == "Fred"))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts "
            "WHERE ((accounts.email IS NULL) "
            "AND (accounts.name = $1))"
        )
        assert db.last_params == ["Fred"]

    async def test_prefix_op_in_where(self):
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .WHERE(cygnet.op("NOT", AccountTable.name == "Fred"))
        )
        assert db.last_sql == (
            "SELECT accounts.id, accounts.name, accounts.email"
            " FROM accounts WHERE (NOT (accounts.name = $1))"
        )
        assert db.last_params == ["Fred"]


class TestFollowBuilderSQL:
    async def test_follow_generates_inner_join(self):
        """FOLLOW() should produce an INNER JOIN with the correct ON condition."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OrderTable).FOLLOW(OrderTable.customer_id)
        assert "INNER JOIN customers ON" in db.last_sql
        assert "orders.customer_id = customers.id" in db.last_sql

    async def test_left_follow_generates_left_join(self):
        """LEFT_FOLLOW() should produce a LEFT JOIN."""
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OrderTable).LEFT_FOLLOW(OrderTable.customer_id)
        assert "LEFT JOIN customers ON" in db.last_sql
        assert "orders.customer_id = customers.id" in db.last_sql

    async def test_follow_returns_tuple(self):
        """FOLLOW() result should be a tuple of (source, target) objects."""
        db = FakeDB(rows=[(1, 10, 99.99, 10, "Alice")])
        results = (
            await cygnet.SELECT(db).FROM(OrderTable).FOLLOW(OrderTable.customer_id)
        )
        assert len(results) == 1
        order, customer = results[0]
        assert isinstance(order, Order)
        assert isinstance(customer, Customer)
        assert order.customer_id == 10
        assert customer.name == "Alice"

    async def test_left_follow_null_returns_none(self):
        """LEFT_FOLLOW() with all-NULL joined columns returns None for the target."""
        db = FakeDB(rows=[(1, None, 99.99, None, None)])
        results = await (
            cygnet.SELECT(db).FROM(OrderTable).LEFT_FOLLOW(OrderTable.customer_id)
        )
        assert len(results) == 1
        order, customer = results[0]
        assert isinstance(order, Order)
        assert customer is None

    async def test_follow_non_fk_raises(self):
        """FOLLOW() on a non-FK column raises ValueError."""
        db = FakeDB()
        with pytest.raises(ValueError, match="not a foreign key"):
            await cygnet.SELECT(db).FROM(OrderTable).FOLLOW(OrderTable.amount)

    async def test_follow_chaining_with_where(self):
        """FOLLOW() can be chained with WHERE."""
        db = FakeDB(rows=[])
        await (
            cygnet.SELECT(db)
            .FROM(OrderTable)
            .FOLLOW(OrderTable.customer_id)
            .WHERE(OrderTable.amount > 100)
        )
        assert "INNER JOIN customers ON" in db.last_sql
        assert db.last_sql == (
            "SELECT orders.id, orders.customer_id, orders.amount, customers.id, "
            "customers.name FROM orders INNER JOIN customers "
            "ON orders.customer_id = customers.id WHERE (orders.amount > $1)"
        )
        assert db.last_params == [100]

    def test_follow_sql_method(self):
        """FOLLOW() works with .sql() for inspection."""
        db = FakeDB()
        sql, params = (
            cygnet.SELECT(db).FROM(OrderTable).FOLLOW(OrderTable.customer_id).sql()
        )
        assert "INNER JOIN customers ON" in sql
        assert "orders.customer_id = customers.id" in sql
        assert params == []

    def test_left_follow_sql_method(self):
        """LEFT_FOLLOW() works with .sql() for inspection."""
        db = FakeDB()
        sql, params = (
            cygnet.SELECT(db).FROM(OrderTable).LEFT_FOLLOW(OrderTable.customer_id).sql()
        )
        assert "LEFT JOIN customers ON" in sql
        assert params == []


# --- #69: FOLLOW auto-aliases a target that is already in scope -------------


@dataclasses.dataclass
@cygnet.table("nodes")
class Node:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int | None, cygnet.ForeignKey(Node)]
    label: str


@dataclasses.dataclass
@cygnet.table("Members")
class Member:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
@cygnet.table("tickets")
class Ticket:
    id: Annotated[int, DBKey]
    created_by: Annotated[int, cygnet.ForeignKey(Member)]
    updated_by: Annotated[int | None, cygnet.ForeignKey(Member)]


NodeTable = cygnet.Table(Node)
MemberTable = cygnet.Table(Member)
TicketTable = cygnet.Table(Ticket)


class TestFollowAutoAlias:
    def test_self_fk_target_is_aliased(self):
        sql, params = (
            cygnet.SELECT(FakeDB()).FROM(NodeTable).FOLLOW(NodeTable.parent_id).sql()
        )
        assert sql == (
            "SELECT nodes.id, nodes.parent_id, nodes.label, "
            "nodes_parent_id.id, nodes_parent_id.parent_id, nodes_parent_id.label "
            "FROM nodes INNER JOIN nodes AS nodes_parent_id "
            "ON nodes.parent_id = nodes_parent_id.id"
        )
        assert params == []

    def test_second_fk_to_same_target_is_aliased_and_quoted(self):
        # The first FOLLOW keeps the canonical name, so single-FOLLOW SQL is
        # unchanged; the second would duplicate "Members".  The table name
        # needs quoting, so the generated alias does too.
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(TicketTable)
            .FOLLOW(TicketTable.created_by)
            .LEFT_FOLLOW(TicketTable.updated_by)
            .sql()
        )
        assert 'INNER JOIN "Members" ON tickets.created_by = "Members".id' in sql
        assert (
            'LEFT JOIN "Members" AS "Members_updated_by" '
            'ON tickets.updated_by = "Members_updated_by".id'
        ) in sql
        assert '"Members_updated_by".name' in sql

    def test_fk_on_aliased_source_targeting_from_table(self):
        parent = NodeTable.AS("p")
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(NodeTable)
            .JOIN(parent, ON=parent.id == NodeTable.parent_id)
            .FOLLOW(parent.parent_id)
            .sql()
        )
        assert sql.endswith(
            "INNER JOIN nodes AS nodes_parent_id ON p.parent_id = nodes_parent_id.id"
        )

    def test_generated_alias_collision_raises(self):
        b = cygnet.SELECT(FakeDB()).FROM(NodeTable).FOLLOW(NodeTable.parent_id)
        with pytest.raises(ValueError, match="nodes_parent_id"):
            b.FOLLOW(NodeTable.parent_id)

    def test_follow_before_from_raises(self):
        with pytest.raises(ValueError, match="FROM"):
            cygnet.SELECT(FakeDB()).FOLLOW(OrderTable.customer_id)

    async def test_self_fk_rows_map_to_both_nodes(self):
        db = FakeDB(rows=[(2, 1, "child", 1, None, "root")])
        results = (
            await cygnet.SELECT(db).FROM(NodeTable).LEFT_FOLLOW(NodeTable.parent_id)
        )
        assert results == [
            (Node(id=2, parent_id=1, label="child"), Node(1, None, "root"))
        ]

    def test_follow_non_proxy_raises_type_error(self):
        b = cygnet.SELECT(FakeDB()).FROM(OrderTable)
        with pytest.raises(TypeError, match="not a column proxy"):
            b.FOLLOW("customer_id")
        with pytest.raises(TypeError, match="not a column proxy"):
            b.LEFT_FOLLOW(42)

    async def test_follow_helper_non_proxy_raises_type_error(self):
        order = Order(id=1, customer_id=10, amount=1.0)
        with pytest.raises(TypeError, match="not a column proxy"):
            await cygnet.follow(FakeDB(), order, "customer_id")


# --- #93: FOLLOW scope checks use PG reference names --------------------------


@dataclasses.dataclass
@cygnet.table("audit.Members")
class AuditMember:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
@cygnet.table("t" * 63 + "2")
class LongTarget:
    id: Annotated[int, DBKey]


@dataclasses.dataclass
@cygnet.table("t" * 63 + "1")
class LongSource:
    id: Annotated[int, DBKey]
    ref: Annotated[int, cygnet.ForeignKey(LongTarget)]


@dataclasses.dataclass
@cygnet.table("q" * 63 + "x")
class LongNode:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int | None, cygnet.ForeignKey(LongNode)]


AuditMemberTable = cygnet.Table(AuditMember)
LongSourceTable = cygnet.Table(LongSource)
LongNodeTable = cygnet.Table(LongNode)


class TestFollowReferenceNames:
    def test_fk_table_not_in_scope_raises(self):
        # PG would report "missing FROM-clause entry for table tickets".
        with pytest.raises(ValueError, match="tickets is not in FROM/JOIN"):
            cygnet.SELECT(FakeDB()).FROM(MemberTable).FOLLOW(TicketTable.created_by)

    def test_canonical_fk_table_out_of_scope_when_only_aliased_in_query(self):
        t = TicketTable.AS("t")
        with pytest.raises(ValueError, match="not in FROM/JOIN"):
            cygnet.SELECT(FakeDB()).FROM(t).FOLLOW(TicketTable.created_by)

    def test_fk_table_in_scope_via_join(self):
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(MemberTable)
            .JOIN(TicketTable, ON=TicketTable.created_by == MemberTable.id)
            .LEFT_FOLLOW(TicketTable.updated_by)
            .sql()
        )
        assert sql.endswith(
            'LEFT JOIN "Members" AS "Members_updated_by" '
            'ON tickets.updated_by = "Members_updated_by".id'
        )

    def test_schema_qualified_namesake_counts_as_clash(self):
        # audit."Members" and "Members" share the reference name "Members".
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .FROM(AuditMemberTable)
            .JOIN(TicketTable, ON=TicketTable.created_by == AuditMemberTable.id)
            .FOLLOW(TicketTable.created_by)
            .sql()
        )
        assert sql.endswith(
            'INNER JOIN "Members" AS "Members_created_by" '
            'ON tickets.created_by = "Members_created_by".id'
        )

    def test_names_equal_in_first_63_bytes_clash(self):
        # Both tables are "ttt…" (63 bytes) to PG, so the target clashes with
        # FROM; the generated alias shares that prefix too, so it is refused.
        with pytest.raises(ValueError, match="already in this query"):
            cygnet.SELECT(FakeDB()).FROM(LongSourceTable).FOLLOW(LongSourceTable.ref)

    def test_generated_alias_truncating_onto_source_raises(self):
        # The alias "qqq…x_parent_id" truncates to the FROM table's name.
        with pytest.raises(ValueError, match="already in this query"):
            cygnet.SELECT(FakeDB()).FROM(LongNodeTable).FOLLOW(LongNodeTable.parent_id)

    def test_cte_join_in_scope_does_not_break_follow(self):
        recent = cygnet.cte(
            "recent", cygnet.SELECT(FakeDB(), MemberTable.id).FROM(MemberTable)
        )
        sql, _ = (
            cygnet.SELECT(FakeDB())
            .WITH(recent)
            .FROM(TicketTable)
            .JOIN(recent, ON=recent.id == TicketTable.created_by)
            .FOLLOW(TicketTable.created_by)
            .sql()
        )
        assert sql.endswith('INNER JOIN "Members" ON tickets.created_by = "Members".id')


class TestReferenceKey:
    def test_quoted_name_is_dequoted(self):
        from cygnet.builders import _reference_key

        assert _reference_key('"A""b"') == 'A"b'

    def test_unquoted_name_folds_ascii_only(self):
        from cygnet.builders import _reference_key

        assert _reference_key("AbÉ") == "abÉ"

    def test_truncation_respects_character_boundary(self):
        from cygnet.builders import _reference_key

        # 62 ASCII bytes + a 2-byte character: byte 63 splits it, so PG keeps 62.
        assert _reference_key('"' + "a" * 62 + "é" + '"') == "a" * 62


class TestFollowSQL:
    async def test_follow_generates_get(self):
        """follow() should query the target table by PK."""
        db = FakeDB(rows=[(10, "Alice")])
        order = Order(id=1, customer_id=10, amount=99.99)
        result = await cygnet.follow(db, order, OrderTable.customer_id)
        assert isinstance(result, Customer)
        assert result.name == "Alice"
        assert db.last_params == [10]
        assert "customers" in db.last_sql

    async def test_follow_none_fk_returns_none(self):
        """follow() with None FK value returns None without querying."""
        db = FakeDB()
        order = Order(id=1, customer_id=None, amount=99.99)
        result = await cygnet.follow(db, order, OrderTable.customer_id)
        assert result is None
        assert len(db.calls) == 0

    async def test_follow_not_found_returns_none(self):
        """follow() returns None when no matching row exists."""
        db = FakeDB(rows=[])
        order = Order(id=1, customer_id=999, amount=99.99)
        result = await cygnet.follow(db, order, OrderTable.customer_id)
        assert result is None

    async def test_follow_non_fk_column_raises(self):
        """follow() on a non-FK column raises ValueError."""
        db = FakeDB()
        order = Order(id=1, customer_id=10, amount=99.99)
        with pytest.raises(ValueError, match="not a foreign key"):
            await cygnet.follow(db, order, OrderTable.amount)

    async def test_follow_wrong_object_type_raises(self):
        """follow() with wrong object type raises TypeError."""
        db = FakeDB()
        acc = Account(id=1, name="Fred", email="fred@example.com")
        with pytest.raises(TypeError, match="Expected Order"):
            await cygnet.follow(db, acc, OrderTable.customer_id)


class TestInsertValueSourceExclusion:
    """S36: VALUES guards against a previously-set SELECT source, completing
    the four-way mutual exclusion among VALUES / kwargs / BULK_VALUES /
    INSERT…SELECT (SELECT and BULK_VALUES already guarded their directions)."""

    async def test_select_then_values_raises(self):
        db = FakeDB(rows=[(1,)])
        source = cygnet.SELECT(db, AccountTable.name).FROM(AccountTable)
        b = cygnet.INSERT(db).INTO(AccountTable).SELECT(source)
        with pytest.raises(ValueError, match="cannot combine VALUES with SELECT"):
            b.VALUES(Account(id=None, name="Fred", email="f@x.com"))


class TestResidualBuilderErrors:
    """#73.2: builder/executor error paths with no other test."""

    def test_values_after_bulk_values_raises(self):
        db = FakeDB()
        b = (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .BULK_VALUES([Account(id=None, name="a", email="a@x")])
        )
        with pytest.raises(ValueError, match="cannot combine VALUES with BULK_VALUES"):
            b.VALUES(Account(id=None, name="b", email="b@x"))

    def test_bulk_values_after_select_raises(self):
        db = FakeDB()
        src = cygnet.SELECT(db, AccountTable.name, AccountTable.email).FROM(
            AccountTable
        )
        b = cygnet.INSERT(db).INTO(AccountTable).SELECT(src)
        with pytest.raises(ValueError, match="cannot combine BULK_VALUES with SELECT"):
            b.BULK_VALUES([Account(id=None, name="a", email="a@x")])

    def test_insert_where_raises(self):
        # #91: WHERE on INSERT was inherited from _Builder and silently
        # dropped at render time.  It must fail loudly at the call site.
        db = FakeDB()
        b = (
            cygnet.INSERT(db)
            .INTO(AccountTable)
            .VALUES(Account(id=None, name="a", email="a@x"))
        )
        with pytest.raises(TypeError, match="INSERT has no WHERE"):
            b.WHERE(AccountTable.id == 1)

    def test_delete_returning_without_columns_raises(self):
        db = FakeDB()
        with pytest.raises(ValueError, match="RETURNING requires at least one column"):
            cygnet.DELETE(db).FROM(AccountTable).RETURNING()

    def test_join_without_from_raises(self):
        db = FakeDB()
        b = cygnet.SELECT(db, AccountTable.name).JOIN(
            LogTable, ON=AccountTable.id == LogTable.account_id
        )
        with pytest.raises(ValueError, match="JOIN requires FROM"):
            b.sql()

    async def test_insert_select_inference_needs_explicit_columns(self):
        db = FakeDB()
        src = cygnet.SELECT(db).FROM(AccountTable)
        with pytest.raises(ValueError, match="column inference requires"):
            await cygnet.INSERT(db).INTO(AccountTable).SELECT(src)


class TestResidualInsertPaths:
    """#73.2: run_insert / run_save branches with no other test."""

    async def test_insert_select_into_appkey_returns_none(self):
        # Only DBKey targets get RETURNING (to surface generated PKs); an
        # AppKey target has nothing to report back.
        db = FakeDB(rows=[("ignored",)])
        src = cygnet.SELECT(db, EventTable.id, EventTable.name).FROM(EventTable)
        result = await cygnet.INSERT(db).INTO(EventTable).SELECT(src)
        assert result is None
        assert db.last_sql == (
            "INSERT INTO events (id, name) SELECT events.id, events.name FROM events"
        )

    async def test_appkey_omitted_default_refreshed_from_returning(self):
        db = DefaultsFakeDB(rows=[("ts",)], defaults={"stamped": {"created_at"}})
        obj = Stamped(id="k", created_at=None)
        result = await cygnet.INSERT(db).INTO(StampedTable).VALUES(obj)
        assert result is None
        assert db.last_sql == (
            "INSERT INTO stamped (id) VALUES ($1) RETURNING created_at"
        )
        assert obj.created_at == "ts"

    async def test_appkey_omitted_default_do_nothing_skip_returns_none(self):
        # A skipped conflict returns no row; that is the normal outcome,
        # not the S28 driver-bug raise, so the defaulted field stays None.
        db = DefaultsFakeDB(rows=[], defaults={"stamped": {"created_at"}})
        obj = Stamped(id="k", created_at=None)
        result = await (
            cygnet.INSERT(db).INTO(StampedTable).VALUES(obj).ON_CONFLICT_DO_NOTHING()
        )
        assert result is None
        assert obj.created_at is None

    async def test_upsert_returning_no_row_raises(self):
        db = DefaultsFakeDB(rows=[], defaults={"widgets": {"created_at"}})
        w = Widget(id=7, name="Gear", created_at=None)
        with pytest.raises(RuntimeError, match="UPSERT…RETURNING produced no row"):
            await cygnet.save(db, w)


@dataclasses.dataclass
@cygnet.table("stamped")
class Stamped:
    id: Annotated[str, AppKey]
    created_at: str | None = None


StampedTable = cygnet.Table(Stamped)
