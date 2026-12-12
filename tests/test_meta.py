# test_meta.py — Tests for dataclass introspection (TableMeta / FieldMeta).
#
# Covers field discovery, table naming (default and @cygnet.table override),
# column renaming (Column("...")), PK detection (DBKey/AppKey), error cases
# (non-dataclass, duplicate PK, frozen + DBKey), inheritance, and caching.

from __future__ import annotations

import abc
import dataclasses
import enum
from typing import Annotated, Optional

import pytest

import cygnet
from cygnet.annotations import AppKey, Column, DBKey
from cygnet.meta import TableMeta
from tests.conftest import Account, Event, LogEntry, TaggedAccount


# A hashable dataclass *instance* (frozen, so eq=True still yields __hash__)
# is a non-class target that dataclasses.is_dataclass() nevertheless accepts.
@dataclasses.dataclass(frozen=True)
class _FrozenAppKeyModel:
    id: Annotated[str, AppKey]


class TestTableMeta:
    def test_basic_fields(self):
        meta = TableMeta(Account)
        assert [f.attr_name for f in meta.fields] == ["id", "name", "email"]

    def test_default_table_name(self):
        assert TableMeta(Account).table_name == "accounts"

    def test_explicit_table_name(self):
        assert TableMeta(LogEntry).table_name == "log_entries"

    def test_column_name_override(self):
        meta = TableMeta(TaggedAccount)
        tag_field = next(f for f in meta.fields if f.attr_name == "tag")
        assert tag_field.column_name == "tag_name"

    def test_column_name_default(self):
        meta = TableMeta(Account)
        name_field = next(f for f in meta.fields if f.attr_name == "name")
        assert name_field.column_name == "name"

    def test_dbkey_recognised(self):
        meta = TableMeta(Account)
        assert meta.pk is not None
        assert meta.pk.attr_name == "id"
        assert meta.pk.primary_key == DBKey

    def test_appkey_recognised(self):
        meta = TableMeta(Event)
        assert meta.pk is not None
        assert meta.pk.primary_key == AppKey

    def test_no_pk_raises_at_introspection(self):
        """Models without a PK are rejected at introspection time, not
        deferred to the first save()/get() call."""

        @dataclasses.dataclass
        class Keyless:
            name: str

        with pytest.raises(TypeError, match="no primary key"):
            TableMeta(Keyless)

    def test_failed_introspection_evicts_cache(self):
        """S26: a class that raises during introspection must not leave a
        half-built TableMeta entry in the cache.  Otherwise a subsequent
        TableMeta(cls) lookup would find a not-ready entry and, under the
        build lock, take it for this thread's own in-progress build — and
        anybody poking the cache directly would see an empty-fields
        TableMeta that wasn't fully constructed at all.
        """
        from cygnet.meta import _cache

        @dataclasses.dataclass
        class BrokenModel:
            name: str  # No PK — will raise.

        with pytest.raises(TypeError, match="no primary key"):
            TableMeta(BrokenModel)
        # The class must NOT be present in the cache after the failed
        # introspection — eviction-on-failure preserves the
        # "every cached entry is fully initialised" invariant.
        assert BrokenModel not in _cache

    def test_non_dataclass_raises(self):
        class NotADataclass:
            name: str

        with pytest.raises(TypeError, match="not a dataclass"):
            TableMeta(NotADataclass)

    def test_duplicate_pk_raises(self):
        with pytest.raises(TypeError, match="more than one primary key"):

            @dataclasses.dataclass
            class TwoPKs:
                id: Annotated[int, DBKey]
                alt_id: Annotated[int, DBKey]

            TableMeta(TwoPKs)

    def test_frozen_dbkey_raises(self):
        with pytest.raises(TypeError, match="frozen=True"):

            @dataclasses.dataclass(frozen=True)
            class FrozenBad:
                id: Annotated[int, DBKey]
                name: str

            TableMeta(FrozenBad)

    def test_frozen_appkey_ok(self):
        @dataclasses.dataclass(frozen=True)
        class FrozenOk:
            id: Annotated[str, AppKey]
            name: str

        meta = TableMeta(FrozenOk)
        assert meta.pk is not None
        assert meta.pk.primary_key == AppKey

    def test_cache_returns_same_instance(self):
        assert TableMeta(Account) is TableMeta(Account)

    def test_pk_idx_matches_field_position(self):
        """S38: TableMeta caches the PK's index so outer-join miss-detection
        reads meta.pk_idx instead of re-scanning meta.fields per row."""
        meta = TableMeta(Account)
        assert meta.pk_idx == meta.fields.index(meta.pk)

    def test_cache_independent_per_class(self):
        assert TableMeta(Account) is not TableMeta(Event)

    def test_dbkey_with_column_rename(self):
        @dataclasses.dataclass
        class RenamedPK:
            account_id: Annotated[int, DBKey, Column("id")]
            name: str

        meta = TableMeta(RenamedPK)
        assert meta.pk is not None
        assert meta.pk.attr_name == "account_id"
        assert meta.pk.column_name == "id"

    def test_inherited_dataclass(self):
        @dataclasses.dataclass
        class Base:
            id: Annotated[int, DBKey]
            name: str

        @dataclasses.dataclass
        class Child(Base):
            email: str

        meta = TableMeta(Child)
        assert len(meta.fields) == 3
        assert [f.attr_name for f in meta.fields] == ["id", "name", "email"]
        assert meta.pk is not None

    def test_table_proxy_cache_identity(self):
        assert cygnet.Table(Account) is cygnet.Table(Account)

    def test_failed_table_leaves_no_proxy_while_exception_held(self):
        # #33: the failed proxy's own frame stays reachable from the held
        # traceback, so a cache entry that survived the failure would be
        # served to the next call as a proxy with no _meta.  pytest.raises'
        # ExceptionInfo is exactly such a holder.
        from cygnet.proxy import _proxy_cache

        class NotDC:
            pass

        with pytest.raises(TypeError, match="NotDC is not a dataclass") as exc:
            cygnet.Table(NotDC)
        assert exc.value.__traceback__ is not None
        assert NotDC not in _proxy_cache
        with pytest.raises(TypeError, match="NotDC is not a dataclass"):
            cygnet.Table(NotDC)

    @pytest.mark.parametrize(
        "ctor", [cygnet.Table, TableMeta], ids=["Table", "TableMeta"]
    )
    @pytest.mark.parametrize(
        ("target", "rendered"),
        [
            (42, "42"),
            (int | None, "int | None"),
            (_FrozenAppKeyModel("x"), "_FrozenAppKeyModel(id='x')"),
        ],
        ids=["int", "union", "dataclass-instance"],
    )
    def test_direct_non_class_target_raises_typeerror(self, ctor, target, rendered):
        # 34a: a non-class target passed directly must be rejected as a
        # TypeError naming it, from inside the evicting try, so neither cache
        # keeps an entry while the exception is held and a repeat call is
        # just as loud.  A (hashable) dataclass instance passes is_dataclass,
        # so it is here to pin the isinstance(type) half of the guard.
        from cygnet.meta import _cache
        from cygnet.proxy import _proxy_cache

        with pytest.raises(TypeError) as exc:
            ctor(target)
        assert f"{rendered} is not a dataclass" in str(exc.value)
        assert target not in _cache
        assert target not in _proxy_cache
        with pytest.raises(TypeError, match="is not a dataclass"):
            ctor(target)


