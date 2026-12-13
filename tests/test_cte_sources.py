# test_cte_sources.py — CTE / LATERAL as table sources (#59, #68).
#
# #59: the column-alias list that makes stamped CTE / lateral column names
# the names PG defines, inference from attribute names (including over a
# bare inner SELECT with JOINs) and the columns=[...] width check.
# #68: hydration of bare SELECTs over pseudo-sources, which verbs accept
# which sources, column-name validation against the CTE's own surface,
# WITH() argument validation and recursive_cte(union=True).

from __future__ import annotations

import dataclasses
from typing import Annotated

import pytest

import cygnet
from cygnet.annotations import Column, DBKey
from tests.conftest import Account, AccountTable, FakeDB, LogTable, TaggedTable


@dataclasses.dataclass
class _FieldsModel:
    id: Annotated[int, DBKey]
    # A legitimate model attribute whose name is part of the CTE surface.
    fields: str


_FieldsTable = cygnet.Table(_FieldsModel)


@dataclasses.dataclass
class _KlassModel:
    id: Annotated[int, DBKey]
    # SQL name is a Python keyword; inference must use the attr name.
    klass: Annotated[str, Column("class")]


_KlassTable = cygnet.Table(_KlassModel)


def _count_cte(db: FakeDB, columns: list[str]) -> cygnet.CTE:
    inner = cygnet.SELECT(db, cygnet.fn("count")(AccountTable.id)).FROM(AccountTable)
    return cygnet.cte("counts", inner, columns=columns)


def _recent_lateral(db: FakeDB, columns: list[str] | None) -> cygnet.Lateral:
    inner = (
        cygnet.SELECT(db, cygnet.fn("count")(LogTable.id))
        .FROM(LogTable)
        .WHERE(LogTable.account_id == AccountTable.id)
    )
    return cygnet.lateral("n_logs", inner, columns=columns)


class TestAliasList:
    """#59.1: explicit columns=[...] must reach the SQL."""

    async def test_cte_explicit_columns_emit_alias_list(self):
        db = FakeDB(rows=[])
        c = _count_cte(db, ["total"])
        await cygnet.SELECT(db, c.total).WITH(c).FROM(c)
        assert db.last_sql == (
            "WITH counts(total) AS (SELECT count(accounts.id) FROM accounts) "
            "SELECT counts.total FROM counts"
        )

    async def test_lateral_explicit_columns_emit_alias_list(self):
        db = FakeDB(rows=[])
        lat = _recent_lateral(db, ["total"])
        await (
            cygnet.SELECT(db, AccountTable.name, lat.total)
            .FROM(AccountTable)
            .JOIN_LATERAL(lat)
        )
        assert db.last_sql == (
            "SELECT accounts.name, n_logs.total FROM accounts "
            "INNER JOIN LATERAL (SELECT count(log_entries.id) FROM log_entries "
            "WHERE (log_entries.account_id = accounts.id)) n_logs(total) ON true"
        )

    async def test_cte_mixed_case_column_is_quoted_in_alias_list(self):
        # Without the alias list the outer "Total" names a column PG never
        # defined (the inner name folds), the regression left by #56.
        db = FakeDB(rows=[])
        c = _count_cte(db, ["Total"])
        await cygnet.SELECT(db, c.Total).WITH(c).FROM(c)
        assert db.last_sql == (
            'WITH counts("Total") AS (SELECT count(accounts.id) FROM accounts) '
            'SELECT counts."Total" FROM counts'
        )

    async def test_lateral_mixed_case_column_is_quoted_in_alias_list(self):
        db = FakeDB(rows=[])
        lat = _recent_lateral(db, ["Total"])
        await cygnet.SELECT(db, lat.Total).FROM(AccountTable).LEFT_JOIN_LATERAL(lat)
        assert 'SELECT n_logs."Total" FROM accounts' in db.last_sql
        assert ') n_logs("Total") ON true' in db.last_sql

    async def test_recursive_union_all_is_default(self):
        db = FakeDB(rows=[])
        c = cygnet.recursive_cte("counter", columns=["n"])
        c.anchor = cygnet.SELECT(db, cygnet.lit("1"))
        c.step = cygnet.SELECT(db, c.n + 1).FROM(c).WHERE(c.n < 3)
        await cygnet.SELECT(db, c.n).WITH(c).FROM(c)
        assert db.last_sql == (
            "WITH RECURSIVE counter(n) AS (SELECT 1 UNION ALL "
            "SELECT counter.n + $1 FROM counter WHERE (counter.n < $2)) "
            "SELECT counter.n FROM counter"
        )


