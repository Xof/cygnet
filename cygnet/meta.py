# meta.py — Introspects a dataclass into a TableMeta / FieldMeta description.
#
# This is the bridge between Python type hints and Cygnet's SQL generation.
# Every dataclass that Cygnet touches is introspected exactly once; the result
# is cached in a WeakValueDictionary keyed by the class object.  If no strong
# reference to the TableMeta survives, the entry is reclaimed — but in
# practice, TableProxy (proxy.py) holds a strong reference for the lifetime
# of the proxy, so the cache entry lives as long as the proxy does.
#
# Thread safety (#67): first use of a model may happen on several threads at
# once (thread pools, free-threaded builds).  Both this cache and proxy.py's
# are populated under one module-level RLock, _BUILD_LOCK; see TableMeta.__new__.

from __future__ import annotations

import dataclasses
import inspect
import os
import threading
import types
import typing
import weakref
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

from .annotations import DBKey, _Column, _ForeignKey, _PrimaryKey
from .ident import check_identifier_input, quote_table_name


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
    # column_name is stored raw; render sites quote it through
    # ident.quote_ident (#56), since raw names are also compared against
    # pg_attribute.attname and user-supplied column lists.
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

# Guards building and publishing entries in _cache and proxy._proxy_cache (one
# lock for both, so there is no lock ordering to get wrong).  Reentrant
# because a build re-enters on the same thread: FK validation calls
# TableMeta(target) mid-build, and TableProxy's build calls TableMeta.  It is
# held for the whole build, so an in-progress entry is only ever visible to
# the thread building it; other threads either block here or skip it on the
# lock-free fast path because its _ready flag is still False.
_BUILD_LOCK = threading.RLock()

# Fork safety: a child forked while another thread is mid-build would inherit
# _BUILD_LOCK held by a thread that does not exist in the child, and hang on
# its first build of any model.  Holding the lock across fork() (the pattern
# the stdlib logging module uses for its own lock) means no build is ever in
# progress at the fork point, so the child also inherits no not-ready cache
# entries; the forking thread, which survives as the child's only thread,
# releases it on both sides.
if hasattr(os, "register_at_fork"):  # absent on Windows, which cannot fork
    os.register_at_fork(
        before=_BUILD_LOCK.acquire,
        after_in_parent=_BUILD_LOCK.release,
        after_in_child=_BUILD_LOCK.release,
    )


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

    The fallback constructs from the init=True columns only, then assigns the
    init=False columns with ``object.__setattr__`` (which also works on frozen
    and slotted classes).  ``__post_init__`` therefore runs first and the
    stored value then overwrites anything it computed: the row is the truth.
    An InitVar must have a default, since no column can supply it;
    _introspect_fields rejects one that doesn't.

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

    # Columns the constructor won't accept (#66.1).  Computed once here so the
    # common all-init kwargs shape keeps its single-call per-row path.
    init_names = {f.name for f in dataclasses.fields(cls) if f.init}
    post_init = [a for a in attr_names if a not in init_names]

    if not post_init:

        def _build_kwargs(row: Sequence[Any]) -> Any:
            # strict=True preserves the historical _row_to_obj arity guarantee: a
            # row/field count mismatch surfaces as ValueError at this seam rather
            # than silently truncating to the shorter side.
            return cls(**dict(zip(attr_names, row, strict=True)))

    else:
        # Same name as the plain fallback: callers and tests distinguish only
        # positional vs kwargs, not how the kwargs path finishes the object.
        def _build_kwargs(row: Sequence[Any]) -> Any:
            values = dict(zip(attr_names, row, strict=True))
            obj = cls(**{k: v for k, v in values.items() if k in init_names})
            for name in post_init:
                object.__setattr__(obj, name, values[name])
            return obj

    return _build_kwargs