# Module-level models for FK tests — must be at module scope so that
# get_type_hints can resolve forward references created by
# `from __future__ import annotations`.


@dataclasses.dataclass
class _FKParent:
    id: Annotated[int, DBKey]
    name: str


@dataclasses.dataclass
class _FKChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey(_FKParent)]


class _NotADataclass:
    pass


# I20: a database-assigned key is genuinely None between construction and
# INSERT, so `int | None` is the precise annotation for one.  FKs pointing at
# such a PK must validate against the unwrapped `int`.
@dataclasses.dataclass
class _NullablePKParent:
    id: Annotated[int | None, DBKey]
    name: str = ""


@dataclasses.dataclass
class _NoPK:
    name: str


# Non-class FK targets (#31).  Module-level because annotations are strings
# (`from __future__ import annotations`), so ForeignKey(...) is evaluated
# against module globals at introspection time.
@dataclasses.dataclass
class _UnionTargetChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey(int | None)]


@dataclasses.dataclass
class _InstanceTargetChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey(42)]


# A string target is never resolved: get_type_hints does not evaluate strings
# nested inside Annotated metadata, so the target stays the str "_FKParent"
# even though a class of that name exists in this module.
@dataclasses.dataclass
class _StringTargetChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey("_FKParent")]


