# test_insert_defaults.py — INSERT paths whose column list can shrink to
# nothing, and the DEFAULT handling that decides which columns are emitted.
#
# Covers three defects that share the DEFAULT-omission machinery in the
# executor (_extract_insert_fields / _render_insert / run_create /
# _render_bulk_insert):
#   #58   an empty column list rendered "() VALUES ()" (a PG syntax error);
#         it must render DEFAULT VALUES (single row) or "(pk) VALUES (DEFAULT)"
#         per row (bulk), and an INSERT with no value source at all raises.
#   #64.1 BULK_VALUES ignored column_defaults, sending NULL where single-row
#         INSERT lets the DEFAULT fire; bulk now emits a per-cell DEFAULT.
#   #64.2 kwargs INSERT bound NULL for fields the caller never named.
# Exact SQL is asserted throughout so the empty/DEFAULT shapes are pinned.

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import AppKey, DBKey
from tests.conftest import DefaultsFakeDB, EventTable, FakeDB


@dataclasses.dataclass
@cygnet.table("ws")
class W:
    id: Annotated[int | None, DBKey] = None


@dataclasses.dataclass
@cygnet.table("wd")
class WD:
    id: Annotated[int | None, DBKey] = None
    status: str | None = None


@dataclasses.dataclass
@cygnet.table("ek")
class EK:
    id: Annotated[str, AppKey]
    status: str | None = None


@dataclasses.dataclass
@cygnet.table("t2")
class T2:
    id: Annotated[int | None, DBKey] = None
    name: str | None = None
    status: str | None = None


WT = cygnet.Table(W)
WDT = cygnet.Table(WD)
EKT = cygnet.Table(EK)
T2T = cygnet.Table(T2)

WD_DEFAULTS = {"wd": {"status"}}


class TestEmptyColumnListSingleRow:
    """#58: a single-row INSERT whose every field is omitted renders
    DEFAULT VALUES, keeping RETURNING (and ON CONFLICT) intact."""

    def test_dbkey_only_obj_renders_default_values(self):
        sql = cygnet.INSERT(FakeDB()).INTO(WT).VALUES(W()).sql()
        assert sql == ("INSERT INTO ws DEFAULT VALUES RETURNING id", [])

    def test_values_with_no_arguments_renders_default_values(self):
        sql = cygnet.INSERT(FakeDB()).INTO(WT).VALUES().sql()
        assert sql == ("INSERT INTO ws DEFAULT VALUES RETURNING id", [])

    def test_default_values_keeps_on_conflict_before_returning(self):
        sql = (
            cygnet.INSERT(FakeDB()).INTO(WT).VALUES(W()).ON_CONFLICT_DO_NOTHING().sql()
        )
        assert sql == (
            "INSERT INTO ws DEFAULT VALUES ON CONFLICT DO NOTHING RETURNING id",
            [],
        )

    def test_insert_without_value_source_raises_on_sql(self):
        with pytest.raises(ValueError, match="VALUES / BULK_VALUES / SELECT"):
            cygnet.INSERT(FakeDB()).INTO(WT).sql()

    def test_empty_values_then_bulk_values_raises(self):
        # An argument-less VALUES() means DEFAULT VALUES; a later value source
        # must not silently replace it.
        b = cygnet.INSERT(FakeDB()).INTO(WT).VALUES()
        with pytest.raises(ValueError, match="cannot combine VALUES with BULK_VALUES"):
            b.BULK_VALUES([W()])

    def test_empty_values_then_select_raises(self):
        db = FakeDB()
        b = cygnet.INSERT(db).INTO(WT).VALUES()
        with pytest.raises(ValueError, match="cannot combine SELECT"):
            b.SELECT(cygnet.SELECT(db, WT.id).FROM(WT))

    def test_values_none_positional_raises_type_error(self):
        # VALUES(None) used to share the argument-less path and insert an
        # all-default row; an explicit None is a None object passed by
        # mistake, so it must raise rather than mean DEFAULT VALUES (#97).
        with pytest.raises(TypeError, match=r"VALUES\(None\)"):
            cygnet.INSERT(FakeDB()).INTO(WT).VALUES(None)

    def test_values_none_keyword_raises_type_error(self):
        with pytest.raises(TypeError, match=r"VALUES\(None\)"):
            cygnet.INSERT(FakeDB()).INTO(WT).VALUES(obj=None)

    async def test_insert_without_value_source_raises_on_await(self):
        db = FakeDB(rows=[(1,)])
        with pytest.raises(ValueError, match="VALUES / BULK_VALUES / SELECT"):
            await cygnet.INSERT(db).INTO(WT)
        assert db.calls == []

    async def test_insert_all_defaulted_renders_default_values(self):
        db = DefaultsFakeDB(rows=[(7, "new")], defaults=WD_DEFAULTS)
        obj = WD()
        pk = await cygnet.INSERT(db).INTO(WDT).VALUES(obj)
        assert db.last_sql == "INSERT INTO wd DEFAULT VALUES RETURNING id, status"
        assert db.last_params == []
        assert pk == 7
        assert (obj.id, obj.status) == (7, "new")

    async def test_create_all_defaulted_renders_default_values(self):
        db = DefaultsFakeDB(rows=[(7, "new")], defaults=WD_DEFAULTS)
        obj = await cygnet.create(db, WD())
        assert db.last_sql == "INSERT INTO wd DEFAULT VALUES RETURNING id, status"
        assert db.last_params == []
        assert (obj.id, obj.status) == (7, "new")

    async def test_create_dbkey_only_renders_default_values(self):
        db = FakeDB(rows=[(3,)])
        obj = await cygnet.create(db, W())
        assert db.last_sql == "INSERT INTO ws DEFAULT VALUES RETURNING id"
        assert obj.id == 3

    async def test_save_new_all_defaulted_renders_default_values(self):
        # DBKey-None save() takes the INSERT path; the upsert branch always
        # emits the (non-None) PK, so it never reaches an empty list.
        db = DefaultsFakeDB(rows=[(9, "new")], defaults=WD_DEFAULTS)
        obj = WD()
        await cygnet.save(db, obj)
        assert db.last_sql == "INSERT INTO wd DEFAULT VALUES RETURNING id, status"
        assert (obj.id, obj.status) == (9, "new")

    async def test_create_appkey_with_all_defaulted_fields(self):
        # AppKey is always emitted, so this is the non-empty control: the
        # DEFAULT omission still applies to the remaining field.
        db = DefaultsFakeDB(rows=[("new",)], defaults={"ek": {"status"}})
        obj = await cygnet.create(db, EK("a"))
        assert db.last_sql == "INSERT INTO ek (id) VALUES ($1) RETURNING status"
        assert obj.status == "new"