class TestWidthCheck:
    """#59: a short alias list would leave trailing columns under their
    inner names, so the length is checked when it can be counted."""

    async def test_too_few_columns_raises(self):
        db = FakeDB(rows=[])
        inner = cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(AccountTable)
        with pytest.raises(ValueError, match="names 1 column.*projects 2"):
            cygnet.cte("c", inner, columns=["id"])

    async def test_too_many_columns_raises(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="names 2 column.*projects 1"):
            _count_cte(db, ["a", "b"])

    async def test_lateral_width_checked(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="projects 1"):
            _recent_lateral(db, ["a", "b"])

    async def test_unrenderable_inner_left_to_render_check(self):
        # Nothing to count: construction succeeds and the executor's own
        # "requires FROM or explicit columns" error fires at render.
        db = FakeDB(rows=[])
        c = cygnet.cte("c", cygnet.SELECT(db), columns=["a"])
        with pytest.raises(ValueError, match="requires FROM or explicit columns"):
            cygnet.SELECT(db, c.a).WITH(c).FROM(c).sql()

    async def test_bare_select_width_counts_join_fields(self):
        db = FakeDB(rows=[])
        inner = (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=LogTable.account_id == AccountTable.id)
        )
        with pytest.raises(ValueError, match="projects 6"):
            cygnet.cte("c", inner, columns=["a", "b", "c"])
        c = cygnet.cte("c", inner, columns=["a", "b", "c", "d", "e", "f"])
        assert c._cols == ["a", "b", "c", "d", "e", "f"]


class TestInference:
    """#59.2 / #59.3: inferred names are the attribute names, over every
    source a bare SELECT projects; the alias list maps the inner SQL
    column names onto them."""

    async def test_explicit_projection_infers_attr_name(self):
        db = FakeDB(rows=[])
        inner = cygnet.SELECT(db, TaggedTable.account_id, TaggedTable.tag).FROM(
            TaggedTable
        )
        c = cygnet.cte("t", inner)
        assert c._cols == ["account_id", "tag"]
        assert not hasattr(c, "tag_name")
        await cygnet.SELECT(db, c.tag).WITH(c).FROM(c)
        assert db.last_sql == (
            "WITH t(account_id, tag) AS (SELECT taggedaccounts.account_id, "
            "taggedaccounts.tag_name FROM taggedaccounts) SELECT t.tag FROM t"
        )

    async def test_bare_select_infers_attr_name(self):
        db = FakeDB(rows=[])
        c = cygnet.cte("t", cygnet.SELECT(db).FROM(TaggedTable))
        assert c._cols == ["account_id", "tag"]

    async def test_keyword_column_name_infers_attr_name(self):
        db = FakeDB(rows=[])
        c = cygnet.cte("k", cygnet.SELECT(db).FROM(_KlassTable))
        assert c._cols == ["id", "klass"]
        await cygnet.SELECT(db, c.klass).WITH(c).FROM(c)
        assert db.last_sql.startswith("WITH k(id, klass) AS (SELECT ")
        assert "_klassmodels.class FROM " in db.last_sql
        assert db.last_sql.endswith("SELECT k.klass FROM k")

    async def test_bare_select_with_join_infers_joined_fields(self):
        db = FakeDB(rows=[])
        inner = (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(TaggedTable, ON=TaggedTable.account_id == AccountTable.id)
        )
        c = cygnet.cte("aj", inner)
        assert c._cols == ["id", "name", "email", "account_id", "tag"]
        await cygnet.SELECT(db, c.tag).WITH(c).FROM(c)
        assert db.last_sql.startswith("WITH aj(id, name, email, account_id, tag) AS (")

    async def test_bare_select_with_join_duplicate_names_rejected(self):
        db = FakeDB(rows=[])
        inner = (
            cygnet.SELECT(db)
            .FROM(AccountTable)
            .JOIN(LogTable, ON=LogTable.account_id == AccountTable.id)
        )
        with pytest.raises(ValueError, match="duplicate column name 'id'.*columns="):
            cygnet.cte("aj", inner)

    async def test_inferred_duplicates_from_projection_rejected(self):
        db = FakeDB(rows=[])
        a2 = AccountTable.AS("a2")
        inner = cygnet.SELECT(db, AccountTable.id, a2.id).FROM(AccountTable)
        with pytest.raises(ValueError, match="duplicate column name 'id'"):
            cygnet.cte("d", inner)