# Metaclass'd FK targets (#32): an Enum / ABC class is a class but not a
# dataclass, and its metaclass is not exactly `type`.
class _FKEnum(enum.Enum):
    A = 1


class _FKAbstract(abc.ABC):
    pass


@dataclasses.dataclass
class _EnumTargetChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey(_FKEnum)]


@dataclasses.dataclass
class _AbcTargetChild:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int, cygnet.ForeignKey(_FKAbstract)]


class TestForeignKey:
    def test_fk_recognised(self):
        meta = TableMeta(_FKChild)
        fk_field = next(f for f in meta.fields if f.attr_name == "parent_id")
        assert fk_field.foreign_key is not None
        assert fk_field.foreign_key.target is _FKParent

    def test_duplicate_fk_raises(self):
        with pytest.raises(TypeError, match="multiple ForeignKey"):

            @dataclasses.dataclass
            class DuplicateFKChild:
                id: Annotated[int, DBKey]
                parent_id: Annotated[
                    int, cygnet.ForeignKey(_FKParent), cygnet.ForeignKey(_FKParent)
                ]

            TableMeta(DuplicateFKChild)

    def test_non_fk_field_has_none(self):
        meta = TableMeta(Account)
        name_field = next(f for f in meta.fields if f.attr_name == "name")
        assert name_field.foreign_key is None

    def test_fk_target_not_dataclass_raises(self):
        with pytest.raises(TypeError, match="not a dataclass"):

            @dataclasses.dataclass
            class BadChild:
                id: Annotated[int, DBKey]
                parent_id: Annotated[int, cygnet.ForeignKey(_NotADataclass)]

            TableMeta(BadChild)

    def test_fk_target_plain_class_names_field_and_leaves_no_cache_entry(self):
        # A class that is not a dataclass was already rejected downstream, by
        # the target's own introspection; this pins that it is now rejected at
        # the call site instead — with the model and field in the message and
        # no cache entry for either side.
        from cygnet.meta import _cache

        @dataclasses.dataclass
        class BadChild2:
            id: Annotated[int, DBKey]
            parent_id: Annotated[int, cygnet.ForeignKey(_NotADataclass)]

        with pytest.raises(TypeError) as exc:
            TableMeta(BadChild2)
        assert (
            "BadChild2.parent_id: foreign key target _NotADataclass is not a dataclass"
            in str(exc.value)
        )
        assert BadChild2 not in _cache
        assert _NotADataclass not in _cache

    @pytest.mark.parametrize(
        ("model", "target", "rendered"),
        [
            (_UnionTargetChild, int | None, "int | None"),
            (_InstanceTargetChild, 42, "42"),
        ],
        ids=["union", "instance"],
    )
    def test_fk_target_not_a_class_raises_typeerror(self, model, target, rendered):
        # A non-class target has no __name__; it must surface as the
        # model/field-naming TypeError, not an AttributeError, and neither the
        # referencing model nor the bad target may be left in the cache.
        from cygnet.meta import _cache

        with pytest.raises(TypeError) as exc:
            TableMeta(model)
        msg = str(exc.value)
        assert f"{model.__name__}.parent_id" in msg
        assert f"foreign key target {rendered} is not a dataclass" in msg
        assert model not in _cache
        assert target not in _cache

    def test_fk_target_string_raises_unsupported_typeerror(self):
        # A string target must get a message saying strings are unsupported
        # and naming the working spelling, not the misleading generic "is not
        # a dataclass", and be rejected before any TableMeta is built for it.
        from cygnet.meta import _cache

        with pytest.raises(TypeError) as exc:
            TableMeta(_StringTargetChild)
        msg = str(exc.value)
        assert "_StringTargetChild.parent_id" in msg
        assert "'_FKParent'" in msg
        assert "string" in msg
        assert "from __future__ import annotations" in msg
        assert "is not a dataclass" not in msg
        assert _StringTargetChild not in _cache
        assert "_FKParent" not in _cache

    def test_fk_target_no_pk_raises(self):
        with pytest.raises(TypeError, match="no primary key"):

            @dataclasses.dataclass
            class BadChild:
                id: Annotated[int, DBKey]
                parent_id: Annotated[int, cygnet.ForeignKey(_NoPK)]

            TableMeta(BadChild)

    def test_fk_and_pk_on_same_field_raises(self):
        with pytest.raises(TypeError, match="cannot be both"):

            @dataclasses.dataclass
            class BadChild:
                id: Annotated[int, DBKey, cygnet.ForeignKey(_FKParent)]

            TableMeta(BadChild)

    def test_fk_type_mismatch_raises(self):
        with pytest.raises(TypeError, match="type mismatch"):

            @dataclasses.dataclass
            class BadChild:
                id: Annotated[int, DBKey]
                parent_id: Annotated[str, cygnet.ForeignKey(_FKParent)]

            TableMeta(BadChild)

    def test_nullable_fk_accepted(self):
        """int | None FK should match an int PK — nullable FKs are common."""

        @dataclasses.dataclass
        class NullableChild:
            id: Annotated[int, DBKey]
            parent_id: Annotated[int | None, cygnet.ForeignKey(_FKParent)]

        meta = TableMeta(NullableChild)
        fk_field = next(f for f in meta.fields if f.attr_name == "parent_id")
        assert fk_field.foreign_key is not None

    def test_fk_accepted_against_nullable_target_pk(self):
        """I20: a non-null FK targeting an `int | None` PK is not a mismatch.

        The target side was never unwrapped, so `int != int | None` tripped the
        mismatch branch — which then crashed formatting `.__name__` on the
        union.  This is the exact reproduction from the issue.
        """

        @dataclasses.dataclass
        class Child:
            id: Annotated[int | None, DBKey]
            parent_id: Annotated[int, cygnet.ForeignKey(_NullablePKParent)] = 0

        meta = TableMeta(Child)
        fk_field = next(f for f in meta.fields if f.attr_name == "parent_id")
        assert fk_field.foreign_key is not None
        assert fk_field.foreign_key.target is _NullablePKParent

    def test_fk_accepted_nullable_both_sides(self):
        """The fourth cell of the matrix: `int | None` FK → `int | None` PK."""

        @dataclasses.dataclass
        class Child:
            id: Annotated[int | None, DBKey]
            parent_id: Annotated[int | None, cygnet.ForeignKey(_NullablePKParent)] = (
                None
            )

        meta = TableMeta(Child)
        assert meta.foreign_keys[0].attr_name == "parent_id"

    def test_fk_accepted_with_typing_optional_spelling(self):
        """_unwrap_optional handles both union origins; exercise the
        typing.Optional spelling on the referencing side, since `X | None`
        (types.UnionType) is the only one covered elsewhere."""

        @dataclasses.dataclass
        class Child:
            id: Annotated[int | None, DBKey]
            parent_id: Annotated[
                Optional[int],  # noqa: UP045 — the Optional spelling is the point
                cygnet.ForeignKey(_NullablePKParent),
            ] = None

        meta = TableMeta(Child)
        assert meta.foreign_keys[0].attr_name == "parent_id"

    def test_fk_mismatch_survives_optional_on_both_sides(self):
        """Unwrapping both sides must not make the check permissive: a real
        str/int mismatch still raises even when both sides are Optional."""

        with pytest.raises(TypeError, match="type mismatch"):

            @dataclasses.dataclass
            class Child:
                id: Annotated[int | None, DBKey]
                parent_id: Annotated[
                    str | None, cygnet.ForeignKey(_NullablePKParent)
                ] = None

            TableMeta(Child)

    def test_fk_type_mismatch_message_names_both_types_in_order(self):
        """The message must carry both type names, referencing side first —
        it is the only thing pointing the user at the offending model, field,
        and direction.  Asserted as an exact suffix rather than two substring
        checks, so that reversing the operands or rendering them as
        `<class 'str'>` is a failure rather than a pass."""

        with pytest.raises(TypeError) as exc:

            @dataclasses.dataclass
            class Child:
                id: Annotated[int, DBKey]
                parent_id: Annotated[str, cygnet.ForeignKey(_FKParent)]

            TableMeta(Child)

        msg = str(exc.value)
        assert "Child.parent_id: foreign key type mismatch" in msg
        assert msg.endswith("str != int")

    def test_fk_mismatch_message_keeps_generic_parameters(self):
        """A parameterised generic must render in full.

        This is the case that rules out the obvious
        `getattr(t, "__name__", None) or str(t)` helper: `list[str].__name__`
        is `'list'`, so that spelling would silently drop the parameters and
        report a mismatch against a type the user never wrote.  Without this
        test that regression passes the whole suite.
        """

        with pytest.raises(TypeError, match="type mismatch") as exc:

            @dataclasses.dataclass
            class Child:
                id: Annotated[int, DBKey]
                parent_id: Annotated[list[str], cygnet.ForeignKey(_FKParent)]

            TableMeta(Child)

        assert str(exc.value).endswith("list[str] != int")

    def test_fk_wide_union_mismatch_raises_typeerror_not_attributeerror(self):
        """_unwrap_optional deliberately leaves wider unions alone, so a
        types.UnionType reaches the message formatter.  Before the fix this
        raised AttributeError ('UnionType' has no attribute '__name__'),
        replacing the diagnostic with one naming neither model nor field.

        pytest.raises(TypeError) does not catch AttributeError, so this test
        fails outright if _type_name regresses to `.__name__`.
        """

        with pytest.raises(TypeError, match="type mismatch") as exc:

            @dataclasses.dataclass
            class Child:
                id: Annotated[int, DBKey]
                parent_id: Annotated[int | str, cygnet.ForeignKey(_FKParent)]

            TableMeta(Child)

        msg = str(exc.value)
        assert "Child.parent_id" in msg
        # The union renders in full rather than collapsing to a bare name.
        assert "int | str" in msg

    def test_type_name_renders_metaclass_classes_by_name(self):
        """Enum / ABC classes have a metaclass other than `type`, so a
        `type(t) is type` discriminator sent them to str() and the message
        read `<enum 'E'>`.  __name__ (not __qualname__) is deliberate here:
        the other messages in meta.py use cls.__name__."""
        from cygnet.meta import _type_name

        assert _type_name(_FKEnum) == "_FKEnum"
        assert _type_name(_FKAbstract) == "_FKAbstract"
        assert _type_name(int | None) == "int | None"
        assert _type_name(list[str]) == "list[str]"

    @pytest.mark.parametrize(
        ("model", "target"),
        [(_EnumTargetChild, "_FKEnum"), (_AbcTargetChild, "_FKAbstract")],
        ids=["enum", "abc"],
    )
    def test_fk_metaclass_target_named_in_error(self, model, target):
        with pytest.raises(TypeError) as exc:
            TableMeta(model)
        assert f"foreign key target {target} is not a dataclass" in str(exc.value)

    def test_foreign_keys_property(self):
        meta = TableMeta(_FKChild)
        fks = meta.foreign_keys
        assert len(fks) == 1
        assert fks[0].attr_name == "parent_id"

    def test_foreign_keys_empty_when_none(self):
        meta = TableMeta(Account)
        assert meta.foreign_keys == []


