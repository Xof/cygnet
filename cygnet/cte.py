# cte.py — Common-table-expression support: WITH name AS (…), including
# WITH RECURSIVE, plus LATERAL subqueries.
#
# Three closely-related shapes live here:
#   CTE           → plain non-recursive WITH name(cols) AS (SELECT …)
#   RecursiveCTE  → WITH RECURSIVE name(cols) AS (anchor UNION [ALL] step)
#   Lateral       → LATERAL (SELECT …) alias(cols) in JOIN
# All three duck-type TableProxy's interface so the executor can render
# FROM / JOIN / column-ref paths without special-casing.  Column
# attributes are stamped at construction time so `cte.id == 5` returns a
# Predicate, just like `T.id == 5` on a regular table.
#
# The duck-typing here is deliberate: a CTE is NOT a thin TableProxy
# subclass because TableProxy is tied to a concrete dataclass (its
# TableMeta is keyed on `cls`, fields are dataclasses.Field-derived, PK
# resolution assumes Annotated[..., DBKey|AppKey] metadata).  A CTE has
# none of that — it's "a name plus a column list" — so inheriting from
# TableProxy would mean fighting the meta system to fake a dataclass.
# Instead we expose the *minimum* surface the executor actually reads:
#   _sql_name           → column qualifier (`name.col`; alias-aware on a
#                         TableProxy, just the name here)
#   _meta.sql_table     → emitted as the FROM/JOIN identifier
#   _meta.table_name    → label for error messages
#   _meta.fields        → list of FieldMeta-shaped records for projection
#   _meta.pk            → None (CTEs have no PK; gates get/save paths)
#   _meta.cls           → used only for error messages (cls.__name__)
#   _alias              → mirrors TableProxy's alias attribute (None for now)
#   _meta.row_builder   → row → namedtuple, so a bare SELECT FROM / JOIN of a
#                         CTE hydrates (#68.1) the way a model table does
# Any executor path that reaches for something outside this surface will
# AttributeError loudly — preferable to silent wrong behaviour.

from __future__ import annotations

import keyword
from collections import namedtuple
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .ident import check_identifier_input


# _PseudoField stands in for FieldMeta.  It is intentionally *not* the
# real FieldMeta from meta.py: that class carries dataclasses.Field and
# Annotated metadata Cygnet doesn't have for a CTE column.  Keeping a
# separate, smaller shape makes it explicit that CTE columns are opaque
# names with no introspected type / annotation behind them.
@dataclass(frozen=True)
class _PseudoField:
    """A FieldMeta-shaped record for CTE columns.

    CTE columns aren't tied to a dataclass field; they're just names.
    The executor only reads attr_name / column_name / primary_key /
    foreign_key, so this minimal shape is enough to satisfy it.
    """

    attr_name: str
    column_name: str
    # Defaults match the "ordinary value column" case used everywhere a
    # CTE column is consumed.  CTE-from-SELECT introspection doesn't try
    # to recover real PK/FK metadata — everything is treated as
    # non-keyed, non-foreign.
    primary_key: Any = None
    foreign_key: Any = None
    python_type: type = type(None)