class TestEmptyColumnListBulk:
    """#58 (bulk): with no emitted columns, each row becomes (DEFAULT) on
    the PK column so RETURNING still yields one generated key per row."""

    def test_bulk_dbkey_only_sql(self):
        sql = cygnet.INSERT(FakeDB()).INTO(WT).BULK_VALUES([W(), W()]).sql()
        assert sql == (
            "INSERT INTO ws (id) VALUES (DEFAULT), (DEFAULT) RETURNING id",
            [],
        )

    async def test_bulk_dbkey_only_populates_pks(self):
        db = FakeDB(rows=[(1,), (2,)])
        objs = [W(), W()]
        pks = await cygnet.INSERT(db).INTO(WT).BULK_VALUES(objs)
        assert pks == [1, 2]
        assert [o.id for o in objs] == [1, 2]


class TestBulkPerCellDefault:
    """#64.1: a None cell in a DEFAULT-bearing column renders DEFAULT (no
    param); RETURNING fetches the column and only DEFAULT cells are patched."""

    async def test_mixed_rows_emit_default_only_for_none_cells(self):
        # Row 2's RETURNING value differs from what was sent, to prove that
        # explicitly supplied cells are not overwritten by the patch-back.
        db = DefaultsFakeDB(rows=[(1, "new"), (2, "other")], defaults=WD_DEFAULTS)
        objs = [WD(), WD(status="set")]
        pks = await cygnet.INSERT(db).INTO(WDT).BULK_VALUES(objs)
        assert db.last_sql == (
            "INSERT INTO wd (status) VALUES (DEFAULT), ($1) RETURNING id, status"
        )
        assert db.last_params == ["set"]
        assert pks == [1, 2]
        assert [(o.id, o.status) for o in objs] == [(1, "new"), (2, "set")]

    async def test_no_default_cells_keeps_plain_returning(self):
        db = DefaultsFakeDB(rows=[(1,), (2,)], defaults=WD_DEFAULTS)
        await cygnet.INSERT(db).INTO(WDT).BULK_VALUES([WD(status="a"), WD(status="b")])
        assert db.last_sql == ("INSERT INTO wd (status) VALUES ($1), ($2) RETURNING id")
        assert db.last_params == ["a", "b"]

    async def test_param_numbering_skips_default_cells(self):
        db = DefaultsFakeDB(
            rows=[(1, "x"), (2, "y"), (3, "z")], defaults={"t2": {"status"}}
        )
        objs = [T2(name="a"), T2(name="b", status="s"), T2(name="c")]
        await cygnet.INSERT(db).INTO(T2T).BULK_VALUES(objs)
        assert db.last_sql == (
            "INSERT INTO t2 (name, status) VALUES ($1, DEFAULT), ($2, $3), "
            "($4, DEFAULT) RETURNING id, status"
        )
        assert db.last_params == ["a", "b", "s", "c"]
        assert [o.status for o in objs] == ["x", "s", "z"]

    async def test_appkey_bulk_with_default_cells_returns_and_patches(self):
        db = DefaultsFakeDB(rows=[("new",), ("ignored",)], defaults={"ek": {"status"}})
        objs = [EK("a"), EK("b", status="x")]
        result = await cygnet.INSERT(db).INTO(EKT).BULK_VALUES(objs)
        assert db.last_sql == (
            "INSERT INTO ek (id, status) VALUES ($1, DEFAULT), ($2, $3) "
            "RETURNING status"
        )
        assert db.last_params == ["a", "b", "x"]
        assert result is None
        assert [o.status for o in objs] == ["new", "x"]

    async def test_appkey_bulk_without_default_cells_has_no_returning(self):
        db = DefaultsFakeDB(rows=[], defaults={"ek": {"status"}})
        result = await cygnet.INSERT(db).INTO(EKT).BULK_VALUES([EK("a", status="x")])
        assert db.last_sql == "INSERT INTO ek (id, status) VALUES ($1, $2)"
        assert result is None

    async def test_appkey_bulk_returning_row_count_mismatch_raises(self):
        db = DefaultsFakeDB(rows=[("new",)], defaults={"ek": {"status"}})
        with pytest.raises(RuntimeError, match="expected 2 RETURNING rows"):
            await cygnet.INSERT(db).INTO(EKT).BULK_VALUES([EK("a"), EK("b")])

    async def test_appkey_none_in_first_row_raises(self):
        # Row 0 used to go through _extract_insert_fields; it now runs in the
        # inline loop, which must raise with the same message.
        db = DefaultsFakeDB(rows=[], defaults={"ek": {"status"}})
        with pytest.raises(ValueError, match="EK.id is AppKey but value is None"):
            await cygnet.INSERT(db).INTO(EKT).BULK_VALUES([EK(None), EK("b")])  # type: ignore[arg-type]
        assert db.calls == []

    def test_sql_does_not_introspect_and_binds_none(self):
        # .sql() is synchronous and cannot call column_defaults, so it shows
        # the shape without DEFAULT omission, as single-row .sql() does.
        db = DefaultsFakeDB(defaults=WD_DEFAULTS)
        sql = cygnet.INSERT(db).INTO(WDT).BULK_VALUES([WD(), WD()]).sql()
        assert sql == (
            "INSERT INTO wd (status) VALUES ($1), ($2) RETURNING id",
            [None, None],
        )