# Module-level self- and mutually-referential models (B9).  At module scope so
# `from __future__ import annotations` forward refs resolve at introspection.


@dataclasses.dataclass
class _TreeNode:
    id: Annotated[int, DBKey]
    parent_id: Annotated[int | None, cygnet.ForeignKey(_TreeNode)]


@dataclasses.dataclass
class _MutualA:
    id: Annotated[int, DBKey]
    b_id: Annotated[int | None, cygnet.ForeignKey(_MutualB)]


@dataclasses.dataclass
class _MutualB:
    id: Annotated[int, DBKey]
    a_id: Annotated[int | None, cygnet.ForeignKey(_MutualA)]


@dataclasses.dataclass
class _BadSelfFK:
    id: Annotated[int, DBKey]
    parent_id: Annotated[str, cygnet.ForeignKey(_BadSelfFK)]  # str != int PK


class TestSelfReferentialFK:
    """B9: self- and mutually-referential FK models must introspect without
    recursing.  Previously `TableMeta.__new__` cached the half-built instance
    and the reentrant `TableMeta(target)` lookup re-entered `__init__` (its
    guard flag was set only after introspection), recursing forever."""

    def test_self_referential_fk_introspects(self):
        meta = TableMeta(_TreeNode)
        assert meta.pk is not None
        assert meta.pk.attr_name == "id"
        fk = next(f for f in meta.fields if f.attr_name == "parent_id")
        assert fk.foreign_key is not None
        assert fk.foreign_key.target is _TreeNode

    def test_mutually_referential_fk_introspects(self):
        meta_a = TableMeta(_MutualA)
        meta_b = TableMeta(_MutualB)
        assert meta_a.pk is not None
        assert meta_b.pk is not None
        fk_a = next(f for f in meta_a.fields if f.attr_name == "b_id")
        assert fk_a.foreign_key is not None
        assert fk_a.foreign_key.target is _MutualB

    def test_self_fk_type_mismatch_raises_and_evicts(self):
        """B9 + S26: a self-referential FK that fails pass-2 type validation
        (after pass 1 completes) must still raise AND leave no half-built
        entry in the cache."""
        from cygnet.meta import _cache

        with pytest.raises(TypeError, match="type mismatch"):
            TableMeta(_BadSelfFK)
        assert _BadSelfFK not in _cache