class TestHydration:
    """#68.1: bare SELECTs over a pseudo-source hydrate to namedtuples
    instead of failing after the query has run."""

    async def test_bare_select_from_cte(self):
        db = FakeDB(rows=[(1, "Fred")])
        c = cygnet.cte(
            "a",
            cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(AccountTable),
        )
        [row] = await cygnet.SELECT(db).WITH(c).FROM(c)
        assert isinstance(row, tuple)
        assert (row.id, row.name) == (1, "Fred")

    async def test_bare_select_join_cte(self):
        db = FakeDB(rows=[(1, "Fred", "f@x", 1, 7), (2, "Wilma", "w@x", None, None)])
        c = cygnet.cte(
            "s",
            cygnet.SELECT(db, LogTable.account_id, LogTable.id).FROM(LogTable),
        )
        rows = await (
            cygnet.SELECT(db)
            .WITH(c)
            .FROM(AccountTable)
            .LEFT_JOIN(c, ON=c.account_id == AccountTable.id)
        )
        acc, s = rows[0]
        assert acc == Account(id=1, name="Fred", email="f@x")
        assert (s.account_id, s.id) == (1, 7)
        # An all-NULL chunk on the outer-join side is a miss, as for tables.
        assert rows[1][1] is None

    async def test_bare_select_join_lateral(self):
        db = FakeDB(rows=[(1, "Fred", "f@x", 3)])
        lat = _recent_lateral(db, ["total"])
        [(acc, n)] = await cygnet.SELECT(db).FROM(AccountTable).JOIN_LATERAL(lat)
        assert acc.name == "Fred"
        assert n.total == 3

    async def test_bare_select_from_recursive_cte(self):
        db = FakeDB(rows=[(1,), (2,)])
        c = cygnet.recursive_cte("counter", columns=["n"])
        c.anchor = cygnet.SELECT(db, cygnet.lit("1"))
        c.step = cygnet.SELECT(db, c.n + 1).FROM(c).WHERE(c.n < 2)
        rows = await cygnet.SELECT(db).WITH(c).FROM(c)
        assert [r.n for r in rows] == [1, 2]

    async def test_stream_from_cte(self):
        db = FakeDB(rows=[(5,)])
        c = _count_cte(db, ["total"])
        got = [r async for r in cygnet.SELECT(db).WITH(c).FROM(c).stream()]
        assert got[0].total == 5

    async def test_row_type_falls_back_for_non_identifier_name(self):
        db = FakeDB(rows=[(5,)])
        c = cygnet.cte(
            "my-counts",
            cygnet.SELECT(db, cygnet.fn("count")(AccountTable.id)).FROM(AccountTable),
            columns=["total"],
        )
        assert type(c.row_builder((5,))).__name__ == "Row"