class TableMeta:
    # __new__ implements a manual singleton-per-class pattern.  We can't use
    # __init_subclass__ or a metaclass because TableMeta isn't subclassed —
    # it's instantiated once per target dataclass.  The whole build happens in
    # __new__ (via _build); __init__ is a no-op, because Python calls it on
    # every TableMeta(cls), cache hits included.
    #
    # _ready is the publication flag (#67): False (class default) while an
    # instance is being built, set True as the build's last step.  The
    # lock-free fast path only returns ready entries; anything else goes
    # through _BUILD_LOCK, where a not-ready entry can only be one this thread
    # is building (FK re-entry) and is returned as-is.
    _ready: bool = False

    def __new__(cls, target_cls: type) -> TableMeta:
        cached = _cache.get(target_cls)
        if cached is not None and cached._ready:
            return cached
        with _BUILD_LOCK:
            cached = _cache.get(target_cls)
            if cached is not None:
                # Ready (another thread finished while we waited), or in
                # progress on THIS thread: a self- or mutually-referential FK
                # re-entering from _validate_foreign_keys, which needs the
                # pass-1-complete instance rather than a recursive build.
                return cached
            instance = super().__new__(cls)
            # Published BEFORE the build so FK re-entry can find it; other
            # threads cannot see it as ready until _ready is set below.
            _cache[target_cls] = instance
            try:
                instance._build(target_cls)
            except BaseException:
                # S26: evict half-built (pass-1 failure: no/duplicate PK,
                # frozen+DBKey) AND FK-invalid (pass-2 failure: bad
                # target/type) entries.  BaseException, not Exception: a
                # not-ready entry left behind (e.g. by KeyboardInterrupt)
                # would be handed out by the locked path above as if it were
                # this thread's in-progress build.  Popping by key is safe:
                # under the lock, no other thread can have installed an entry
                # for target_cls since we did.
                _cache.pop(target_cls, None)
                raise
            instance._ready = True
            return instance

    def __init__(self, target_cls: type) -> None:
        # Intentionally empty: see __new__.
        pass

    def _build(self, target_cls: type) -> None:
        self.cls = target_cls
        self.fields: list[FieldMeta] = []
        self.pk: FieldMeta | None = None
        # Position of the PK within self.fields, cached at introspection so the
        # executor's outer-join miss-detection doesn't re-scan per row (S38).
        # -1 until a PK is assigned; introspection rejects PK-less models, so a
        # valid (cached) TableMeta always carries a real index here.
        self.pk_idx: int = -1
        # Introspection is two-pass (B9, 2026-06-21): pass 1
        # (_introspect_fields) builds every FieldMeta and assigns self.pk
        # without touching FK targets; pass 2 (_validate_foreign_keys) may
        # re-enter TableMeta for this same class (self/mutual FK), and __new__
        # hands back this instance, so everything a re-entrant caller reads
        # (fields, pk, table_name) is complete before pass 2 starts.
        self._introspect_fields()
        # Default table name: lowercase class name + "s".
        # @cygnet.table("override") sets __cygnet_table__ to bypass this.
        # Derived here, behind pass 1's is-a-dataclass guard, because
        # target_cls.__name__ raises AttributeError for a non-class target
        # (42, int | None).  Read from the class's own __dict__ (#66.3):
        # getattr would walk the MRO and map an undecorated subclass, usually
        # with extra columns, onto its parent's table.
        # "is None", not truthiness: a hand-set empty __cygnet_table__ must
        # fail below rather than silently fall back to the default (#56).
        override = target_cls.__dict__.get("__cygnet_table__")
        # A hand-set attribute bypasses @table's check, so a non-str would
        # otherwise die as an AttributeError inside quote_table_name (#113).
        if override is not None:
            check_identifier_input(override, f"{target_cls.__name__}.__cygnet_table__")
        self.table_name: str = (
            override if override is not None else target_cls.__name__.lower() + "s"
        )
        # Rendered (quoted) form, computed once because every FROM / INSERT /
        # UPDATE / DELETE / TRUNCATE reads it; table_name stays raw for the
        # column_defaults cache key.  Also the validation point for names that
        # bypassed @table (pre-quoted, or an empty dotted part such as "a..b");
        # a non-str or empty name is already rejected above by
        # check_identifier_input (#113).
        try:
            self.sql_table: str = quote_table_name(self.table_name)
        except ValueError as e:
            raise ValueError(f"{target_cls.__name__}: {e}") from None
        self._validate_foreign_keys()
        # Constructor strategy is decided once here, now that self.fields is
        # final — reused on every hydrated row.  See _make_row_builder.
        self.row_builder: Callable[[Sequence[Any]], Any] = _make_row_builder(
            self.cls, self.fields
        )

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
                # get_type_hints but not a real column — skip.  A required
                # InitVar is fatal, though (#66.1): hydration constructs the
                # object from columns, and no column can supply it, so such a
                # model could be written but never read back.
                is_initvar = hint is dataclasses.InitVar or isinstance(
                    hint, dataclasses.InitVar
                )
                # Looked up only for InitVars, and with .get: the KW_ONLY
                # sentinel and annotations inherited from a non-dataclass base
                # (which get_type_hints also reports) have no entry in
                # __dataclass_fields__, and the latter are not constructor
                # parameters either.
                dc_field = (
                    self.cls.__dataclass_fields__.get(attr) if is_initvar else None
                )
                if dc_field is not None and dc_field.default is dataclasses.MISSING:
                    raise TypeError(
                        f"{self.cls.__name__}.{attr}: InitVar without a default "
                        f"cannot be hydrated — no column supplies it. Give it a "
                        f"default or make it a regular field"
                    )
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
                    elif isinstance(a, _Column) and a.name is not None:
                        # Column() rejects "", but a directly built _Column("")
                        # must not silently mean "no override" either (#56).
                        if not a.name:
                            raise ValueError(
                                f"{self.cls.__name__}.{attr}: Column name "
                                f"must not be empty"
                            )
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
        # Pass 2 (B9): validate each FK against its target.  A self- or
        # mutually-referential target resolves, via TableMeta.__new__'s
        # same-thread re-entry under _BUILD_LOCK, to the in-progress meta (pass
        # 1 done, PK present) instead of recursing.  The call-site guard below
        # rejects a target that is not a dataclass type; introspecting the
        # target then adds the PK check and the target's own structural
        # checks, raising here if not.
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
