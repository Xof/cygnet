# test_identifier_quoting.py — Regression tests for #56: column and table
# names are quoted at render time when PostgreSQL would not read them back
# unchanged (keywords, uppercase, spaces, embedded quotes).
#
# Every render site that emits a column or table name is exercised with a
# reserved-word column ("order"), a mixed-case column ("MixedCase"), and
# reserved-word / space-containing / schema-qualified table names.  The
# FakeDB-captured SQL is what PostgreSQL would receive; the integration suite
# (tests/integration/test_identifier_quoting.py) runs the same shapes live.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import AppKey, Column, DBKey, _Column
from cygnet.ident import quote_ident, quote_table_name
from tests.conftest import DefaultsFakeDB, FakeDB


@cygnet.table("cs")
@dataclasses.dataclass
class CS:
    id: Annotated[int, DBKey]
    order_: Annotated[str, Column("order")]
    mixed: Annotated[str, Column("MixedCase")]


CST = cygnet.Table(CS)


@cygnet.table("order")
@dataclasses.dataclass
class OrderRow:
    id: Annotated[int, DBKey]
    v: int


OT = cygnet.Table(OrderRow)


@cygnet.table("My Table")
@dataclasses.dataclass
class Spaced:
    id: Annotated[int, DBKey]
    v: int


ST = cygnet.Table(Spaced)


@cygnet.table("public.plain_rows")
@dataclasses.dataclass
class Qualified:
    id: Annotated[int, DBKey]
    v: int


QT = cygnet.Table(Qualified)


class TestQuoteIdent:
    @pytest.mark.parametrize("name", ["accounts", "tag_name", "_x", "a1"])
    def test_plain_lowercase_names_stay_bare(self, name):
        assert quote_ident(name) == name

    # Categories checked against pg_get_keywords() on PostgreSQL 18:
    # R = reserved, C = col_name, T = type_func_name.
    @pytest.mark.parametrize(
        "name",
        ["order", "user", "select", "int", "time", "values", "left", "right"],
    )
    def test_non_unreserved_keywords_are_quoted(self, name):
        assert quote_ident(name) == f'"{name}"'

    # catcode U: PostgreSQL's quote_ident() leaves these bare, and so do we.
    @pytest.mark.parametrize(
        "name", ["name", "value", "label", "version", "others", "data", "type"]
    )
    def test_unreserved_keywords_stay_bare(self, name):
        assert quote_ident(name) == name

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("MixedCase", '"MixedCase"'),
            ("My Table", '"My Table"'),
            ("1abc", '"1abc"'),
            ("$x", '"$x"'),
            # quote_ident() quotes a non-leading "$" too.
            ("a$b", '"a$b"'),
            ("a-b", '"a-b"'),
            ('a"b', '"a""b"'),
        ],
    )
    def test_non_bare_names_are_quoted_with_quotes_doubled(self, name, expected):
        assert quote_ident(name) == expected

    def test_empty_name_raises(self):
        with pytest.raises(ValueError, match="empty"):
            quote_ident("")


class TestQuoteTableName:
    def test_schema_qualified_parts_quoted_independently(self):
        assert quote_table_name("public.users") == "public.users"
        assert quote_table_name("Sales.order") == '"Sales"."order"'

    def test_empty_dotted_part_raises(self):
        with pytest.raises(ValueError, match="empty dotted part"):
            quote_table_name("public.")

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            quote_table_name("")

    def test_pre_quoted_part_raises(self):
        with pytest.raises(ValueError, match="already quoted"):
            quote_table_name('"My Table"')