class TestSourcePositions:
    """#68.2: only positions whose renderer can emit a source accept it."""

    @pytest.mark.parametrize(
        "build",
        [
            lambda db, lat: cygnet.SELECT(db, lat.total).FROM(lat),
            lambda db, lat: cygnet.UPDATE(db).SET(AccountTable, name="x").FROM(lat),
            lambda db, lat: cygnet.DELETE(db).FROM(AccountTable).USING(lat),
        ],
        ids=["select-from", "update-from", "delete-using"],
    )
    async def test_lateral_rejected_where_only_its_name_renders(self, build):
        db = FakeDB(rows=[])
        lat = _recent_lateral(db, ["total"])
        with pytest.raises(TypeError, match="does not accept a Lateral"):
            build(db, lat)

    @pytest.mark.parametrize(
        "build",
        [
            lambda db, c: cygnet.INSERT(db).INTO(c),
            lambda db, c: cygnet.UPDATE(db).SET(c, total=1),
            lambda db, c: cygnet.DELETE(db).FROM(c),
        ],
        ids=["insert-into", "update-set", "delete-from"],
    )
    async def test_cte_rejected_as_dml_target(self, build):
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match="cannot be the target"):
            build(db, _count_cte(db, ["total"]))

    async def test_recursive_cte_rejected_as_insert_target(self):
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match="cannot be the target"):
            cygnet.INSERT(db).INTO(cygnet.recursive_cte("r", columns=["n"]))

    @pytest.mark.parametrize(
        "build",
        [
            lambda db: cygnet.INSERT(db).INTO(Account),
            lambda db: cygnet.UPDATE(db).SET(Account, name="x"),
            lambda db: cygnet.DELETE(db).FROM(Account),
        ],
    )
    async def test_dml_target_dataclass_hint(self, build):
        with pytest.raises(TypeError, match=r"Wrap it: cygnet.Table\(Account\)"):
            build(FakeDB())

    async def test_dml_target_other_type(self):
        with pytest.raises(TypeError, match="expects a TableProxy, got str"):
            cygnet.INSERT(FakeDB()).INTO("accounts")  # type: ignore[arg-type]

    async def test_update_with_cte_from(self):
        db = FakeDB(rows=[])
        src = cygnet.cte(
            "src",
            cygnet.SELECT(db, LogTable.account_id, LogTable.message)
            .FROM(LogTable)
            .WHERE(LogTable.id > 10),
        )
        await (
            cygnet.UPDATE(db)
            .WITH(src)
            .SET(AccountTable, name=src.message, email="e")
            .FROM(src)
            .WHERE(AccountTable.id == src.account_id)
            .WHERE(AccountTable.id < 99)
        )
        assert db.last_sql == (
            "WITH src(account_id, message) AS (SELECT log_entries.account_id, "
            "log_entries.message FROM log_entries WHERE (log_entries.id > $1)) "
            "UPDATE accounts SET name = src.message, email = $2 FROM src "
            "WHERE (accounts.id = src.account_id) AND (accounts.id < $3)"
        )
        assert db.last_params == [10, "e", 99]

    async def test_delete_with_cte_using(self):
        db = FakeDB(rows=[])
        src = cygnet.cte(
            "src",
            cygnet.SELECT(db, LogTable.account_id)
            .FROM(LogTable)
            .WHERE(LogTable.id > 5),
        )
        await (
            cygnet.DELETE(db)
            .WITH(src)
            .FROM(AccountTable)
            .USING(src)
            .WHERE(AccountTable.id == src.account_id)
            .WHERE(AccountTable.name == "x")
        )
        assert db.last_sql == (
            "WITH src(account_id) AS (SELECT log_entries.account_id FROM "
            "log_entries WHERE (log_entries.id > $1)) DELETE FROM accounts USING src "
            "WHERE (accounts.id = src.account_id) AND (accounts.name = $2)"
        )
        assert db.last_params == [5, "x"]

    async def test_lateral_still_accepted_by_plain_join(self):
        db = FakeDB(rows=[])
        lat = _recent_lateral(db, ["total"])
        await (
            cygnet.SELECT(db, lat.total)
            .FROM(AccountTable)
            .LEFT_JOIN(lat, ON=cygnet.lit("true"))
        )
        assert db.last_sql == (
            "SELECT n_logs.total FROM accounts LEFT JOIN LATERAL "
            "(SELECT count(log_entries.id) FROM log_entries "
            "WHERE (log_entries.account_id = accounts.id)) n_logs(total) ON true"
        )


