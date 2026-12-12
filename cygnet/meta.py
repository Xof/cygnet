# meta.py — Introspects a dataclass into a TableMeta / FieldMeta description.
#
# This is the bridge between Python type hints and Cygnet's SQL generation.
# Every dataclass that Cygnet touches is introspected exactly once; the result
# is cached in a WeakValueDictionary keyed by the class object.  If no strong
# reference to the TableMeta survives, the entry is reclaimed — but in
# practice, TableProxy (proxy.py) holds a strong reference for the lifetime
# of the proxy, so the cache entry lives as long as the proxy does.

from __future__ import annotations

import dataclasses
import inspect
import types
import typing
import weakref
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

from .annotations import DBKey, _Column, _ForeignKey, _PrimaryKey


def _unwrap_optional(t: type) -> type:
    """Unwrap Optional[X] / X | None → X, leaving everything else unchanged.

    Nullable foreign keys (Annotated[int | None, ForeignKey(Parent)]) are
    common in SQL, and so is the mirror case: a database-assigned PK
    annotated Annotated[int | None, DBKey], which genuinely is None between
    construction and INSERT.  The FK type check therefore applies this to
    BOTH sides of the comparison, so that the None alternative is ignored
    whichever side carries it.
    """
    # Both Union spellings must be handled: typing.Optional[X] / typing.Union[…]
    # produce typing.Union as the origin, while X | None (PEP 604, 3.10+)
    # produces types.UnionType.  Checking both covers user style preference.
    # Wider unions (len(non_none) != 1) are left unchanged — Cygnet has no
    # meaningful FK type to compare them against, and the caller will surface
    # the resulting mismatch as a type-error message.
    origin = typing.get_origin(t)
    if origin is Union or origin is types.UnionType:
        non_none: list[type] = [a for a in typing.get_args(t) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return t


def _type_name(t: object) -> str:
    """Render a type for an error message without assuming it has __name__.

    `types.UnionType` (`int | None`) has no `__name__`, so an f-string using
    `.__name__` raises AttributeError *while building the diagnostic* — the
    TypeError it was meant to carry is never constructed, and the message
    that would have named the model and field is lost exactly when it is
    needed.  Wider unions reach here because _unwrap_optional deliberately
    leaves them alone.

    `isinstance(t, type)` separates classes from unions and parameterised
    generics, which is what this message needs.  It holds for classes with a
    custom metaclass (ABCMeta, EnumMeta, _ProtocolMeta) too, so they render
    as `Colour` rather than `<enum 'Colour'>`.  It is false for
    `types.GenericAlias` and `types.UnionType` on our >=3.12 floor (older
    versions answered True for GenericAlias).  A naive
    `getattr(t, "__name__", ...)` check is wrong: PEP 585 generics like
    `list[str]` carry `__name__` on their origin class (`'list'`), and
    `typing.Optional[int].__name__` is `'Optional'`, so in both cases the
    parameters would silently vanish from the message.

    Mirrors cygnet.stubs._format_type, with one deliberate difference: this
    renders `__name__`, not `__qualname__`.  Stubs emit source that must
    resolve a nested class as `Outer.Inner`; here the text is a diagnostic,
    and the other messages in this module use `cls.__name__`.  A function-local
    class would otherwise show a `<locals>` segment.

    Duplicated rather than shared: stubs reaches meta transitively
    (stubs -> proxy -> meta), so a module-level import back would be a
    cycle, and a function-local import is not worth it to save three lines
    in a validation path.
    """
    if isinstance(t, type):
        return t.__name__
    return str(t)


@dataclasses.dataclass
class FieldMeta:
    """One field's worth of introspection results.

    attr_name and column_name may differ when Column("...") overrides the
    default.  primary_key is None for non-PK fields.
    """

    # Invariant: attr_name is the Python identifier used on the dataclass;
    # column_name is what appears in SQL.  Column("x") overrides column_name
    # without touching attr_name — executor.py uses attr_name for getattr()
    # and column_name for rendering.  Keeping them separate is what allows
    # Python-style identifiers to coexist with SQL reserved-word column names.
    attr_name: str
    column_name: str
    python_type: type
    primary_key: _PrimaryKey | None
    foreign_key: _ForeignKey | None = None


# WeakValueDictionary so that introspection results for ephemeral or
# test-only models can be garbage-collected when no proxy holds them.
# Tests in particular define throwaway dataclasses inside test functions;
# a plain dict would accumulate one TableMeta per test and leak memory.
# Because proxy.TableProxy holds a strong reference to its TableMeta,
# the cache entry survives as long as the proxy does — which in practice
# is "as long as the user's model class is alive".
_cache: weakref.WeakValueDictionary[type, TableMeta] = weakref.WeakValueDictionary()


def _make_row_builder(
    cls: type, fields: list[FieldMeta]
) -> Callable[[Sequence[Any]], Any]:
    """Pick the row→object constructor once per table.

    Positional construction (``cls(*row)``) is ~5x cheaper than building a
    per-row kwargs dict and calling ``cls(**kwargs)``, but is only valid when
    the constructor accepts exactly these fields, in this order, positionally.
    ``fields`` is dataclass declaration order and ``_render_select`` emits
    columns in that order, so the row aligns with the signature precisely when
    the check below holds.  ``kw_only`` fields (KEYWORD_ONLY), ``init=False``
    fields (absent from the signature), and ``InitVar`` (in the constructor
    signature but filtered out of ``fields`` by _introspect_fields, since it is
    not a column) all break the alignment and route to the kwargs fallback.

    Note: for positional-eligible models an arity mismatch raises ``TypeError``
    from ``cls(*row)`` rather than a ``ValueError`` — this only fires on an
    adapter returning the wrong column count (a driver bug), since the renderer
    guarantees arity for the implicit-column SELECTs that reach hydration.  The
    kwargs fallback keeps the historical ``ValueError`` via ``strict=True``.
    """
    attr_names = [f.attr_name for f in fields]
    params = list(inspect.signature(cls).parameters.values())
    positional = len(params) == len(attr_names) and all(
        p.name == a and p.kind in (p.POSITIONAL_OR_KEYWORD, p.POSITIONAL_ONLY)
        for p, a in zip(params, attr_names)
    )
    if positional:

        def _build_positional(row: Sequence[Any]) -> Any:
            return cls(*row)

        return _build_positional

    def _build_kwargs(row: Sequence[Any]) -> Any:
        # strict=True preserves the historical _row_to_obj arity guarantee: a
        # row/field count mismatch surfaces as ValueError at this seam rather
        # than silently truncating to the shorter side.
        return cls(**dict(zip(attr_names, row, strict=True)))

    return _build_kwargs


class TableMeta:
    # __new__ + _initialised guard implements a manual singleton-per-class
    # pattern.  We can't use __init_subclass__ or a metaclass because
    # TableMeta isn't subclassed — it's instantiated once per target dataclass.
    # The _initialised flag prevents __init__ from re-running on cache hits,
    # since __new__ returns an already-initialised object but Python still
    # calls __init__ on it.
    def __new__(cls, target_cls: type) -> TableMeta:
        if (cached := _cache.get(target_cls)) is not None:
            return cached
        instance = super().__new__(cls)
        _cache[target_cls] = instance
        return instance

    def __init__(self, target_cls: type) -> None:
        # Cache-hit short-circuit: __new__ may have returned an
        # already-initialised instance; re-running _introspect would
        # double-populate self.fields and corrupt the cached state.
        if hasattr(self, "_initialised"):
            return

        self.cls = target_cls
        self.fields: list[FieldMeta] = []
        self.pk: FieldMeta | None = None
        # Position of the PK within self.fields, cached at introspection so the
        # executor's outer-join miss-detection doesn't re-scan per row (S38).
        # -1 until a PK is assigned; introspection rejects PK-less models, so a
        # valid (cached) TableMeta always carries a real index here.
        self.pk_idx: int = -1
        # __new__ inserts the new instance into _cache BEFORE introspection
        # runs (so a self-referential FK can find it).  Introspection is
        # two-pass (B9, 2026-06-21): pass 1 (_introspect_fields) builds every
        # FieldMeta and assigns self.pk without touching FK targets; then we
        # flip _initialised BEFORE pass 2 (_validate_foreign_keys), so a self-
        # or mutually-referential FK's TableMeta(target) lookup re-enters
        # __init__, hits the guard at the top, and returns this now-PK-bearing
        # instance instead of recursing forever.
        try:
            self._introspect_fields()
            # Default table name: lowercase class name + "s".
            # @cygnet.table("override") sets __cygnet_table__ to bypass this.
            # Derived here, behind pass 1's is-a-dataclass guard and inside
            # the evicting try, because target_cls.__name__ raises
            # AttributeError for a non-class target (42, int | None) and
            # would otherwise escape before eviction.  Neither pass reads
            # table_name; it is set before _initialised so a re-entrant
            # (self/mutual FK) lookup still sees a complete instance.
            self.table_name: str = (
                getattr(target_cls, "__cygnet_table__", None)
                or target_cls.__name__.lower() + "s"
            )
            self._initialised = True
            self._validate_foreign_keys()
            # Constructor strategy is decided once here, now that self.fields is
            # final — reused on every hydrated row.  See _make_row_builder.
            self.row_builder: Callable[[Sequence[Any]], Any] = _make_row_builder(
                self.cls, self.fields
            )
        except Exception:
            # S26: evict half-built (pass-1 failure: no/duplicate PK,
            # frozen+DBKey) AND FK-invalid (pass-2 failure: bad target/type)
            # entries, so the "every cached entry is fully initialised"
            # invariant holds for any code that pokes _cache directly.  After
            # we re-raise, the instance is unreferenced, so a stale
            # _initialised flag set before a pass-2 failure is moot.
            _cache.pop(target_cls, None)
            raise

    def _introspect_fields(self) -> None:
        # Pass 1 (B9): discover fields, column names, and the single PK WITHOUT
        # recursing into FK targets.  Structural checks that need no target
        # (duplicate PK, frozen+DBKey, multiple ForeignKey, PK-vs-FK conflict,
        # exactly-one-PK) live here; target-aware FK validation is pass 2
        # (_validate_foreign_keys).
        # isinstance(type) first: is_dataclass() is also true for a dataclass
        # *instance*, which is not a model.  _type_name because a non-class
        # target has no __name__ to put in the message.
        if not (isinstance(self.cls, type) and dataclasses.is_dataclass(self.cls)):
            raise TypeError(
                f"{_type_name(self.cls)} is not a dataclass — "
                f"CYGNET requires dataclasses as model objects"
            )

        # Only genuine dataclass instance fields are columns.  get_type_hints
        # (below) also surfaces ClassVar, InitVar, and the KW_ONLY sentinel,
        # which are NOT columns — left unfiltered they leak in as phantom
        # SELECT columns that don't exist in the table.  dataclasses.fields()
        # excludes exactly those, so its names are the column allow-list; we
        # still resolve each surviving field's Annotated metadata via
        # get_type_hints.
        column_names = {f.name for f in dataclasses.fields(self.cls)}

        # include_extras=True is essential: without it, get_type_hints strips
        # Annotated wrappers and we lose our DBKey/AppKey/Column metadata.
        # Iteration order of the returned dict follows the dataclass field
        # declaration order; self.fields preserves that order, and executor.py
        # relies on it for positional row-to-object mapping (see _row_to_obj
        # and _render_select's column emission in fields-order).
        hints = get_type_hints(self.cls, include_extras=True)
        for attr, hint in hints.items():
            if attr not in column_names:
                # ClassVar / InitVar / KW_ONLY sentinel: surfaced by
                # get_type_hints but not a real column — skip.
                continue
            pk_meta: _PrimaryKey | None = None
            fk_meta: _ForeignKey | None = None
            col_name = attr
            py_type = hint

            if get_origin(hint) is Annotated:
                args = get_args(hint)
                # args[0] is the underlying Python type; args[1:] are the
                # Annotated metadata objects (DBKey/AppKey/_Column/_ForeignKey).
                py_type = args[0]
                # Scan all Annotated args — order doesn't matter, and users
                # can combine PK + Column + ForeignKey in any position.
                for a in args[1:]:
                    if isinstance(a, _PrimaryKey):
                        pk_meta = a
                    elif isinstance(a, _ForeignKey):
                        if fk_meta is not None:
                            raise TypeError(
                                f"{self.cls.__name__}.{attr}: field has "
                                f"multiple ForeignKey annotations"
                            )
                        fk_meta = a
                    elif isinstance(a, _Column) and a.name:
                        col_name = a.name

            if pk_meta is not None:
                if self.pk is not None:
                    raise TypeError(
                        f"{self.cls.__name__} has more than one primary key annotation"
                    )
                # frozen + DBKey is a hard conflict: after INSERT RETURNING,
                # executor.py does setattr(obj, pk_attr, value), which raises
                # on frozen dataclasses.  We catch this early rather than
                # surfacing a confusing FrozenInstanceError at insert time.
                # AppKey + frozen is fine because the app supplies the PK
                # before the object is created.
                # `pk_meta == DBKey` is value-equality on the frozen
                # _PrimaryKey dataclass — both sides have assigned_by="db",
                # so this succeeds even if a user (or future code) ever
                # constructs a fresh _PrimaryKey("db") instead of reusing
                # the module-level singleton.
                if (
                    pk_meta == DBKey
                    and getattr(self.cls, "__dataclass_params__", None)
                    and self.cls.__dataclass_params__.frozen  # type: ignore[attr-defined]
                ):
                    raise TypeError(
                        f"{self.cls.__name__}: DBKey fields are incompatible "
                        f"with frozen=True — CYGNET cannot populate the key "
                        f"after INSERT. Use AppKey or remove frozen=True."
                    )

            # A field can't be both PK and FK.  This is structural (needs no
            # target), so it's enforced in pass 1; target-aware FK checks are
            # deferred to _validate_foreign_keys so self-/mutually-referential
            # targets don't recurse during construction (B9).
            if fk_meta is not None and pk_meta is not None:
                raise TypeError(
                    f"{self.cls.__name__}.{attr}: a field cannot be both "
                    f"a primary key and a foreign key"
                )

            fm = FieldMeta(attr, col_name, py_type, pk_meta, fk_meta)
            # self.fields mirrors declaration order — do not sort or reorder.
            # executor._row_to_obj uses zip(meta.fields, row), so any reorder
            # here would silently corrupt row-to-object mapping.
            self.fields.append(fm)
            if pk_meta is not None:
                self.pk = fm
                # Just appended, so the PK is the last index (S38).
                self.pk_idx = len(self.fields) - 1

        # Enforce "exactly one PK" at introspection time, matching the
        # documented invariant.  Without this, models with zero PKs would
        # only fail at the call site (save(), get(), upsert) — and most
        # operations downstream assume meta.pk is not None, so deferring
        # the check spreads guards across the codebase for no benefit.
        if self.pk is None:
            raise TypeError(
                f"{self.cls.__name__} has no primary key — "
                f"every CYGNET model must have exactly one DBKey or AppKey field"
            )

    def _validate_foreign_keys(self) -> None:
        # Pass 2 (B9): validate each FK against its target.  Runs AFTER
        # self._initialised is set, so a self- or mutually-referential target
        # resolves to an already-built meta (PK present) via the __init__ guard
        # instead of recursing.  The call-site guard below rejects a target that
        # is not a dataclass type; introspecting the target then adds the PK
        # check and the target's own structural checks, raising here if not.
        for fm in self.fields:
            fk_meta = fm.foreign_key
            if fk_meta is None:
                continue
            # Reject a non-class target HERE, before TableMeta() sees it.
            # TableMeta(target) would reject it too, and evict its own entry,
            # but its message names only the target; raising here names the
            # model and field that hold the bad reference, and keeps the
            # target out of the cache entirely.  The error is evicted with
            # this model by the caller's try/except.
            target = fk_meta.target
            # get_type_hints never evaluates strings nested inside Annotated
            # metadata, so ForeignKey("Parent") arrives here as the str itself.
            # Resolving it would be a feature (which namespace?); instead say
            # so plainly, since "is not a dataclass" misleads for a name that
            # does denote a dataclass.
            if isinstance(target, str):
                raise TypeError(
                    f"{self.cls.__name__}.{fm.attr_name}: foreign key target "
                    f"{target!r} is a string; string targets are not supported. "
                    f"Pass the class itself — for a forward or self reference, "
                    f"add `from __future__ import annotations` and write the "
                    f"class name unquoted"
                )
            if not (isinstance(target, type) and dataclasses.is_dataclass(target)):
                raise TypeError(
                    f"{self.cls.__name__}.{fm.attr_name}: foreign key target "
                    f"{_type_name(target)} is not a dataclass"
                )
            target_meta = TableMeta(target)
            # Cannot fail: a PK-less target already raised from its own
            # _introspect_fields, and a cached meta is either fully built or
            # mid-build past pass 1 (self-/mutual reference), which guarantees
            # pk is set — failed builds are evicted.  Kept as an assert for
            # mypy's narrowing of target_meta.pk below.
            assert target_meta.pk is not None
            # Unwrap Optional on BOTH sides.  `int | None` is the natural
            # annotation for a database-assigned key (None until INSERT), so a
            # non-null FK legitimately targets a nullable PK; unwrapping only
            # the referencing side made that direction a spurious mismatch.
            # The None case is handled at query time either way.
            base_type = _unwrap_optional(fm.python_type)
            target_type = _unwrap_optional(target_meta.pk.python_type)
            if base_type != target_type:
                raise TypeError(
                    f"{self.cls.__name__}.{fm.attr_name}: foreign key type mismatch — "
                    f"{_type_name(base_type)} != {_type_name(target_type)}"
                )

    @property
    def foreign_keys(self) -> list[FieldMeta]:
        """Fields that are foreign keys."""
        # Recomputed on each access rather than cached.  FK lookups are
        # infrequent (FOLLOW / LEFT_FOLLOW only) and self.fields is short,
        # so the filter is cheap; avoiding a cache keeps the invariant
        # "self.fields is the single source of truth" intact.
        return [f for f in self.fields if f.foreign_key is not None]