class TestColumnQuoting:
    async def test_select_and_where_quote_columns(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(CST).WHERE(CST.order_ == "x").ORDER_BY(CST.mixed)
        assert db.last_sql == (
            'SELECT cs.id, cs."order", cs."MixedCase" FROM cs '
            'WHERE (cs."order" = $1) ORDER BY cs."MixedCase" ASC'
        )

    async def test_insert_quotes_column_list(self):
        sql, _ = cygnet.INSERT(FakeDB()).INTO(CST).VALUES(CS(None, "a", "b")).sql()
        assert sql == (
            'INSERT INTO cs ("order", "MixedCase") VALUES ($1, $2) RETURNING id'
        )

    async def test_update_quotes_set_target(self):
        sql, _ = cygnet.UPDATE(FakeDB()).SET(CST, order_="z").WHERE(CST.id == 1).sql()
        assert sql == 'UPDATE cs SET "order" = $1 WHERE (cs.id = $2)'

    async def test_save_quotes_upsert_lists(self):
        db = FakeDB()
        await cygnet.save(db, CS(1, "a", "b"))
        assert db.last_sql == (
            'INSERT INTO cs (id, "order", "MixedCase") VALUES ($1, $2, $3) '
            'ON CONFLICT (id) DO UPDATE SET "order" = EXCLUDED."order", '
            '"MixedCase" = EXCLUDED."MixedCase"'
        )

    async def test_save_quotes_keyword_pk(self):
        @cygnet.table("kp")
        @dataclasses.dataclass
        class KP:
            key: Annotated[int, AppKey, Column("user")]

        db = FakeDB()
        await cygnet.save(db, KP(1))
        assert db.last_sql == (
            'INSERT INTO kp ("user") VALUES ($1) '
            'ON CONFLICT ("user") DO UPDATE SET "user" = EXCLUDED."user"'
        )

    async def test_create_quotes_columns_and_returning(self):
        db = FakeDB(rows=[(7,)])
        await cygnet.create(db, CS(None, "a", "b"))
        assert db.last_sql == (
            'INSERT INTO cs ("order", "MixedCase") VALUES ($1, $2) RETURNING id'
        )

    async def test_on_conflict_target_and_actions_quote_columns(self):
        b = cygnet.INSERT(FakeDB()).INTO(CST).VALUES(CS(None, "a", "b"))
        sql, _ = b.ON_CONFLICT(CST.order_).DO_UPDATE_FROM_EXCLUDED(CST.mixed).sql()
        assert (
            'ON CONFLICT ("order") DO UPDATE SET "MixedCase" = EXCLUDED."MixedCase"'
            in sql
        )
        b = cygnet.INSERT(FakeDB()).INTO(CST).VALUES(CS(None, "a", "b"))
        sql, _ = b.ON_CONFLICT(CST.mixed).DO_UPDATE(order_="q").sql()
        assert 'ON CONFLICT ("MixedCase") DO UPDATE SET "order" = $3' in sql

    async def test_insert_select_quotes_target_columns(self):
        src = cygnet.SELECT(FakeDB(), CST.order_, CST.mixed).FROM(CST)
        sql, _ = cygnet.INSERT(FakeDB()).INTO(CST).SELECT(src).sql()
        assert sql.startswith('INSERT INTO cs ("order", "MixedCase") SELECT ')
        src = cygnet.SELECT(FakeDB(), CST.order_).FROM(CST)
        sql, _ = (
            cygnet.INSERT(FakeDB()).INTO(CST).SELECT(src, columns=["MixedCase"]).sql()
        )
        assert sql.startswith('INSERT INTO cs ("MixedCase") SELECT ')

    async def test_bulk_values_quotes_column_list(self):
        rows = [CS(None, "a", "b"), CS(None, "c", "d")]
        sql, _ = cygnet.INSERT(FakeDB()).INTO(CST).BULK_VALUES(rows).sql()
        assert sql == (
            'INSERT INTO cs ("order", "MixedCase") VALUES ($1, $2), ($3, $4) '
            "RETURNING id"
        )

    async def test_defaulted_mixed_case_column_quoted_in_returning(self):
        # The DEFAULT-omitted column comes back through RETURNING, which must
        # quote it; the defaults map is keyed by raw attname.
        db = DefaultsFakeDB(rows=[(1, "dflt")], defaults={"cs": {"id", "MixedCase"}})
        obj = CS(None, "a", None)  # type: ignore[arg-type]
        await cygnet.INSERT(db).INTO(CST).VALUES(obj)
        assert db.last_sql == (
            'INSERT INTO cs ("order") VALUES ($1) RETURNING id, "MixedCase"'
        )
        assert obj.mixed == "dflt"

    def test_recursive_cte_column_list_quoted_to_match_references(self):
        r = cygnet.recursive_cte("walk", columns=["id", "Depth"])
        r.anchor = cygnet.SELECT(FakeDB(), CST.id, cygnet.lit("1")).FROM(CST)
        r.step = cygnet.SELECT(FakeDB(), CST.id, cygnet.lit("2")).FROM(CST)
        sql, _ = cygnet.SELECT(FakeDB(), r.Depth).WITH(r).FROM(r).sql()
        assert sql.startswith('WITH RECURSIVE walk(id, "Depth") AS (')
        assert sql.endswith('SELECT walk."Depth" FROM walk')


class TestUnreservedKeywordNames:
    async def test_unreserved_keyword_columns_and_table_render_bare(self):
        @cygnet.table("value")
        @dataclasses.dataclass
        class V:
            id: Annotated[int, DBKey]
            name: str
            t: Annotated[str, Column("time")]

        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(cygnet.Table(V)).WHERE(cygnet.Table(V).name == "x")
        assert db.last_sql == (
            'SELECT value.id, value.name, value."time" FROM value '
            "WHERE (value.name = $1)"
        )


class TestTableQuoting:
    async def test_reserved_table_name(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OT)
        assert db.last_sql == 'SELECT "order".id, "order".v FROM "order"'

    async def test_reserved_table_name_with_alias(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OT.AS("a"))
        assert db.last_sql == 'SELECT a.id, a.v FROM "order" AS a'

    async def test_table_name_with_space_in_join(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OT).JOIN(ST, ON=ST.id == OT.id)
        assert db.last_sql == (
            'SELECT "order".id, "order".v, "My Table".id, "My Table".v '
            'FROM "order" INNER JOIN "My Table" ON "My Table".id = "order".id'
        )

    async def test_schema_qualified_table_unchanged(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(QT)
        assert db.last_sql == (
            "SELECT public.plain_rows.id, public.plain_rows.v FROM public.plain_rows"
        )

    async def test_dml_quotes_table_names(self):
        sql, _ = cygnet.INSERT(FakeDB()).INTO(OT).VALUES(OrderRow(None, 1)).sql()
        assert sql == 'INSERT INTO "order" (v) VALUES ($1) RETURNING id'
        sql, _ = (
            cygnet.UPDATE(FakeDB()).SET(OT, v=2).FROM(ST).WHERE(OT.id == ST.id).sql()
        )
        assert sql == (
            'UPDATE "order" SET v = $1 FROM "My Table" '
            'WHERE ("order".id = "My Table".id)'
        )
        sql, _ = cygnet.DELETE(FakeDB()).FROM(OT).USING(ST).WHERE(OT.id == ST.id).sql()
        assert sql == (
            'DELETE FROM "order" USING "My Table" WHERE ("order".id = "My Table".id)'
        )

    async def test_truncate_quotes_table_names(self):
        db = FakeDB()
        await cygnet.TRUNCATE(db, OT, ST)
        assert db.last_sql == 'TRUNCATE TABLE "order", "My Table"'

    async def test_for_update_of_quotes_table_name(self):
        db = FakeDB(rows=[])
        await cygnet.SELECT(db).FROM(OT).FOR_UPDATE(of=[OT])
        assert db.last_sql.endswith('FOR UPDATE OF "order"')

    async def test_column_defaults_receives_quoted_table_name(self):
        # to_regclass parses its argument as SQL: an unquoted "My Table"
        # resolves to NULL and silently disables DEFAULT-aware INSERT.
        seen: list[str] = []

        class Recording(FakeDB):
            async def column_defaults(self, table_name: str) -> set[str]:
                seen.append(table_name)
                return set()

        db = Recording(rows=[(1,)])
        cygnet.flush_column_defaults(db)
        await cygnet.INSERT(db).INTO(ST).VALUES(Spaced(None, 1))
        await cygnet.INSERT(db).INTO(ST).VALUES(Spaced(None, 2))
        # Second insert hits the cache, which is keyed by the raw name.
        assert seen == ['"My Table"']

    async def test_uncached_adapter_also_receives_quoted_table_name(self):
        # Adapters that refuse weak references skip the cache; that path
        # must hand over the quoted name too.
        class Slotted:
            __slots__ = ("seen",)

            def __init__(self) -> None:
                self.seen: list[str] = []

            async def column_defaults(self, table_name: str) -> set[str]:
                self.seen.append(table_name)
                return set()

            async def execute_one(self, sql: str, params: list) -> tuple:
                return (1,)

        db = Slotted()
        await cygnet.INSERT(db).INTO(ST).VALUES(Spaced(None, 1))  # type: ignore[arg-type]
        assert db.seen == ['"My Table"']


class TestEmptyNames:
    def test_empty_column_raises(self):
        with pytest.raises(ValueError, match="Column"):
            Column("")

    def test_empty_table_raises(self):
        with pytest.raises(ValueError, match="empty"):
            cygnet.table("")

    @pytest.mark.parametrize("name", ['"Users', 'Users"', '"my.table"'])
    def test_partially_quoted_table_raises(self, name):
        with pytest.raises(ValueError, match="already quoted"):
            quote_table_name(name)

    def test_pre_quoted_column_raises(self):
        with pytest.raises(ValueError, match="already quoted"):
            Column('"order"')

    def test_pre_quoted_table_raises_at_decorator(self):
        with pytest.raises(ValueError, match="already quoted"):
            cygnet.table('"Users"')

    def test_directly_built_empty_column_is_not_ignored(self):
        @dataclasses.dataclass
        class E1:
            id: Annotated[int, DBKey]
            v: Annotated[int, _Column("")]

        with pytest.raises(ValueError, match=r"E1\.v: Column name must not be empty"):
            cygnet.Table(E1)

    def test_hand_set_empty_table_name_is_not_ignored(self):
        @dataclasses.dataclass
        class E2:
            id: Annotated[int, DBKey]

        E2.__cygnet_table__ = ""  # type: ignore[attr-defined]
        with pytest.raises(ValueError, match=r"E2\.__cygnet_table__ must not be empty"):
            cygnet.Table(E2)

    # A hand-set __cygnet_table__ skips @table's own validation, so Table()
    # is where quote_table_name's error is caught and re-wrapped with the
    # class name (the bare message does not say which model is at fault).
    def test_hand_set_pre_quoted_table_name_names_the_class(self):
        @dataclasses.dataclass
        class E3:
            id: Annotated[int, DBKey]

        E3.__cygnet_table__ = '"x"'  # type: ignore[attr-defined]
        with pytest.raises(
            ValueError, match=r"^E3: table name '\"x\"' is already quoted"
        ):
            cygnet.Table(E3)

    def test_hand_set_empty_dotted_part_names_the_class(self):
        @dataclasses.dataclass
        class E4:
            id: Annotated[int, DBKey]

        E4.__cygnet_table__ = "a..b"  # type: ignore[attr-defined]
        with pytest.raises(
            ValueError, match=r"^E4: table name 'a\.\.b' has an empty dotted part"
        ):
            cygnet.Table(E4)


class TestIdentifierInputBoundary:
    # #92: every public entry point that takes an identifier rejects a
    # non-str with TypeError and an empty or NUL-containing str with
    # ValueError, at the call, instead of failing obscurely later or
    # rendering broken SQL.

    @staticmethod
    def _inner():
        return cygnet.SELECT(FakeDB(), CST.id).FROM(CST)

    @staticmethod
    def _entry_points():
        def on_conflict(name):
            b = cygnet.INSERT(FakeDB()).INTO(CST).VALUES(CS(None, "a", "b"))
            return b.ON_CONFLICT_CONSTRAINT(name)

        return [
            ("Column", Column),
            ("table", cygnet.table),
            ("AS", CST.AS),
            ("cte", lambda n: cygnet.cte(n, TestIdentifierInputBoundary._inner())),
            (
                "lateral",
                lambda n: cygnet.lateral(n, TestIdentifierInputBoundary._inner()),
            ),
            ("recursive_cte", lambda n: cygnet.recursive_cte(n, columns=["n"])),
            ("ON_CONFLICT_CONSTRAINT", on_conflict),
        ]

    @pytest.mark.parametrize("bad", [5, None, b"name"])
    def test_non_str_raises_type_error(self, bad):
        for label, fn in self._entry_points():
            with pytest.raises(TypeError, match="must be a str"):
                fn(bad)
                pytest.fail(f"{label} accepted {bad!r}")

    @pytest.mark.parametrize("bad", ["", "a\x00b"])
    def test_empty_or_nul_raises_value_error(self, bad):
        for label, fn in self._entry_points():
            with pytest.raises(ValueError, match="empty|NUL"):
                fn(bad)
                pytest.fail(f"{label} accepted {bad!r}")

    def test_quote_ident_rejects_nul(self):
        with pytest.raises(ValueError, match="NUL"):
            quote_ident("a\x00b")

    def test_empty_alias_no_longer_returns_unaliased_proxy(self):
        with pytest.raises(ValueError, match="empty"):
            CST.AS("")

    def test_pre_quoted_cte_and_alias_names_still_render_as_given(self):
        # ADR 0039: CTE names and aliases are emitted verbatim, so a caller
        # who pre-quotes them must keep working.
        c = cygnet.cte('"My CTE"', self._inner())
        a = CST.AS('"A"')
        sql, _ = cygnet.SELECT(FakeDB(), c.id).WITH(c).FROM(c).sql()
        assert sql.startswith('WITH "My CTE"(id) AS (')
        sql, _ = cygnet.SELECT(FakeDB(), a.id).FROM(a).sql()
        assert sql == 'SELECT "A".id FROM cs AS "A"'