class TestFieldNameCollisions:
    """#66.2: a field whose name is one of TableProxy's own attributes would be
    overwritten by (or would overwrite) the column-proxy stamping."""

    @pytest.mark.parametrize("name", ["_meta", "_alias", "_ready", "_sql_name", "AS"])
    def test_reserved_field_name_rejected(self, name):
        from cygnet.proxy import _proxy_cache

        model = dataclasses.make_dataclass(
            "Clash", [("id", Annotated[int, DBKey]), (name, str)]
        )
        with pytest.raises(ValueError, match=rf"Clash\.{name}: field name collides"):
            cygnet.Table(model)
        assert model not in _proxy_cache

    def test_ordinary_underscore_field_allowed(self):
        @dataclasses.dataclass
        class Fine:
            id: Annotated[int, DBKey]
            _private: str

        assert cygnet.Table(Fine)._private.render_sql([]) == "fines._private"

    def test_metaclass_only_name_allowed(self):
        # type.mro is visible on the class object but not on instances, so a
        # column named "mro" shadows nothing on the proxy.
        @dataclasses.dataclass
        class Meta2:
            id: Annotated[int, DBKey]
            mro: str

        assert cygnet.Table(Meta2).mro.render_sql([]) == "meta2s.mro"

    def test_dunder_from_object_rejected(self):
        # Inherited class attributes count too (object.__init__ here).
        from cygnet.proxy import TableProxy, check_reserved_names

        with pytest.raises(ValueError, match=r"M\.__init__: field name collides"):
            check_reserved_names("M", ["__init__"], TableProxy, frozenset())