class TestKwargsInsertOmitsUnnamedFields:
    """#64.2: VALUES(**kwargs) emits only the named fields, so the schema
    DEFAULT (or NULL default) applies to the rest even without
    column_defaults."""

    def test_unnamed_fields_are_not_emitted(self):
        sql = cygnet.INSERT(FakeDB()).INTO(T2T).VALUES(name="k").sql()
        assert sql == ("INSERT INTO t2 (name) VALUES ($1) RETURNING id", ["k"])

    def test_explicit_none_is_still_emitted(self):
        sql = cygnet.INSERT(FakeDB()).INTO(T2T).VALUES(name="k", status=None).sql()
        assert sql == (
            "INSERT INTO t2 (name, status) VALUES ($1, $2) RETURNING id",
            ["k", None],
        )

    def test_missing_appkey_in_kwargs_raises(self):
        with pytest.raises(ValueError, match="is AppKey but value is None"):
            cygnet.INSERT(FakeDB()).INTO(EventTable).VALUES(name="x").sql()

    async def test_unnamed_defaulted_field_not_in_returning(self):
        # Nothing was omitted on the caller's behalf, so there is no object
        # to patch and RETURNING carries only the PK.
        db = DefaultsFakeDB(rows=[(4,)], defaults={"t2": {"status"}})
        pk = await cygnet.INSERT(db).INTO(T2T).VALUES(name="k")
        assert db.last_sql == "INSERT INTO t2 (name) VALUES ($1) RETURNING id"
        assert pk == 4