def _validated_columns(
    owner: Any, cols: Any, instance_attrs: frozenset[str], *, inferred: bool
) -> list[str]:
    """Check CTE column names before they are stamped as attributes (#68.3).

    The names become three things at once: attributes set with setattr on the
    CTE object, namedtuple fields for row hydration (#68.1), and the SQL
    column-alias list (#59).  A name that collides with the object's own
    surface (``_name``, ``table_name``, ``anchor`` …) would overwrite internal
    state or hit a setter-less property; a duplicate would make the second
    proxy silently replace the first and the SQL ambiguous.  namedtuple
    additionally refuses non-identifiers, keywords and leading underscores,
    so those are rejected here, at construction, with a message that names the
    cause instead of failing later.
    """
    label = f"{type(owner).__name__} {owner._name!r}"
    # A bare string is iterable, so list("total") would quietly become five
    # one-letter columns.
    if isinstance(cols, str) or not isinstance(cols, list | tuple):
        raise TypeError(f"{label}: columns must be a list of str, got {cols!r}")
    names = list(cols)
    if not names:
        raise ValueError(f"{label}: needs at least one column")
    hint = (
        "; pass columns=[...] to name the CTE's columns explicitly" if inferred else ""
    )
    seen: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"{label}: column names must be str, got {name!r}")
        if not name.isidentifier() or keyword.iskeyword(name):
            raise ValueError(
                f"{label}: column name {name!r} is not a usable Python identifier{hint}"
            )
        if name.startswith("_"):
            raise ValueError(
                f"{label}: column name {name!r} must not start with an underscore{hint}"
            )
        if name in seen:
            raise ValueError(f"{label}: duplicate column name {name!r}{hint}")
        seen.add(name)
    from .proxy import check_reserved_names

    try:
        check_reserved_names(label, names, type(owner), instance_attrs)
    except ValueError as exc:
        raise ValueError(f"{exc}{hint}") from None
    return names


def _make_row_builder(name: str, cols: list[str]) -> Callable[[Any], Any]:
    # A namedtuple keeps tuple semantics (what an explicit projection already
    # returns) while exposing the columns by name.  The CTE name is only a
    # debugging label, so fall back when it is not a valid type name.
    typename = name if name.isidentifier() and not keyword.iskeyword(name) else "Row"
    # typename is dynamic, which mypy's namedtuple plugin cannot model.
    row_type: Any = namedtuple(typename, cols)  # type: ignore[misc]
    build: Callable[[Any], Any] = row_type._make
    return build


# Per-instance attributes of CTE / Lateral; the class surface is scanned by
# check_reserved_names itself.
_CTE_INSTANCE_ATTRS = frozenset({"_name", "_builder", "_cols", "_alias", "row_builder"})
# RecursiveCTE's anchor / step are public, assignable slots, so a column with
# either name would be clobbered by (or clobber) the recursive bodies.
_RECURSIVE_INSTANCE_ATTRS = frozenset(
    {"_name", "_cols", "_alias", "_union_kw", "row_builder", "anchor", "step"}
)