class TestTableNameInheritance:
    """#66.3: @table names one class, not its subclasses."""

    def test_undecorated_subclass_uses_its_own_default_name(self):
        @cygnet.table("parents")
        @dataclasses.dataclass
        class Parent:
            id: Annotated[int, DBKey]

        @dataclasses.dataclass
        class Kid(Parent):
            extra: str = ""

        assert TableMeta(Parent).table_name == "parents"
        assert TableMeta(Kid).table_name == "kids"

    def test_decorated_subclass_uses_its_own_name(self):
        @cygnet.table("parents")
        @dataclasses.dataclass
        class Parent:
            id: Annotated[int, DBKey]

        @cygnet.table("kids_tbl")
        @dataclasses.dataclass
        class Kid(Parent):
            extra: str = ""

        assert TableMeta(Kid).table_name == "kids_tbl"

    @pytest.mark.parametrize("table_outer", [True, False])
    def test_table_decorator_survives_slots_in_either_order(self, table_outer):
        # slots=True builds a new class from the old one's __dict__, so the
        # own-dict lookup must still see the stamp whichever decorator ran first.
        class Raw:
            __annotations__ = {"id": Annotated[int, DBKey]}

        if table_outer:
            cls = cygnet.table("slotted")(dataclasses.dataclass(slots=True)(Raw))
        else:
            cls = dataclasses.dataclass(slots=True)(cygnet.table("slotted")(Raw))
        assert TableMeta(cls).table_name == "slotted"