class TestColumnNameValidation:
    """#68.3: names are checked before they are stamped as attributes."""

    @pytest.mark.parametrize(
        "name",
        ["table_name", "pk", "fields", "cls", "sql_table", "row_builder"],
    )
    async def test_cte_surface_names_rejected(self, name):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="collides with an internal"):
            _count_cte(db, [name])

    @pytest.mark.parametrize("name", ["_name", "_builder", "_cols", "_alias"])
    async def test_underscore_names_rejected(self, name):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="underscore"):
            _count_cte(db, [name])

    @pytest.mark.parametrize("name", ["anchor", "step", "table_name"])
    async def test_recursive_surface_names_rejected(self, name):
        with pytest.raises(ValueError, match="collides with an internal"):
            cygnet.recursive_cte("r", columns=[name])

    async def test_lateral_surface_names_rejected(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="collides with an internal"):
            _recent_lateral(db, ["pk"])

    async def test_explicit_surface_name_has_no_columns_hint(self):
        db = FakeDB(rows=[])
        inner = cygnet.SELECT(db, cygnet.lit("1")).FROM(AccountTable)
        # Explicit names get no columns= hint; they are the columns= value.
        with pytest.raises(ValueError, match="internal attribute of CTE; rename") as e:
            cygnet.cte("c", inner, columns=["pk"])
        assert "columns=" not in str(e.value)

    async def test_inferred_surface_name_suggests_columns(self):
        db = FakeDB(rows=[])
        inner = cygnet.SELECT(db).FROM(_FieldsTable)
        with pytest.raises(ValueError, match="collides.*pass columns="):
            cygnet.cte("c", inner)
        # The suggested escape hatch works.
        c = cygnet.cte("c", inner, columns=["id", "field_list"])
        assert c._cols == ["id", "field_list"]

    async def test_lateral_label_in_messages(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="^Lateral 'n_logs'"):
            _recent_lateral(db, ["_x"])
        with pytest.raises(TypeError, match=r"a Lateral \('n_logs'\) cannot be"):
            cygnet.INSERT(db).INTO(_recent_lateral(db, ["total"]))

    async def test_explicit_duplicates_rejected(self):
        db = FakeDB(rows=[])
        inner = cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(AccountTable)
        with pytest.raises(ValueError, match="duplicate column name 'a'"):
            cygnet.cte("c", inner, columns=["a", "a"])

    @pytest.mark.parametrize("name", ["my col", "class", "1a"])
    async def test_non_identifier_rejected(self, name):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="not a usable Python identifier"):
            _count_cte(db, [name])

    async def test_bare_string_rejected(self):
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match="must be a list of str"):
            _count_cte(db, "total")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="must be a list of str"):
            cygnet.recursive_cte("r", columns="n")  # type: ignore[arg-type]

    async def test_empty_list_rejected(self):
        db = FakeDB(rows=[])
        with pytest.raises(ValueError, match="at least one column"):
            cygnet.cte("c", cygnet.SELECT(db).FROM(AccountTable), columns=[])

    async def test_non_str_entry_rejected(self):
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match="must be str"):
            _count_cte(db, [1])  # type: ignore[list-item]

    async def test_tuple_columns_accepted(self):
        db = FakeDB(rows=[])
        c = _count_cte(db, ("total",))  # type: ignore[arg-type]
        assert c._cols == ["total"]


class TestWithValidation:
    """#68.4: WITH() rejects what the WITH renderer cannot emit."""

    @pytest.mark.parametrize("verb", ["select", "update", "delete"])
    async def test_select_builder_rejected_with_hint(self, verb):
        db = FakeDB(rows=[])
        builder = {
            "select": cygnet.SELECT(db),
            "update": cygnet.UPDATE(db),
            "delete": cygnet.DELETE(db),
        }[verb]
        with pytest.raises(TypeError, match=r"cygnet.cte\(name, builder\)"):
            builder.WITH(cygnet.SELECT(db).FROM(AccountTable))

    async def test_table_proxy_rejected(self):
        with pytest.raises(TypeError, match="expects a CTE.*got TableProxy"):
            cygnet.SELECT(FakeDB()).WITH(AccountTable)

    async def test_lateral_rejected(self):
        db = FakeDB(rows=[])
        with pytest.raises(TypeError, match="does not accept a Lateral"):
            cygnet.SELECT(db).WITH(_recent_lateral(db, ["total"]))