class CTE:
    """A WITH-clause CTE bound to a name + inner SelectBuilder.

    Construct via cygnet.cte(name, inner) or cygnet.cte(name, inner,
    columns=[...]).  Column names are inferred from the inner builder
    when possible (explicit ColumnProxy columns, or a bare SELECT FROM
    T fall-back to T's fields), or supplied explicitly when the inner
    SELECT uses expressions whose names we can't recover.
    """

    def __init__(
        self,
        name: str,
        builder: Any,
        columns: list[str] | None = None,
    ) -> None:
        # Checked first: the name is rendered verbatim and is also read by
        # _validated_columns' messages and _make_row_builder.
        check_identifier_input(name, f"{type(self).__name__} name")
        self._name = name
        self._builder = builder
        self._cols = _validated_columns(
            self,
            self._resolve_columns(builder, columns),
            _CTE_INSTANCE_ATTRS,
            inferred=columns is None,
        )
        if columns is not None:
            self._check_width(builder)
        self.row_builder = _make_row_builder(name, self._cols)
        # _alias mirrors TableProxy's alias attribute so executor code that
        # checks `if jt._alias:` works against a CTE without crashing.
        # CTEs don't currently support .AS() — the WITH name is the alias.
        self._alias: str | None = None
        # Stamp ColumnProxy-like attributes so `cte.id == 5` works.  The
        # import is local only by habit: nothing in proxy → predicate →
        # expression imports cte, so there is no cycle to avoid.
        # Why setattr instead of __getattr__: stamping makes the column
        # set fixed at construction time and observable via dir(), and
        # avoids the cost of intercepting *every* attribute lookup.  The
        # cost is that a column may collide with the CTE's own attributes;
        # _validated_columns above rejects those names before stamping.
        from .proxy import ColumnProxy

        for col in self._cols:
            field = _PseudoField(attr_name=col, column_name=col)
            # Duck-typing: ColumnProxy reads `_sql_name` off its table
            # back-ref and `column_name` off its field.  Both CTE and
            # _PseudoField conform to the TableSourceProtocol /
            # FieldLike Protocols (see expression.py) — what S8 added
            # so the previous ``# type: ignore[arg-type]`` could come
            # out.
            setattr(self, col, ColumnProxy(self, field))

    # Column-name resolution order (each falls through to the next):
    #   1. explicit columns=[...] argument            — authoritative
    #   2. bare SELECT FROM T (no projected columns)  — the fields of T and of
    #      every JOINed source, mirroring what the executor projects
    #   3. explicit projection list of ColumnProxies  — read attr_name off each
    # Inferred names are Python attribute names, so cte.user_name mirrors
    # T.user_name even when the field is Column("uname")-renamed.  The
    # executor always emits them as the CTE's column-alias list (#59), which
    # renames the inner SQL column to the attr name PG then exposes.
    # Anything else (lit / fn / op in the projection without an alias) is
    # opaque — Cygnet can't recover a stable column name from a raw SQL
    # fragment, so we raise rather than guess.
    def _resolve_columns(self, builder: Any, columns: list[str] | None) -> list[str]:
        if columns is not None:
            # Returned as given: _validated_columns must still see a bare
            # str to reject it, which list() here would hide.
            return columns
        from .proxy import ColumnProxy

        # Bare SELECT(db).FROM(T): inherit the model's column names so
        # `WITH x AS (SELECT * FROM T) SELECT x.id FROM x` works.  JOINed
        # sources are included because the executor projects their fields
        # too (#59.3); an alias list covering only T would leave the joined
        # columns under their inner names, duplicating e.g. "id".
        if not builder._columns:
            if builder._table is None:
                raise ValueError(
                    "CTE column inference needs the inner SELECT to have "
                    "either explicit columns or a FROM(T) — neither found"
                )
            sources = [builder._table] + [jt for _kind, jt, _on in builder._joins]
            return [f.attr_name for t in sources for f in t._meta.fields]
        # Explicit column list: each must be a ColumnProxy whose attr name
        # we can read off.  Anything else (lit / op / fn) is opaque and
        # the user must supply columns=[...] explicitly.
        names: list[str] = []
        for c in builder._columns:
            if isinstance(c, ColumnProxy):
                names.append(c._field.attr_name)
            else:
                raise ValueError(
                    f"CTE column inference can't determine a name for "
                    f"{c!r}; pass columns=[...] to cygnet.cte() explicitly"
                )
        return names

    def _check_width(self, builder: Any) -> None:
        # PG rejects an alias list longer than the projection but silently
        # keeps inner names for the columns a shorter list leaves out, so
        # only the short case would otherwise go unnoticed.  The count is
        # one output column per SELECT argument, or every field of the FROM
        # and JOINed sources for a bare SELECT; a lit() that expands to
        # several columns is outside this check (see cte()'s docstring).
        if builder._columns:
            width = len(builder._columns)
        elif builder._table is not None:
            sources = [builder._table] + [jt for _kind, jt, _on in builder._joins]
            width = sum(len(t._meta.fields) for t in sources)
        else:
            # Nothing to count; the executor rejects this SELECT at render.
            return
        if len(self._cols) != width:
            raise ValueError(
                f"CTE {self._name!r}: columns=[...] names {len(self._cols)} "
                f"column(s) but the inner SELECT projects {width}"
            )

    # ── TableProxy-shaped surface used by the executor ──────────────────
    # Every property below exists *only* to satisfy something the executor
    # / predicate / builder code reads on a TableProxy.  Adding to this
    # surface means either Cygnet's internals grew a new dependency on
    # TableProxy or a new CTE-specific feature was added.

    @property
    def _sql_name(self) -> str:
        return self._name

    @property
    def _meta(self) -> CTE:
        # CTE is its own "meta" — table_name + fields are read directly
        # off the same instance.  Saves a separate class without losing
        # any structure since CTEs are always fully described by name +
        # column list.
        return self

    @property
    def table_name(self) -> str:
        return self._name

    @property
    def sql_table(self) -> str:
        # CTE names are emitted as given everywhere (WITH, FROM, column
        # qualifiers), so no quoting is needed for them to agree.
        return self._name

    @property
    def fields(self) -> list[_PseudoField]:
        # Rebuilt on every access — cheap (small list, frozen dataclass)
        # and avoids having to invalidate a cached list if _cols ever
        # becomes mutable in the future.
        return [_PseudoField(c, c) for c in self._cols]

    @property
    def pk(self) -> None:
        # CTEs have no primary key.  cygnet.get / save / DBKey paths
        # don't apply to them; SELECT-only consumers don't care.
        return None

    @property
    def cls(self) -> type:
        # Used in error messages where executor code reads meta.cls.__name__.
        return type(self)