class TestWithDuplicateNames:
    """WITH names are compared the way PG folds unquoted identifiers (ASCII
    only), across one WITH call and across chained calls: PG raises
    DuplicateAlias for any repeat, so Cygnet refuses it at build time."""

    async def test_same_name_in_one_call_rejected(self):
        db = FakeDB(rows=[])
        a = cygnet.cte("a", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        b = cygnet.cte("a", cygnet.SELECT(db, LogTable.id).FROM(LogTable))
        with pytest.raises(ValueError, match="'a' is defined more than once"):
            cygnet.SELECT(db).WITH(a, b)

    async def test_same_name_across_chained_with_rejected(self):
        db = FakeDB(rows=[])
        a = cygnet.cte("a", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        with pytest.raises(ValueError, match="'a' is defined more than once"):
            cygnet.SELECT(db).WITH(a).WITH(a)

    async def test_ascii_case_folded_names_rejected(self):
        db = FakeDB(rows=[])
        upper = cygnet.cte("C", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        lower = cygnet.cte("c", cygnet.SELECT(db, LogTable.id).FROM(LogTable))
        with pytest.raises(ValueError, match="defined more than once"):
            cygnet.SELECT(db).WITH(upper, lower)

    async def test_recursive_and_regular_same_name_rejected(self):
        db = FakeDB(rows=[])
        rec = cygnet.recursive_cte("n", columns=["v"])
        rec.anchor = cygnet.SELECT(db, cygnet.lit("1"))
        rec.step = cygnet.SELECT(db, rec.v + 1).FROM(rec).WHERE(rec.v < 3)
        reg = cygnet.cte("n", cygnet.SELECT(db, LogTable.id).FROM(LogTable))
        with pytest.raises(ValueError, match="'n' is defined more than once"):
            cygnet.SELECT(db).WITH(rec, reg)

    async def test_non_ascii_names_are_not_folded(self):
        """PG keeps 'É' and 'é' distinct when unquoted, so they must not
        be treated as duplicates."""
        db = FakeDB(rows=[])
        upper = cygnet.cte("É", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        lower = cygnet.cte("é", cygnet.SELECT(db, LogTable.id).FROM(LogTable))
        cygnet.SELECT(db).WITH(upper, lower)

    async def test_update_duplicate_rejected(self):
        db = FakeDB(rows=[])
        a = cygnet.cte("a", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        with pytest.raises(ValueError, match="'a' is defined more than once"):
            cygnet.UPDATE(db).SET(AccountTable, name="x").WITH(a).WITH(a)

    async def test_delete_duplicate_rejected(self):
        db = FakeDB(rows=[])
        a = cygnet.cte("a", cygnet.SELECT(db, AccountTable.id).FROM(AccountTable))
        with pytest.raises(ValueError, match="'a' is defined more than once"):
            cygnet.DELETE(db).FROM(AccountTable).WITH(a, a)


class TestRecursiveUnion:
    """#68.5: union=True selects the cycle-terminating UNION form."""

    async def test_union_true_renders_union(self):
        db = FakeDB(rows=[])
        c = cygnet.recursive_cte("g", columns=["node"], union=True)
        c.anchor = cygnet.SELECT(db, cygnet.lit("1"))
        c.step = cygnet.SELECT(db, c.node + 1).FROM(c).WHERE(c.node < 3)
        await cygnet.SELECT(db, c.node).WITH(c).FROM(c)
        assert db.last_sql.startswith(
            "WITH RECURSIVE g(node) AS (SELECT 1 UNION SELECT g.node + $1 FROM g "
        )
        assert "UNION ALL" not in db.last_sql