def cte(
    name: str,
    builder: Any,
    columns: list[str] | None = None,
) -> CTE:
    """Build a CTE for use in a WITH clause.

    Most calls don't need `columns`: if the inner SelectBuilder uses
    explicit column references (cygnet.SELECT(db, T.id, T.name)) or a
    bare SELECT FROM T, the column names are inferred from the fields'
    Python attribute names.  Supply columns explicitly when the inner SELECT uses opaque
    expressions like cygnet.fn(...) or cygnet.lit(...), or to rename.
    The names are always rendered as the CTE's column-alias list,
    `name(c1, c2) AS (...)`.

    Column names must be Python identifiers that do not start with an
    underscore and do not collide with the CTE's own attributes.

    When `columns` is given, its length is checked against the inner
    SELECT's projection, counting each argument of `SELECT(db, ...)` as one
    output column (or every field of the FROM and JOINed sources for a bare
    `SELECT(db).FROM(T)`).  A `cygnet.lit()` fragment that expands to
    several columns is outside this check; split it into one `lit()` per
    column.  For a set-operation inner query the left operand's projection
    is counted.
    """
    return CTE(name, builder, columns)


class RecursiveCTE:
    """A `WITH RECURSIVE name(cols) AS (anchor UNION [ALL] step)` block.

    Recursive CTEs reference themselves in the recursive step, so the
    CTE proxy must exist BEFORE its bodies do.  The expected pattern:

        c = cygnet.recursive_cte("counter", columns=["n"])
        c.anchor = cygnet.SELECT(db, cygnet.lit("1"))
        c.step = (
            cygnet.SELECT(db, c.n + 1)
            .FROM(c)
            .WHERE(c.n < 10)
        )
        rows = await cygnet.SELECT(db, c.n).WITH(c).FROM(c)

    `columns` is required (unlike non-recursive CTEs that can infer):
    the recursive step needs column refs available at the time it's
    built, before either body is committed to a known shape.

    Recursive CTEs share the TableProxy-shaped duck-type surface with
    CTE so they can sit in FROM / JOIN / outer-WHERE the same way.

    `anchor` and `step` are plain assignable attributes, validated at render
    time, not at assignment (S34): the forward-declaration pattern above needs
    them mutable, so assigning a non-SelectBuilder surfaces as an
    ``AttributeError`` deep in the executor rather than at the assignment site.
    The render-time None-check catches the common "forgot to set one" mistake
    with a clear error; supplying the wrong *type* is the fail-loud-later case.

    `union=True` joins anchor and step with UNION instead of UNION ALL, so
    rows already produced are discarded and the recursion stops on cyclic
    data (#68.5).
    """

    def __init__(self, name: str, columns: list[str], *, union: bool = False) -> None:
        check_identifier_input(name, "RecursiveCTE name")
        if not columns:
            raise ValueError(
                "recursive_cte requires an explicit columns=[...]; "
                "they must be available before the recursive step is built"
            )
        self._name = name
        # Validated before anchor / step exist so a column named "anchor"
        # is refused rather than silently overwritten by the slot below.
        self._cols = _validated_columns(
            self, columns, _RECURSIVE_INSTANCE_ATTRS, inferred=False
        )
        self._union_kw = "UNION" if union else "UNION ALL"
        self.row_builder = _make_row_builder(name, self._cols)
        self._alias: str | None = None
        # User-assigned bodies.  Both must be populated before the CTE
        # is rendered; the executor checks at render time.
        self.anchor: Any = None
        self.step: Any = None
        # Stamp column proxies just like CTE does; the same duck-typed
        # ColumnProxy(table=self, field=_PseudoField(...)) trick.
        from .proxy import ColumnProxy

        for col in self._cols:
            field = _PseudoField(attr_name=col, column_name=col)
            setattr(self, col, ColumnProxy(self, field))

    # ── TableProxy-shaped surface used by the executor ──────────────────
    # Identical to CTE's; duplicated rather than refactored into a base
    # because the two classes have meaningfully different internal
    # state (single builder vs. anchor + step) and refactoring would
    # introduce a diamond / mixin pattern for trivial savings.

    @property
    def _sql_name(self) -> str:
        return self._name

    @property
    def _meta(self) -> RecursiveCTE:
        return self

    @property
    def table_name(self) -> str:
        return self._name

    @property
    def sql_table(self) -> str:
        # CTE names are emitted as given everywhere (WITH, FROM, column
        # qualifiers), so no quoting is needed for them to agree.
        return self._name

    @property
    def fields(self) -> list[_PseudoField]:
        return [_PseudoField(c, c) for c in self._cols]

    @property
    def pk(self) -> None:
        return None

    @property
    def cls(self) -> type:
        return type(self)


def recursive_cte(
    name: str, columns: list[str], *, union: bool = False
) -> RecursiveCTE:
    """Build a forward-declared recursive CTE.

    Returns a RecursiveCTE whose column refs are available immediately
    so the recursive step can reference them.  Set `.anchor` and `.step`
    before using the CTE in an outer SELECT.

    Anchor and step are joined with UNION ALL by default.  Pass
    `union=True` for UNION, which drops duplicate rows and so terminates a
    traversal over cyclic data (a graph with a loop).  Column names follow
    the same rules as cte().
    """
    return RecursiveCTE(name, columns, union=union)


# Lateral is *the* legitimate use of CTE as a base class: the storage
# shape (name + inner builder + column list) is identical, and we want
# the same column-proxy stamping behaviour.  Only the rendering site
# differs, and that's the executor's concern — disambiguated by
# isinstance(jt, Lateral).  RecursiveCTE above is NOT a subclass because
# its internal state shape is different enough (anchor + step instead of
# a single builder) that inheritance would force awkward overrides.
class Lateral(CTE):
    """A LATERAL subquery — `LATERAL (inner_sql) alias(cols)` — usable as the
    right side of a JOIN where the inner SELECT can correlate to columns
    from preceding FROM/JOIN tables.

    Structurally identical to CTE (name + inner builder + column refs),
    so we subclass: same `_sql_name`, `_meta`, column-proxy stamping.
    The placement difference (FROM/JOIN vs WITH-clause) is handled by
    the executor via `isinstance(jt, Lateral)` when rendering joins.

    Inner-builder columns are inferred the same way CTE infers them
    (attribute names of explicit ColumnProxy refs, or for a bare SELECT
    the fields of T and of every JOINed source).  Pass `columns=[...]`
    explicitly when the inner SELECT projects opaque expressions.
    """


def lateral(
    name: str,
    builder: Any,
    columns: list[str] | None = None,
) -> Lateral:
    """Build a lateral subquery for use in a JOIN_LATERAL / LEFT_JOIN_LATERAL.

    Most calls don't need `columns` — same inference rules as cte().
    The returned object's column attributes (`lat.colname`) work as
    drop-in references in the outer SELECT's WHERE / projection / etc.
    """
    return Lateral(name, builder, columns)
