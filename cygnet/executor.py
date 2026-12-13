# executor.py — SQL rendering and execution engine.
#
# This module is where the abstract builder state becomes concrete SQL.
# Each public method pair (render_X / run_X) follows the same pattern:
# render builds the SQL string + params list; run calls render, executes
# the query via the db adapter, and optionally maps results back to
# dataclass instances.
#
# This is the only place where query-builder statements (SELECT, INSERT,
# UPDATE, DELETE) get assembled — every other layer (builders,
# predicates, proxies, JSON/array/FTS helpers, CTEs) either holds state or
# contributes a render_sql() fragment, but never produces a complete
# statement.  The exceptions are fixed-shape strings with no builder state:
# TRUNCATE and transaction control (BEGIN/SAVEPOINT/...) in __init__.py, the
# adapter-side catalog query in PsycopgDB.column_defaults, and the
# SAVEPOINT / RELEASE / ROLLBACK TO that PsycopgDB.stream issues around a
# streamed statement inside a transaction.
# Concentrating statement assembly here means the $N renumbering invariant, the
# clause-ordering invariant, and the DEFAULT-aware INSERT codegen
# all have exactly one place to live and be reasoned about.
#
# Row mapping (the inverse direction — rows back to objects) also lives
# here, in _row_mapper / _row_to_obj.  Keeping both directions in one file
# means the "column order matches meta.fields order" invariant — set up
# by the SELECT renderer and consumed by the row mapper — never has to
# cross a module boundary.
#
# The Executor is stateless (aside from the db handle) and short-lived —
# builders create one per .sql() or .__await__() call.  This keeps the
# executor free of accumulated state between queries.
#
# Rendering pipeline invariants:
#   - Params are appended to a single shared list in the exact order they
#     appear in the final SQL string.  Every render_* helper takes that
#     list and passes it down so $N numbering stays monotonic across all
#     clauses (SELECT list, JOIN ON, WHERE, GROUP BY, ORDER BY, SET, etc.).
#     Any caller that constructs placeholders independently (see INSERT's
#     `$1..$N` loop) must do so *after* every param has been appended, or
#     the numbering will skew.
#   - Clause emission order is fixed by the _render_* methods, not by the
#     builder's method-call order.  Builders just collect state.
#   - Transactions are NOT this module's concern.  cygnet.transaction() in
#     __init__.py flips db._in_transaction and issues BEGIN/SAVEPOINT; the
#     Executor only calls db.execute / db.execute_one, plus db.stream for
#     stream_select, which passes the call through; making an early exit
#     safe inside a transaction is the adapter's job (PsycopgDB.stream).

from __future__ import annotations

import weakref
from collections import Counter
from collections.abc import AsyncIterator, Callable
from typing import Any

from .annotations import DBKey
from .cte import Lateral, RecursiveCTE
from .ident import quote_ident
from .predicate import Literal, _All
from .proxy import ColumnProxy, TableProxy

# Note: ``from .builders import InsertBuilder`` stays function-local in
# run_save — that one IS a real module-level cycle
# (builders → executor → builders).  cte and proxy don't form cycles
# (cte's only proxy reference is lazy, inside its __init__), so lifting
# their imports to module scope is safe and removes the previous
# "duplicate import per call site" overhead.


def _check_conflict_column(col: ColumnProxy[Any], meta: Any, where: str) -> None:
    """Reject an ON CONFLICT column that does not belong to the INTO table.

    Only the bare column name is emitted, so a proxy from another table
    would silently name a same-named column of the target, or none (#63.3).
    Identity is by TableMeta: aliased views share their model's meta, and
    they are harmless here for the same bare-name reason.
    """
    owner = getattr(col._table, "_meta", None)
    if owner is not meta:
        owner_name = getattr(owner, "table_name", type(col._table).__name__)
        raise ValueError(
            f"{where} column {col._field.column_name!r} belongs to "
            f"{owner_name!r}, not to the INSERT target {meta.table_name!r}"
        )


class Executor:
    # Process-wide cache of "which columns on table T get a server-supplied
    # value when omitted?" (a non-NULL DEFAULT clause or an identity column;
    # see the adapter's column_defaults).  Outer mapping is a
    # WeakKeyDictionary keyed by the db adapter instance — when the
    # adapter is GC'd the entry evicts
    # automatically, avoiding the stale-entry hazard of an id()-based key
    # (memory addresses get reused).  Inner dict maps table_name -> set
    # of such column names.
    #
    # The cache lives at class level (not instance level) because Executor
    # is short-lived — one per .sql() / .__await__() call — and we want
    # the introspection cost to amortise across calls.  Entries are stable
    # for the lifetime of the schema, but adapters in long-running
    # services (pooled connections, daemons) typically outlive the
    # schemas they were first populated against.  After a migration that
    # changes DEFAULT clauses, callers must invoke
    # ``cygnet.flush_column_defaults(db?)`` to force re-introspection on
    # the next INSERT — otherwise the cache keeps omitting columns whose
    # DEFAULT was dropped or honouring a DEFAULT that's since been
    # rewritten.  Cygnet has no way to detect migrations on its own.
    _defaults_cache: weakref.WeakKeyDictionary[Any, dict[str, frozenset[str]]] = (
        weakref.WeakKeyDictionary()
    )

    def __init__(self, db: Any) -> None:
        self._db = db

    @classmethod
    def flush_column_defaults(cls, db: Any | None = None) -> None:
        """Evict cached column_defaults entries from the class-level cache.

        With ``db=None``: clears every adapter's entries.  With a specific
        adapter: pops just that adapter.  ``WeakKeyDictionary.pop`` with a
        default makes "adapter never cached" a silent no-op, so callers
        don't have to track whether they've INSERTed yet.
        """
        if db is None:
            cls._defaults_cache.clear()
        else:
            cls._defaults_cache.pop(db, None)

    async def _get_defaulted_columns(self, meta: Any) -> frozenset[str]:
        """Return the cached set of columns on ``meta``'s table that carry a
        DEFAULT clause in the schema.  Returns an empty frozenset for db
        adapters that don't implement the optional ``column_defaults``
        protocol method (FakeDB and any consumer-supplied adapter that
        doesn't introspect).

        The optional-method probe (hasattr) is the opt-in mechanism for
        DEFAULT-aware INSERT codegen.  Adapters that implement
        column_defaults get the new behaviour (None-valued fields with a
        DEFAULT are omitted from INSERT so the DEFAULT fires, then
        repopulated from RETURNING); adapters that don't get the
        historical behaviour (every field emitted, NULL included).
        Crucially this keeps tests that use FakeDB working unchanged.
        """
        if not hasattr(self._db, "column_defaults"):
            return frozenset()
        # The adapter gets the quoted name (#56): to_regclass parses its
        # argument as SQL, so a raw "My Table" resolves to NULL and a raw
        # "MixedT" folds to mixedt.  The cache stays keyed on the raw name.
        table_name = meta.table_name
        sql_table = meta.sql_table
        # setdefault is the atomic "get-or-create" that closes the race
        # window the previous get-then-set pattern carried: two tasks
        # could both see `per_table is None`, each construct a fresh
        # dict, and the slower one would clobber the faster one's writes
        # on assignment (S29).  setdefault returns the existing dict if
        # any thread has populated it, or installs ours otherwise, in a
        # single dictionary operation.
        #
        # The try/except handles the rare case of a custom adapter that
        # doesn't support weak references — WeakKeyDictionary refuses
        # such keys with TypeError.  We fall back to skip-caching for
        # that adapter: every INSERT re-introspects, which is slow but
        # correctness-preserving.
        try:
            per_table = self._defaults_cache.setdefault(self._db, {})
        except TypeError:
            return frozenset(await self._db.column_defaults(sql_table))
        cached = per_table.get(table_name)
        if cached is not None:
            return cached
        result = frozenset(await self._db.column_defaults(sql_table))
        per_table[table_name] = result
        return result

    # ── Predicate helpers ─────────────────────────────────────────────────────

    def _check_predicates(self, predicates: list[Any], verb: str) -> list[Any]:
        """Validate predicates for any verb.

        Returns the list of real predicates to render, or [] if cygnet.all
        was used or no predicates at all (SELECT only).  Raises ValueError
        if cygnet.all is mixed with real predicates, or if UPDATE/DELETE is
        missing a WHERE clause entirely.

        SELECT differs from UPDATE/DELETE in one place: an empty predicate
        list is allowed (reading all rows is normal).  Everywhere else the
        rules are the same — including the prohibition on mixing
        cygnet.all with real predicates, which used to be silently dropped
        in SELECT and is now consistently rejected.
        """
        # The returned list is the exact set of predicates the caller should
        # render.  Three return shapes the callers branch on:
        #   - []  → no WHERE clause should be emitted (either user wrote
        #           WHERE(cygnet.all) explicitly, or this is a SELECT with
        #           no predicates at all)
        #   - non-empty → emit WHERE with each predicate ANDed
        # The verb argument is used only in the error message; callers
        # MUST still gate WHERE emission on the returned list being
        # non-empty (see how _render_select, _render_update,
        # _render_delete all use `if checked:`).
        has_all = any(isinstance(p, _All) for p in predicates)
        real = [p for p in predicates if not isinstance(p, _All)]
        if not predicates:
            if verb == "SELECT":
                return []
            raise ValueError(
                f"{verb} requires a WHERE clause; "
                f"use WHERE(cygnet.all) to affect all rows"
            )
        if has_all and real:
            raise ValueError("cygnet.all cannot be combined with other predicates")
        if has_all:
            return []
        return real

    def _render_where(self, predicates: list[Any], params: list[Any]) -> str:
        """Render a WHERE clause from a list of renderable predicates.

        Multiple predicates (from chained .WHERE() calls) are ANDed together.
        Each predicate is wrapped in parens so compound predicates nest correctly:
        WHERE (a = $1) AND ((b > $2) OR (c < $3))
        """
        parts: list[str] = []
        for p in predicates:
            parts.append(f"({p.render_sql(params)})")
        return " AND ".join(parts)

    # ── SELECT ────────────────────────────────────────────────────────────────

    def render_select(self, b: Any) -> tuple[str, list[Any]]:
        # Public entry: own the params list here so the caller never has to
        # think about $N numbering.  _render_select mutates this list as
        # it walks the builder; on return its length == number of $N
        # placeholders in the SQL string.
        params: list[Any] = []
        sql = self._render_select(b, params)
        return sql, params

    async def run_select(self, b: Any) -> list[Any]:
        # No transaction handling here: SELECT is read-only and the adapter
        # decides whether it needs to be inside a transaction.
        sql, params = self.render_select(b)
        rows = await self._db.execute(sql, params)
        return self._map_select(b, rows)

    def _render_with_prefix(self, ctes: list[Any], params: list[Any]) -> str:
        # WITH prefix: each CTE renders as `name(cols) AS (inner_sql)`,
        # joined by ", ".  Shared by SELECT, UPDATE and DELETE, each of which
        # must call it before rendering anything else so that CTE params
        # come first and $N numbering stays monotonic across the statement
        # (ADR 0017).  Inner SQL is rendered through _render_select itself.
        # Recursive CTEs render as `name(cols) AS (anchor UNION [ALL] step)`;
        # if ANY of the WITH-list entries is recursive, PG requires the
        # WITH RECURSIVE keyword on the whole list (not per-CTE).
        #
        # The column-alias list is emitted for every CTE, not only recursive
        # ones (#59): it is what makes the names stamped on the CTE object
        # (explicit columns=[...] or inferred) the names PG defines, rather
        # than whatever PG derives for each select-list item (`count`,
        # `?column?`, a case-folded name).
        #
        # Anchor and step are each rendered with the SAME params list,
        # in declaration order: anchor params come before step params.
        # Nested CTEs (CTE referencing another CTE) work because the inner
        # SELECTs reference CTE names as plain table identifiers; the
        # WITH-list itself is flat at render time.
        if not ctes:
            return ""
        parts = []
        any_recursive = False
        for c in ctes:
            cols = ", ".join(quote_ident(col) for col in c._cols)
            if isinstance(c, RecursiveCTE):
                any_recursive = True
                if c.anchor is None or c.step is None:
                    raise ValueError(
                        f"recursive CTE {c._name!r} is missing its anchor or step"
                    )
                anchor_sql = self._render_select(c.anchor, params)
                step_sql = self._render_select(c.step, params)
                parts.append(
                    f"{c._name}({cols}) AS ({anchor_sql} {c._union_kw} {step_sql})"
                )
            else:
                inner_sql = self._render_select(c._builder, params)
                parts.append(f"{c._name}({cols}) AS ({inner_sql})")
        with_kw = "WITH RECURSIVE" if any_recursive else "WITH"
        return f"{with_kw} {', '.join(parts)} "

    def _render_select(self, b: Any, params: list[Any]) -> str:
        # FROM is normally required, but a SELECT with explicit columns
        # and no FROM is valid PG (`SELECT 1`, `SELECT now()`, recursive
        # CTE anchors, …).  The error path covers the more common
        # mistake — bare `await SELECT(db)` with neither FROM nor
        # columns — which would otherwise blow up later with a confusing
        # NoneType._meta failure.
        has_from = b._table is not None
        if not has_from and not b._columns:
            raise ValueError(
                "SELECT requires FROM or explicit columns; neither was supplied"
            )

        cte_prefix = self._render_with_prefix(b._ctes, params)

        if b._columns:
            # Explicit column selection: render each SQLRenderable.
            cols = ", ".join(c.render_sql(params) for c in b._columns)
        else:
            # No columns specified: select all fields from the primary table
            # and all joined tables.  We use explicit column names (not
            # "table.*") so the result order matches meta.fields regardless
            # of the physical column order (attnum) in PostgreSQL.
            # has_from must be True here (caught above when both are missing).
            #
            # This is the load-bearing invariant for the row mapper:
            # _row_mapper / _row_to_obj rely on result[i] corresponding to
            # meta.fields[i].  Emitting columns in meta.fields order here
            # is what makes that work.  Joins extend the same convention:
            # left table's fields first (length = len(left.fields)), then
            # each right table's fields (length = len(jt.fields)) in
            # b._joins order — which is exactly what _row_mapper's offset
            # arithmetic assumes.
            assert b._table is not None
            table = b._table._meta
            from_name = b._table._sql_name
            cols = ", ".join(
                f"{from_name}.{quote_ident(f.column_name)}" for f in table.fields
            )
            for _kind, jt, _on in b._joins:
                cols += ", " + ", ".join(
                    f"{jt._sql_name}.{quote_ident(f.column_name)}"
                    for f in jt._meta.fields
                )

        # DISTINCT goes immediately after SELECT, before the column list.
        # Three modes: plain DISTINCT, DISTINCT ON (cols), or neither.
        # The builder enforces mutual exclusion of the first two so we
        # don't have to here.
        if b._distinct:
            distinct = "DISTINCT "
        elif b._distinct_on:
            on_cols = ", ".join(c.render_sql(params) for c in b._distinct_on)
            distinct = f"DISTINCT ON ({on_cols}) "
        else:
            distinct = ""
        sql = f"{cte_prefix}SELECT {distinct}{cols}"

        # FROM / JOIN only emit when the user provided a table.  A no-FROM
        # SELECT with JOINs is meaningless; raise rather than emit broken
        # SQL.
        if has_from:
            assert b._table is not None
            from_clause = b._table._meta.sql_table
            if b._table._alias:
                from_clause += f" AS {b._table._alias}"
            sql += f" FROM {from_clause}"

            # Join order in the emitted SQL matches b._joins iteration
            # order, which matches the user's chained-method order on the
            # builder.  Mixing LATERAL with normal JOINs in one query is
            # legal — the isinstance(jt, Lateral) branch handles each
            # entry independently.  Both branches append on_pred params
            # AFTER any subquery-internal params for LATERAL, so $N
            # numbering keeps marching forward correctly.
            for kind, jt, on_pred in b._joins:
                if isinstance(jt, Lateral):
                    # JOIN LATERAL (inner_sql) alias ON cond.  The
                    # inner builder is rendered into the same params
                    # list (its $N indices come BEFORE the ON's), so
                    # numbering stays monotonic across the whole
                    # statement.
                    inner_sql = self._render_select(jt._builder, params)
                    on_sql = on_pred.render_sql(params)
                    # The alias list matters here as it does for a CTE
                    # (#59): it defines the names lat.<col> refers to.
                    lat_cols = ", ".join(quote_ident(col) for col in jt._cols)
                    sql += (
                        f" {kind} JOIN LATERAL ({inner_sql}) "
                        f"{jt._name}({lat_cols}) ON {on_sql}"
                    )
                else:
                    on_sql = on_pred.render_sql(params)
                    join_clause = jt._meta.sql_table
                    if jt._alias:
                        join_clause += f" AS {jt._alias}"
                    sql += f" {kind} JOIN {join_clause} ON {on_sql}"
        elif b._joins:
            raise ValueError("JOIN requires FROM")

        # SELECT allows missing WHERE (no safety rail) and explicit
        # WHERE(cygnet.all), but rejects cygnet.all mixed with real
        # predicates — same rule UPDATE/DELETE enforce, just centralized.
        checked = self._check_predicates(b._predicates, "SELECT")
        if checked:
            where = self._render_where(checked, params)
            sql += f" WHERE {where}"

        if b._group:
            group_cols = ", ".join(c.render_sql(params) for c in b._group)
            sql += f" GROUP BY {group_cols}"

        # HAVING follows GROUP BY (PG syntax order).  Multiple .HAVING()
        # calls AND together, mirroring how chained .WHERE() calls work.
        if b._having:
            having_parts = [f"({h.render_sql(params)})" for h in b._having]
            sql += f" HAVING {' AND '.join(having_parts)}"

        # Set operations (UNION / INTERSECT / EXCEPT) emit after the
        # left SELECT's body and before any compound-level ORDER BY /
        # LIMIT / OFFSET.  Each operand is rendered into the same params
        # list so $N numbering stays monotonic across the chain.
        #
        # Each operand is wrapped in parentheses (B7 / OQ8, 2026-06-21) so its
        # own ORDER BY / LIMIT / OFFSET / locking clause binds to THAT operand.
        # Without the parens those trailing clauses leaked into the compound —
        # silently rebinding to the whole UNION, or duplicating the left
        # builder's compound-level ORDER BY into a syntax error.  The left
        # builder stays unparenthesised: its trailing clauses are the
        # compound-level ones, emitted just below, per the documented contract.
        #
        # #60: PG binds INTERSECT tighter than UNION / EXCEPT, so a flat
        # `a UNION (b) INTERSECT (c)` would evaluate as `a UNION (b INTERSECT
        # c)`.  The builder promises left-to-right evaluation, so when an
        # INTERSECT follows a UNION / EXCEPT not yet grouped, the accumulated
        # left side is parenthesised.  Only that case needs it: same-precedence
        # ops and INTERSECT-then-UNION already associate left in PG.  The WITH
        # list stays outside the parens so later operands keep CTE scope.
        low_prec_pending = False
        for op_kw, other in b._set_ops:
            other_sql = self._render_select(other, params)
            is_intersect = op_kw.startswith("INTERSECT")
            if is_intersect and low_prec_pending:
                sql = f"{cte_prefix}({sql[len(cte_prefix) :]})"
                low_prec_pending = False
            elif not is_intersect:
                low_prec_pending = True
            sql += f" {op_kw} ({other_sql})"

        if b._order:
            order_parts: list[str] = []
            for c, d in b._order:
                if b._set_ops:
                    # #60: a trailing ORDER BY binds to the compound, where PG
                    # accepts only output-column names or ordinals.  A column
                    # proxy names its output column unqualified; a Literal is
                    # the escape hatch for ordinals / aliases; any other
                    # expression is rejected by PG unconditionally, so fail
                    # here with a pointer rather than at execution.
                    if isinstance(c, ColumnProxy):
                        rendered = quote_ident(c._field.column_name)
                    elif isinstance(c, Literal):
                        # isinstance, not the duck-typed direction flag: the
                        # pass-through is a trust grant, and any renderable
                        # could carry that attribute (#90).
                        rendered = c.render_sql(params)
                    else:
                        raise ValueError(
                            "ORDER BY after UNION/INTERSECT/EXCEPT accepts only "
                            "output columns (a column proxy, or lit() with a "
                            "column name or ordinal); PostgreSQL rejects "
                            "expressions here, so move the set operation into a "
                            "subquery or CTE"
                        )
                else:
                    rendered = c.render_sql(params)
                # Append the direction unless it is the implicit ASC on a
                # Literal, whose SQL may already include one (e.g.,
                # cygnet.lit("created_at DESC")).  Any explicit direction —
                # DESC, or NULLS FIRST/LAST — is always appended (#70.1):
                # dropping it silently changed the order, whereas a literal
                # that also carries a direction fails loudly in PG.
                # isinstance rather than a duck-typed flag, matching the
                # compound pass-through above (#114).  ColumnProxy, op()
                # results, and SuffixOp take any suffix.
                if d != "ASC" or not isinstance(c, Literal):
                    rendered += f" {d}"
                order_parts.append(rendered)
            sql += f" ORDER BY {', '.join(order_parts)}"

        if b._limit is not None:
            sql += f" LIMIT {b._limit}"

        # OFFSET follows LIMIT in PG syntax.  Both LIMIT and OFFSET are
        # interpolated as integers — never user-controlled — and the
        # builder methods reject negatives, so this is safe to inline.
        if b._offset is not None:
            sql += f" OFFSET {b._offset}"

        # Row-level locking clause appears last in PG's SELECT pipeline
        # (after ORDER BY / LIMIT / OFFSET).  _LockClause renders the
        # full `FOR UPDATE [OF …] [NOWAIT|SKIP LOCKED]` fragment; the
        # params list is threaded for protocol uniformity even though
        # locking takes no parameters.
        if b._lock is not None:
            # S37, #117: each OF target must name exactly one FROM/JOIN entry.
            # Scope: this matches OF targets to FROM/JOIN entries by PG
            # reference name (63-byte truncated); it does not model
            # search_path.  That is the name OF emits (builders._reference_name)
            # and the comparison FOLLOW uses, and PG resolves OF by it alone,
            # so a proxy for another model with the same reference name names
            # that entry and is accepted.  No match is a PG error, but only at
            # execution.  Several matches (audit.nodes and nodes both occupy
            # "nodes") are worse: PG 18 silently locks the first and leaves the
            # rest unlocked.  Both are rejected here.
            if b._lock.of:
                # Function-local: builders imports executor (see note at top).
                from .builders import _reference_key, _reference_name

                sources = [jt for _kind, jt, _on in b._joins]
                if b._table is not None:
                    sources.append(b._table)
                matches = Counter(_reference_key(_reference_name(s)) for s in sources)
                for t in b._lock.of:
                    ref = _reference_name(t)
                    # Name the qualified form too when it differs (audit.nodes
                    # vs nodes): the reference name alone hides which proxy
                    # the caller passed.
                    qualified = str(t._sql_name)
                    shown = repr(ref) if qualified == ref else f"{ref!r} ({qualified})"
                    n = matches[_reference_key(ref)]
                    if n == 0:
                        raise ValueError(
                            f"FOR_UPDATE/FOR_SHARE OF references {shown}, which "
                            f"is not the FROM table or a joined table in this "
                            f"query"
                        )
                    if n > 1:
                        raise ValueError(
                            f"FOR_UPDATE/FOR_SHARE OF references {shown}, which "
                            f"matches {n} FROM/JOIN entries; PostgreSQL would "
                            f"lock only the first.  Alias the others with "
                            f".AS() so the reference name is unique"
                        )
            sql += " " + b._lock.render_sql(params)

        return sql

    def _object_or_none_if_miss(self, meta: Any, chunk: Any, *, can_miss: bool) -> Any:
        """Map a row-chunk to a dataclass instance, or None if this chunk
        represents an outer-join miss.

        ``can_miss`` is the caller's decision about whether the chunk can
        legitimately be all-NULL: True for a source whose own join is
        LEFT/FULL, and for any source to the left of a later RIGHT/FULL
        join (the FROM table included); False otherwise (#57).

        Miss-detection prefers the PK column when present: for a base-table
        PK (NOT NULL by definition) a matched row never carries a NULL there,
        so PK=None unambiguously means "outer-join miss".  This is a heuristic,
        not a universal truth — a model whose PK maps to a genuinely *nullable*
        column on the nullable side of an outer join could be misread as a miss
        (S31).  That's atypical, since PKs are NOT NULL; and CTEs / derived
        sources carry no PK (``meta.pk is None``), so they take the all-NULL
        fallback below rather than this path.
        """
        if can_miss:
            if meta.pk is not None:
                # S38: meta.pk_idx is precomputed at introspection time — this
                # was an O(len(fields)) .index() scan per joined-table chunk
                # per result row on the hot mapping path.
                pk_idx = meta.pk_idx
                if chunk[pk_idx] is None:
                    return None
            elif all(v is None for v in chunk):
                return None
        return self._row_to_obj(meta, chunk)

    def _row_mapper(self, b: Any) -> Callable[[Any], Any]:
        """Resolve the per-row mapping function ONCE for a query.

        Mode (columnar / join / simple) and every query-shape invariant —
        join nullability, per-table column slices, each table's row_builder —
        depend only on the builder, not the row.  They're resolved here and
        closed over, instead of recomputed per row in the hot loop.  Both
        _map_select (en-bloc) and stream_select call this once and apply the
        result to every row, so the two paths cannot diverge.
        """
        # 1. Explicit columns → raw tuple (no object mapping).  Projected
        #    columns are arbitrary renderables (functions, literals,
        #    expressions), so no field→attribute mapping exists to rebuild a
        #    dataclass from them.
        if b._columns:
            return lambda row: tuple(row)

        # 2. JOINs → (left_obj, right_obj, ...).  Slices and nullability are
        #    fixed by query shape, so precompute them once.  PG associates
        #    joins left to right, so a RIGHT/FULL join NULL-extends everything
        #    to its left — the FROM table and every earlier join, INNER ones
        #    included (#57).  A join's own LEFT/FULL makes its right side
        #    nullable too.  This over-approximates (a strict INNER join after
        #    the FULL can't really be NULL here, and WHERE/ON nullability is
        #    not analysed), which is harmless for PK-bearing tables since a
        #    matched row never has a NULL PK; see _object_or_none_if_miss.
        if b._joins:
            left_meta = b._table._meta
            left_n = len(left_meta.fields)
            left_can_miss = any(kind in ("RIGHT", "FULL") for kind, _, _ in b._joins)
            # One reverse pass: later_outer[i] says whether any join after i
            # is RIGHT/FULL.
            later_outer: list[bool] = []
            seen_outer = False
            for kind, _jt, _on in reversed(b._joins):
                later_outer.append(seen_outer)
                seen_outer = seen_outer or kind in ("RIGHT", "FULL")
            later_outer.reverse()
            plan: list[tuple[Any, int, int, bool]] = []
            offset = left_n
            for (kind, jt, _on), nulled_later in zip(
                b._joins, later_outer, strict=True
            ):
                n = len(jt._meta.fields)
                can_miss = kind in ("LEFT", "FULL") or nulled_later
                plan.append((jt._meta, offset, offset + n, can_miss))
                offset += n

            def map_join(row: Any) -> Any:
                left_obj = self._object_or_none_if_miss(
                    left_meta, row[:left_n], can_miss=left_can_miss
                )
                right_objs = [
                    self._object_or_none_if_miss(m, row[start:stop], can_miss=cm)
                    for (m, start, stop, cm) in plan
                ]
                return (left_obj, *right_objs)

            return map_join

        # 3. Simple query → dataclass instance (namedtuple for a CTE /
        #    Lateral source, #68.1) via the table's row_builder,
        #    returned directly (no wrapper frame on the hottest mapping path).
        #    The annotation pins the Any-typed attribute to the declared return.
        build: Callable[[Any], Any] = b._table._meta.row_builder
        return build

    def _map_select(self, b: Any, rows: list[Any]) -> list[Any]:
        map_one = self._row_mapper(b)
        return [map_one(row) for row in rows]

    async def stream_select(self, b: Any) -> AsyncIterator[Any]:
        """Async generator yielding mapped objects one at a time.

        Avoids materialising the full result set in memory — useful for
        analytics-shaped queries that return many rows.  The underlying
        db adapter must implement `stream(sql, params) -> AsyncIterator[tuple]`,
        a plain method returning an async iterator (an async generator works);
        PsycopgDB.stream (psycopg's single-row mode, no transaction
        required) is the reference implementation.
        """
        # No db._in_transaction check here: whether streaming needs a
        # transaction is the adapter's business, and psycopg's single-row
        # mode does not.
        if not hasattr(self._db, "stream"):
            raise TypeError(
                f"{type(self._db).__name__} does not implement stream(); "
                "the db adapter must provide a stream(sql, params) method "
                "returning an async iterator to support streaming SELECTs"
            )
        sql, params = self.render_select(b)
        # Yield-per-row; mapping is done lazily so the row buffer never
        # has to materialise the whole result set.  Each yielded object
        # is a fresh dataclass instance (or tuple, per _row_mapper's mode).
        mapper = self._row_mapper(b)
        rows = self._db.stream(sql, params)
        try:
            async for row in rows:
                yield mapper(row)
        finally:
            # Closing this generator does not close the adapter's generator
            # it iterates, so aclosing(builder.stream()) would otherwise
            # leave the adapter's cleanup (cursor close, savepoint rollback)
            # to the GC finalizer, which can run after the caller's next
            # statement (#61).  Adapters may return a plain async iterator
            # with nothing to close.
            aclose = getattr(rows, "aclose", None)
            if aclose is not None:
                await aclose()

    # ── INSERT ────────────────────────────────────────────────────────────────

    def render_insert(self, b: Any) -> tuple[str, list[Any]]:
        # Public render entry point used by InsertBuilder.sql() — preserves
        # the historical 2-tuple return type for backward compatibility.
        # Delegates to _render_insert which carries an extra
        # ``defaulted_columns`` parameter for the async run_insert path.
        # .sql() can't introspect (it's sync; introspection requires a db
        # round-trip), so it always passes an empty set — meaning a
        # caller inspecting the rendered SQL sees every field emitted,
        # exactly as before this fix.  This is correct for the inspection
        # use case: callers want to see what Cygnet WOULD have rendered
        # absent the DEFAULT-aware column omission.  run_insert sees the
        # real SQL via _render_insert_with_defaults.
        sql, params, _omitted = self._render_insert(b, frozenset())
        return sql, params

    def _render_insert(
        self, b: Any, defaulted_columns: frozenset[str]
    ) -> tuple[str, list[Any], list[Any]]:
        """Internal INSERT render that supports the DEFAULT-aware column-omit
        path.  Returns ``(sql, params, omitted_default_fields)`` — the third
        element is the list of FieldMeta entries that were omitted because
        the in-memory value was None and the schema column carries a
        DEFAULT.  ``run_insert`` extends the RETURNING clause to fetch
        those values and patches them back onto the in-memory object so
        the application's view matches what PG stored.
        """
        # Catch the missing-INTO mistake before it surfaces as a
        # confusing AttributeError on b._table._meta.  Same pattern
        # as render_select's missing-FROM guard.
        if b._table is None:
            raise ValueError(
                "INSERT requires INTO(table) before VALUES / BULK_VALUES / SELECT"
            )
        meta = b._table._meta
        # ON_CONFLICT is currently scoped to the single-row VALUES path.
        # BULK_VALUES + ON_CONFLICT and INSERT…SELECT + ON_CONFLICT
        # would need extra row-counting / PK-population care to handle
        # skipped rows; raise upfront rather than emit broken SQL.  Gated
        # on any spec, not just one with an action, so a target-only spec
        # can't slip past it (#63.2).
        if b._on_conflict is not None and (
            b._select_source is not None or b._bulk_objs is not None
        ):
            raise ValueError(
                "ON_CONFLICT is not yet supported with BULK_VALUES or "
                "INSERT…SELECT; use single-row VALUES(obj) for now"
            )
        # A conflict target with no action used to be dropped from the SQL,
        # turning an intended upsert into a plain INSERT that then fails on
        # the duplicate (#63.2).  Raise rather than pick an action for the
        # caller: the action is an explicit, terminal choice (S35).
        if b._on_conflict is not None and b._on_conflict.action is None:
            raise ValueError(
                "ON_CONFLICT(...) / ON_CONFLICT_CONSTRAINT(...) requires an "
                "action: chain .DO_NOTHING(), .DO_UPDATE(...) or "
                ".DO_UPDATE_FROM_EXCLUDED(...)"
            )
        # No value source at all is a mistake, not a request for DEFAULT
        # VALUES (#58); an explicit VALUES() with no arguments is the
        # spelling for that.  _obj is checked too because run_save builds
        # its INSERT by setting _obj directly.
        if (
            b._select_source is None
            and b._bulk_objs is None
            and b._obj is None
            and not b._values_set
        ):
            raise ValueError("INSERT requires VALUES / BULK_VALUES / SELECT after INTO")
        # INSERT … SELECT: target columns followed by an inner SELECT in
        # place of VALUES.  Routed first so the SELECT path doesn't fall
        # into _extract_insert_fields' kwargs validation.  The SELECT
        # source has no in-memory dataclass values to omit — every column
        # in the target list is supplied by the inner query — so the
        # DEFAULT-aware path doesn't apply here.
        if b._select_source is not None:
            sel_sql, sel_params = self._render_insert_select(b, meta)
            return sel_sql, sel_params, []
        # Bulk path: many objects -> a single VALUES (…), (…), … clause.
        # Routed before the single-row path so type checks and validation
        # don't double-fire.  PG requires one column list for every row, so
        # bulk cannot omit a column per row the way single-row INSERT does;
        # it writes the DEFAULT keyword into each None cell of a
        # DEFAULT-bearing column instead (#64.1).  `omitted` here lists the
        # fields that had at least one DEFAULT cell; run_insert patches only
        # those cells.
        if b._bulk_objs is not None:
            return self._render_bulk_insert(b, meta, defaulted_columns)

        params: list[Any] = []
        obj, kwargs = b._obj, b._kwargs

        # Object takes precedence over kwargs — if both are provided,
        # all fields are extracted from the object and kwargs are ignored.
        # This is intentional: VALUES(obj, key=val) would otherwise have
        # ambiguous semantics ("override one field on the obj"?  "merge
        # both"?), so we collapse to the simpler rule and document it.
        if obj is not None:
            # Type check: catch wrong-model VALUES() before getattr blows up
            # on a missing attribute.  Mirrors the same check in render_update.
            if not isinstance(obj, meta.cls):
                raise TypeError(
                    f"INSERT into {meta.cls.__name__} expects a "
                    f"{meta.cls.__name__} instance, got "
                    f"{type(obj).__name__}: {obj!r}"
                )
            kwargs = {f.attr_name: getattr(obj, f.attr_name) for f in meta.fields}

        columns, omitted = self._extract_insert_fields(
            meta, kwargs, params, defaulted_columns
        )
        # `columns` stays raw (it is compared against raw names elsewhere);
        # quote only when rendering.
        col_sql = ", ".join(quote_ident(c) for c in columns)
        # Placeholders are $1..$N in the same order as `columns`, because
        # _extract_insert_fields appends to params in that same order.
        # INSERT never shares params with other clauses, so starting at $1
        # is always correct here.
        val_sql = ", ".join(f"${i + 1}" for i in range(len(columns)))
        if columns:
            sql = f"INSERT INTO {meta.sql_table} ({col_sql}) VALUES ({val_sql})"
        else:
            # Every field was omitted (DBKey-None PK, DEFAULT-omitted or
            # unnamed fields): "() VALUES ()" is a syntax error, and DEFAULT
            # VALUES is PG's spelling for the same row (#58).  ON CONFLICT
            # and RETURNING are both legal after it.
            sql = f"INSERT INTO {meta.sql_table} DEFAULT VALUES"

        # ON CONFLICT clause emits between VALUES and RETURNING.  The
        # action's own params (DO UPDATE SET kwarg values) are appended
        # after VALUES's params, keeping $N numbering monotonic.
        if b._on_conflict is not None:
            sql += " " + self._render_on_conflict(b, meta, params)

        # RETURNING: PK if DBKey, plus any columns we omitted in favour of
        # the schema DEFAULT so the caller can patch the in-memory object
        # with the DB-generated values.  Position matters — the run_insert
        # consumer unpacks the row positionally: PK first (when DBKey),
        # then omitted-default fields in meta.fields order (preserved by
        # _extract_insert_fields' iteration order).
        returning_cols: list[str] = []
        if meta.pk and meta.pk.primary_key == DBKey:
            returning_cols.append(quote_ident(meta.pk.column_name))
        returning_cols.extend(quote_ident(f.column_name) for f in omitted)
        if returning_cols:
            sql += f" RETURNING {', '.join(returning_cols)}"

        return sql, params, omitted

    def _render_on_conflict(self, b: Any, meta: Any, params: list[Any]) -> str:
        """Render the `ON CONFLICT [target] [action]` clause.

        Target: either the explicit column list, the named constraint,
        or — for ON_CONFLICT_DO_NOTHING() with no preceding target —
        nothing at all.

        Action: `DO NOTHING` (always valid), or `DO UPDATE SET …`.  PG
        requires a target for DO UPDATE; the spec's __post_init__
        validates that invariant when the InsertBuilder methods build
        the spec, so by the time we get here every action="update"
        spec has a target.  Reads from a single ``_on_conflict`` spec
        (S5/S7); the isinstance(ColumnProxy) checks are belt-and-
        suspenders against direct spec construction that bypassed the
        builder's typed surface.
        """
        spec = b._on_conflict
        parts = ["ON CONFLICT"]
        # Target.
        if spec.target is not None:
            target_cols: list[str] = []
            for c in spec.target:
                if isinstance(c, ColumnProxy):
                    _check_conflict_column(c, meta, "ON_CONFLICT target")
                    target_cols.append(quote_ident(c._field.column_name))
                else:
                    raise TypeError(
                        f"ON_CONFLICT target must be a ColumnProxy, "
                        f"got {type(c).__name__}"
                    )
            parts.append(f"({', '.join(target_cols)})")
        elif spec.constraint is not None:
            parts.append(f"ON CONSTRAINT {spec.constraint}")

        # Action.
        if spec.action == "nothing":
            parts.append("DO NOTHING")
        elif spec.action == "update":
            if spec.excluded_cols is not None:
                # SET col = EXCLUDED.col for each column
                set_parts = []
                for c in spec.excluded_cols:
                    if not isinstance(c, ColumnProxy):
                        raise TypeError(
                            f"DO_UPDATE_FROM_EXCLUDED target must be "
                            f"ColumnProxy, got {type(c).__name__}"
                        )
                    _check_conflict_column(c, meta, "DO_UPDATE_FROM_EXCLUDED")
                    name = quote_ident(c._field.column_name)
                    set_parts.append(f"{name} = EXCLUDED.{name}")
                parts.append(f"DO UPDATE SET {', '.join(set_parts)}")
            else:
                # DO_UPDATE(**kwargs): SET col = <value>, with field-name
                # validation against the target table.
                fields = spec.set_kwargs or {}
                known = {f.attr_name for f in meta.fields}
                unknown = set(fields) - known
                if unknown:
                    raise ValueError(
                        f"Unknown field(s) for {meta.cls.__name__}: {sorted(unknown)}"
                    )
                set_parts = []
                # Iterate meta.fields for stable ordering (same convention
                # as render_update).
                # A renderable value (T.hits + 1, fn(...), a column) renders
                # in place, exactly as render_update's SET does (ADR 0025);
                # binding it as a parameter hands the driver an expression
                # object it cannot adapt (#63.1).  Rendering into the shared
                # params list keeps $N numbering monotonic (ADR 0017).
                for f in meta.fields:
                    if f.attr_name in fields:
                        value = fields[f.attr_name]
                        if hasattr(value, "render_sql"):
                            rhs = value.render_sql(params)
                        else:
                            params.append(value)
                            rhs = f"${len(params)}"
                        set_parts.append(f"{quote_ident(f.column_name)} = {rhs}")
                parts.append(f"DO UPDATE SET {', '.join(set_parts)}")
            # DO UPDATE ... WHERE (#115).  Rendered after SET into the shared
            # params list, so its $N follow the SET params and precede any
            # RETURNING (ADR 0017).  Column proxies render as table.col,
            # which PG reads as the existing (conflicting) row here.
            if spec.update_where is not None:
                parts.append(f"WHERE {self._render_where([spec.update_where], params)}")
        return " ".join(parts)

    def _render_insert_select(self, b: Any, meta: Any) -> tuple[str, list[Any]]:
        """Render `INSERT INTO target (cols) SELECT ...`.

        Target columns are either user-supplied (b._select_columns) or
        inferred from the source SelectBuilder's explicit ColumnProxy
        list.  Validates that every named column actually exists on the
        target so a typo doesn't reach PG as a confusing late error.
        """
        source = b._select_source
        if b._select_columns is not None:
            columns = list(b._select_columns)
        else:
            if not source._columns:
                raise ValueError(
                    "INSERT…SELECT column inference requires the source "
                    "SELECT to use explicit ColumnProxy columns; pass "
                    "columns=[...] to .SELECT() if the source projects "
                    "opaque expressions"
                )
            columns = []
            for c in source._columns:
                if isinstance(c, ColumnProxy):
                    columns.append(c._field.column_name)
                else:
                    raise ValueError(
                        f"INSERT…SELECT can't infer a target column from "
                        f"{c!r}; pass columns=[...] explicitly"
                    )

        known = {f.column_name for f in meta.fields}
        unknown = set(columns) - known
        if unknown:
            raise ValueError(
                f"Unknown columns for {meta.cls.__name__}: {sorted(unknown)}"
            )

        # Render the source SELECT into the same params list, then prefix
        # with INSERT INTO target (cols).  The inner SELECT's $N indices
        # start at 1; that's still correct because the INSERT clause has
        # no params of its own.
        params: list[Any] = []
        inner_sql = self._render_select(source, params)
        col_sql = ", ".join(quote_ident(c) for c in columns)
        sql = f"INSERT INTO {meta.sql_table} ({col_sql}) {inner_sql}"
        if meta.pk and meta.pk.primary_key == DBKey:
            sql += f" RETURNING {quote_ident(meta.pk.column_name)}"
        return sql, params

    def _render_bulk_insert(
        self, b: Any, meta: Any, defaulted_columns: frozenset[str] = frozenset()
    ) -> tuple[str, list[Any], list[Any]]:
        """Render a multi-row VALUES (…), (…), … INSERT.

        Column shape is determined by the first object: whichever fields
        appear (with non-None DBKey) become the column list, and every
        subsequent row must populate the same set.  Per-row params are
        appended in column order; placeholder numbering is monotonic
        across all rows so $N indices stay aligned with the params list.

        A None cell in a column listed in ``defaulted_columns`` renders the
        ``DEFAULT`` keyword and binds no param (#64.1): the column list must
        be shared by every row, so the single-row "omit the column" rule is
        applied per cell instead.  Returns ``(sql, params, omitted)`` where
        ``omitted`` lists, in field order, the fields that had at least one
        DEFAULT cell; they are added to RETURNING for run_insert to patch.
        """
        objs = b._bulk_objs
        # Type-check up front rather than at each setattr call.
        for o in objs:
            if not isinstance(o, meta.cls):
                raise TypeError(
                    f"BULK_VALUES expected {meta.cls.__name__}, got {type(o).__name__}"
                )

        # The emitted column shape is fixed by the first row (a bulk INSERT
        # requires every row to share it), so we don't run
        # _extract_insert_fields per row.  That call rebuilt a throwaway kwargs
        # dict plus the known/unknown attr sets on EVERY row and was the
        # dominant cost of bulk rendering (~855 ns/row → ~500 ns/row once
        # hoisted; profiled 2026-06-27, ADR 0026).  Instead we replay its
        # field-order classification inline over each object's attributes,
        # including the first (whose row_cols becomes the reference shape),
        # because the first row needs per-cell DEFAULT tokens too.  Field order
        # is preserved so an AppKey-None still short-circuits (raising) before
        # any shape mismatch is reported, with the same message
        # _extract_insert_fields uses.  `plan` caches the per-field facts so
        # the hot loop avoids repeated FieldMeta attribute lookups.
        plan = [
            (
                fld.attr_name,
                fld.column_name,
                fld.primary_key == DBKey,
                fld.primary_key is not None,
                fld.primary_key is None and fld.column_name in defaulted_columns,
            )
            for fld in meta.fields
        ]
        params: list[Any] = []
        pappend = params.append
        columns: list[str] | None = None
        row_tuples: list[str] = []
        default_attrs: set[str] = set()
        for o in objs:
            row_cols: list[str] = []
            tokens: list[str] = []
            rappend = row_cols.append
            tappend = tokens.append
            for attr_name, column_name, is_dbkey, is_pk, is_defaulted in plan:
                val = getattr(o, attr_name)
                if val is None:
                    # DBKey=None → omit (the DB generates it).  Any other PK
                    # marker with None is an application error, exactly as the
                    # single-row path raises in _extract_insert_fields.
                    if is_dbkey:
                        continue
                    if is_pk:
                        raise ValueError(
                            f"{meta.cls.__name__}.{attr_name} is AppKey but "
                            "value is None — the application must supply this key"
                        )
                    if is_defaulted:
                        rappend(column_name)
                        tappend("DEFAULT")
                        default_attrs.add(attr_name)
                        continue
                rappend(column_name)
                pappend(val)
                tappend(f"${len(params)}")
            if columns is None:
                columns = row_cols
            elif row_cols != columns:
                raise ValueError(
                    "BULK_VALUES requires consistent column shape across rows; "
                    f"first row had {columns}, this row has {row_cols}"
                )
            row_tuples.append("(" + ", ".join(tokens) + ")")
        assert columns is not None  # BULK_VALUES rejects an empty list

        if columns:
            col_sql = ", ".join(quote_ident(c) for c in columns)
            values_sql = ", ".join(row_tuples)
        else:
            # Only a DBKey-None PK was left to omit (models always have a PK,
            # and other fields are emitted or DEFAULT-tokened), so "() VALUES
            # (), ()" would be a syntax error.  DEFAULT VALUES is single-row
            # only; naming the PK with a DEFAULT per row keeps one RETURNING
            # row per object for the PK patch-back (#58).
            col_sql = quote_ident(meta.pk.column_name)
            values_sql = ", ".join("(DEFAULT)" for _ in objs)
        sql = f"INSERT INTO {meta.sql_table} ({col_sql}) VALUES {values_sql}"

        omitted = [f for f in meta.fields if f.attr_name in default_attrs]
        returning_cols: list[str] = []
        if meta.pk and meta.pk.primary_key == DBKey:
            returning_cols.append(quote_ident(meta.pk.column_name))
        returning_cols.extend(quote_ident(f.column_name) for f in omitted)
        if returning_cols:
            sql += f" RETURNING {', '.join(returning_cols)}"
        return sql, params, omitted

    async def run_insert(self, b: Any) -> Any:
        # Fetch DEFAULT-aware column metadata before rendering.  Applies to
        # single-row VALUES (column omission) and BULK_VALUES (per-cell
        # DEFAULT, #64.1); INSERT…SELECT has no in-memory values to omit,
        # so it skips the introspection round-trip.
        # b._table can be None here (the missing-INTO mistake); defer the
        # _meta dereference until after _render_insert has the chance to
        # raise its more-informative ValueError.
        defaulted: frozenset[str] = frozenset()
        if b._table is not None and b._select_source is None:
            defaulted = await self._get_defaulted_columns(b._table._meta)

        sql, params, omitted = self._render_insert(b, defaulted)
        meta = b._table._meta

        # INSERT … SELECT: no input objects to mutate, but for DBKey
        # targets we still want to surface the generated PKs so callers
        # can chain them into follow-up queries.
        if b._select_source is not None:
            if meta.pk and meta.pk.primary_key == DBKey:
                rows = await self._db.execute(sql, params)
                return [row[0] for row in rows]
            await self._db.execute(sql, params)
            return None

        # Bulk path: returns N rows for DBKey models, populates each obj's
        # PK in input order, returns the list of generated keys.  RETURNING
        # also carries every field that had a DEFAULT cell (`omitted`), for
        # DBKey and AppKey models alike; AppKey with none has no RETURNING.
        if b._bulk_objs is not None:
            is_dbkey = bool(meta.pk and meta.pk.primary_key == DBKey)
            if is_dbkey or omitted:
                # Which cells rendered DEFAULT must be captured before the
                # await: a cell is DEFAULT iff its value was None (the render
                # rule for a defaulted field), and patching an object that
                # appears twice would otherwise hide the second row's cells.
                # Explicit cells are not patched, matching single-row INSERT.
                default_cells = (
                    [
                        [getattr(o, f.attr_name) is None for f in omitted]
                        for o in b._bulk_objs
                    ]
                    if omitted
                    else [[]] * len(b._bulk_objs)
                )
                rows = await self._db.execute(sql, params)
                if len(rows) != len(b._bulk_objs):
                    raise RuntimeError(
                        f"BULK_VALUES expected {len(b._bulk_objs)} RETURNING "
                        f"rows for {meta.cls.__name__}, got {len(rows)}"
                    )
                # S30: PKs are assigned positionally, which relies on
                # PostgreSQL returning multi-row `VALUES … RETURNING` rows in
                # VALUES (insertion) order.  PG does this for a single-table
                # multi-row INSERT in every current version, but it is not a
                # documented guarantee — `strict=True` catches a count mismatch,
                # not a reorder.  OQ9 resolved to LEAVE (document the assumption,
                # don't redesign); explicit row-correlation would be the fix if
                # PG's behaviour ever changed.
                pos = 1 if is_dbkey else 0
                for o, row, cells in zip(
                    b._bulk_objs, rows, default_cells, strict=True
                ):
                    if is_dbkey:
                        setattr(o, meta.pk.attr_name, row[0])
                    for i, f in enumerate(omitted):
                        if cells[i]:
                            setattr(o, f.attr_name, row[pos + i])
                return [row[0] for row in rows] if is_dbkey else None
            await self._db.execute(sql, params)
            return None

        # Single-row path.  RETURNING shape is [pk?, *omitted_default_cols] —
        # so when there's a DBKey we always have at least the PK to
        # unpack, and when omitted is non-empty we additionally unpack
        # the DEFAULT-fired values back onto the in-memory object.  For
        # AppKey models with no omitted defaults, RETURNING is absent
        # and we fall through to the bare execute branch at the bottom.
        if meta.pk and meta.pk.primary_key == DBKey:
            # execute_one because RETURNING produces exactly one row.
            row = await self._db.execute_one(sql, params)
            if row is None:
                # Without ON CONFLICT, a None RETURNING is always a
                # problem — driver bug or row not inserted, and the
                # caller can't distinguish those cases from a
                # legitimately-NULL PK (PG never produces one).  With
                # ON CONFLICT, an empty RETURNING is a *normal* outcome:
                # DO NOTHING skipped the conflict, or DO UPDATE ... WHERE
                # (#115) found its condition false and skipped the row.
                # We let None bubble up rather than raising.
                if b._on_conflict is not None:
                    return None
                raise RuntimeError(
                    f"INSERT...RETURNING produced no row for "
                    f"{meta.cls.__name__} — driver bug or row not inserted"
                )
            # Mutate the original object in-place to populate its PK
            # and any DEFAULT-fired column values.  Position 0 is always
            # the PK (DBKey branch); positions 1..N correspond to the
            # omitted_default_fields in declaration order.  Without
            # b._obj (i.e. kwargs-only INSERT) we have nothing to mutate,
            # so the omitted-field values are simply discarded — the
            # PK is still returned to the caller as the sole return
            # value, matching the historical contract.
            if b._obj is not None:
                setattr(b._obj, meta.pk.attr_name, row[0])
                for i, f in enumerate(omitted, start=1):
                    setattr(b._obj, f.attr_name, row[i])
            return row[0]

        # AppKey path with omitted-default columns: still need to fetch
        # them via execute_one to patch the in-memory object.  Without
        # omitted defaults this collapses to the historical bare execute.
        if omitted and b._obj is not None:
            row = await self._db.execute_one(sql, params)
            if row is None:
                # S28 (2026-05-22): symmetric defensive raise matching
                # the DBKey branch above — AppKey INSERTs with omitted
                # defaults always produce exactly one RETURNING row
                # unless ON CONFLICT skipped it (DO NOTHING, or a DO UPDATE
                # ... WHERE whose condition was false; in both the obj's
                # defaulted fields remain None, matching what the DB would
                # have done).  Anything else is a driver bug.
                if b._on_conflict is not None:
                    return None
                raise RuntimeError(
                    f"INSERT...RETURNING produced no row for "
                    f"{meta.cls.__name__} — driver bug or row not inserted"
                )
            for i, f in enumerate(omitted):
                setattr(b._obj, f.attr_name, row[i])
            return None

        # Final fallthrough: AppKey + no obj, or AppKey + obj + no omitted
        # defaults.  No RETURNING was emitted upstream so no row to read;
        # we just dispatch the INSERT and return None.  Matches the
        # historical pre-DEFAULT-aware contract for AppKey inserts.
        await self._db.execute(sql, params)
        return None

    def _extract_insert_fields(
        self,
        meta: Any,
        kwargs: dict[str, Any],
        params: list[Any],
        defaulted_columns: frozenset[str] = frozenset(),
    ) -> tuple[list[str], list[Any]]:
        """Build the column list for INSERT, skipping DBKey=None fields and
        (when ``defaulted_columns`` is supplied) any non-PK fields whose
        in-memory value is None and whose schema column carries a DEFAULT
        clause.  Returns ``(columns, omitted_default_fields)``; values are
        appended directly to the caller-supplied ``params`` list.

        ``omitted_default_fields`` is the list of FieldMeta objects skipped
        because of a DEFAULT (NOT including the PK; the PK skip is
        unconditional and already handled by the RETURNING-id machinery).
        Callers use it to extend the RETURNING clause and patch the
        populated values back onto the in-memory object.

        Why the schema-side DEFAULT skip lives here rather than at the
        builder layer: PostgreSQL's ``DEFAULT`` clause only fires when the
        column is *absent* from the column list — sending an explicit
        ``NULL`` parameter suppresses the DEFAULT.  Before this fix, every
        non-DBKey-None field was always emitted, so columns like
        ``moved_at TIMESTAMPTZ DEFAULT now()`` always landed as NULL in
        the DB, with the schema default never firing.  Omitting the
        column when (field is None) AND (schema has a DEFAULT) is the
        narrowest change that makes the DEFAULT useful again while
        leaving columns without DEFAULTs unchanged (a NULL there is
        usually intentional — the field documents "this is nullable").
        """
        # Reject unknown kwargs upfront so a typo (.VALUES(nmae="x")) raises
        # immediately rather than silently being dropped by the meta.fields
        # iteration below.  When kwargs is built from an obj (render_insert
        # rebuilds it from the dataclass), this set is always empty.
        known_attrs = {f.attr_name for f in meta.fields}
        unknown = set(kwargs) - known_attrs
        if unknown:
            raise ValueError(
                f"Unknown field(s) for {meta.cls.__name__}: {sorted(unknown)}"
            )
        # Two parallel accumulators grow in lockstep:
        #   columns[i]  → column_name for the i'th emitted slot
        #   params      → in-memory value for that slot (caller-supplied
        #                 list, mutated).
        # The caller derives $N placeholders from len(columns), so columns
        # and params MUST stay aligned; appending to params without
        # appending to columns (or vice versa) would skew the numbering.
        # S24 (2026-05-22): a third ``values`` accumulator was historically
        # returned but never consumed (every caller spelled the unpack as
        # ``columns, _values, omitted = …``).  Removed to keep the
        # contract honest.
        columns: list[str] = []
        omitted_default_fields: list[Any] = []
        # Iterate meta.fields (not kwargs) so column order in the emitted
        # INSERT matches the dataclass declaration order.  This also makes
        # the placeholder indices generated by the caller valid: columns
        # and appended params grow in lockstep.
        for f in meta.fields:
            # A field the caller never named is left out of the INSERT so the
            # schema DEFAULT (or NULL) applies, rather than binding an
            # explicit NULL that suppresses the DEFAULT (#64.2).  Only the
            # VALUES(**kwargs) path can reach this: every other caller builds
            # kwargs from all of meta.fields.  An unnamed AppKey still falls
            # through to the raise below (ADR 0013), as does an explicit None.
            if f.attr_name not in kwargs and f.primary_key is None:
                continue
            val = kwargs.get(f.attr_name)
            # DBKey with None (or unnamed) → omit from INSERT; the DB
            # generates the value.
            if f.primary_key == DBKey and val is None:
                continue
            # AppKey with None → application error; can't proceed.
            # Checking `primary_key is not None` rather than `== AppKey`
            # covers any future non-DBKey PK marker as well.
            if f.primary_key is not None and val is None:
                raise ValueError(
                    f"{meta.cls.__name__}.{f.attr_name} is AppKey but value "
                    f"is None — the application must supply this key"
                )
            # Non-PK field with None AND a schema DEFAULT → omit so the
            # DEFAULT fires.  Caller will add this to RETURNING and patch
            # the populated value back onto the in-memory object so the
            # application's view matches the DB row.  We deliberately
            # only skip when val is None: a caller-supplied non-None
            # value is treated as "the application is overriding the
            # default", which matches the historical contract.
            if (
                f.primary_key is None
                and val is None
                and f.column_name in defaulted_columns
            ):
                omitted_default_fields.append(f)
                continue
            columns.append(f.column_name)
            params.append(val)
        return columns, omitted_default_fields

    # ── CREATE (INSERT, no upsert) ─────────────────────────────────────────

    async def run_create(self, obj: Any) -> Any:
        """INSERT without ON CONFLICT. Returns the object with PK populated.

        Unlike run_insert (used by the INSERT builder), this bypasses the
        builder and works directly with the object.  The key difference
        from save() is that create() never generates ON CONFLICT — if the
        row already exists, the database raises a unique constraint violation.
        """
        # Path duplicates a fair bit of _render_insert intentionally:
        # run_create has no builder to consult (no ON CONFLICT, no bulk,
        # no INSERT…SELECT, no kwargs-only path), so reusing
        # _render_insert would require synthesising a builder shape just
        # to throw most of it away.  The simpler thing is to inline the
        # single-row VALUES path here and keep the two implementations
        # in sync by hand.  Drift risk: if _render_insert's RETURNING
        # logic changes, this code must change too.
        meta = TableProxy(type(obj))._meta
        params: list[Any] = []
        kwargs = {f.attr_name: getattr(obj, f.attr_name) for f in meta.fields}
        # DEFAULT-aware column omission — see _extract_insert_fields and
        # _get_defaulted_columns for the full rationale.  Mirrors the
        # run_insert path: introspect the schema once (cached), omit
        # None-valued fields whose column has a DEFAULT or is an identity, and
        # extend RETURNING to fetch the DB-generated values back onto
        # the in-memory object.
        defaulted = await self._get_defaulted_columns(meta)
        columns, omitted = self._extract_insert_fields(meta, kwargs, params, defaulted)

        col_sql = ", ".join(quote_ident(c) for c in columns)
        val_sql = ", ".join(f"${i + 1}" for i in range(len(columns)))
        if columns:
            sql = f"INSERT INTO {meta.sql_table} ({col_sql}) VALUES ({val_sql})"
        else:
            # Same empty-list rule as _render_insert (#58): every field was
            # omitted, and "() VALUES ()" is a syntax error.
            sql = f"INSERT INTO {meta.sql_table} DEFAULT VALUES"

        # RETURNING shape mirrors run_insert: pk (when DBKey), then
        # omitted-default fields in declaration order.  AppKey + omitted
        # is also possible — when present, RETURNING fetches the defaults
        # but doesn't include the PK (the app supplied it on input).
        returning_cols: list[str] = []
        if meta.pk and meta.pk.primary_key == DBKey:
            returning_cols.append(quote_ident(meta.pk.column_name))
        returning_cols.extend(quote_ident(f.column_name) for f in omitted)

        if returning_cols:
            sql += f" RETURNING {', '.join(returning_cols)}"
            row = await self._db.execute_one(sql, params)
            # See run_insert for the rationale on raising vs. silent None.
            # Both code paths share the same invariant: a DBKey INSERT
            # always produces exactly one RETURNING row.
            if row is None:
                raise RuntimeError(
                    f"INSERT...RETURNING produced no row for "
                    f"{meta.cls.__name__} — driver bug or row not inserted"
                )
            # Row layout: [pk?, *omitted_defaults].  `pos` tracks the
            # offset where omitted-default values begin.  For DBKey:
            # pos=1, row[0] is the PK, row[1..] are the omitted defaults.
            # For AppKey-with-omitted: pos=0, row[0..] are the omitted
            # defaults.  enumerate(start=pos) makes the index `i` line
            # up with the actual row tuple position.
            pos = 0
            if meta.pk and meta.pk.primary_key == DBKey:
                setattr(obj, meta.pk.attr_name, row[0])
                pos = 1
            for i, f in enumerate(omitted, start=pos):
                setattr(obj, f.attr_name, row[i])
        else:
            await self._db.execute(sql, params)

        # Returns the same object (mutated with PK if DBKey), not a copy.
        return obj

    # ── UPDATE ────────────────────────────────────────────────────────────────

    def render_update(self, b: Any) -> tuple[str, list[Any]]:
        # Final emitted clause order: UPDATE table SET ... [FROM ...]
        # WHERE ... [RETURNING ...].  This matches PG's documented
        # syntax and the order in which params are appended below;
        # any reordering would silently corrupt $N numbering.
        if b._table is None:
            raise ValueError("UPDATE requires SET(table, …) before WHERE / await")
        params: list[Any] = []
        meta = b._table._meta
        # WITH renders first so CTE params take the lowest $N (ADR 0017);
        # it lets UPDATE … FROM read from a CTE (#68.2).
        with_prefix = self._render_with_prefix(b._ctes, params)

        if b._obj is not None:
            # Type check: reject if the object's class doesn't match the table.
            if not isinstance(b._obj, meta.cls):
                raise TypeError(
                    f"Expected {meta.cls.__name__}, got {type(b._obj).__name__}"
                )
            # When updating from an object, SET all non-PK fields.
            # The PK is deliberately excluded — it's the identity, not a value
            # to update, and including it in SET would be a no-op at best.
            kwargs = {
                f.attr_name: getattr(b._obj, f.attr_name)
                for f in meta.fields
                if f.primary_key is None
            }
        else:
            kwargs = b._kwargs

        # Reject unknown kwargs upfront so a typo (.SET(T, nmae="x")) raises
        # immediately rather than silently producing an empty SET clause.
        # Object-derived kwargs are always a subset of meta.fields, so this
        # is effectively a no-op on the obj path.
        known_attrs = {f.attr_name for f in meta.fields}
        unknown = set(kwargs) - known_attrs
        if unknown:
            raise ValueError(
                f"Unknown field(s) for {meta.cls.__name__}: {sorted(unknown)}"
            )

        set_clauses: list[str] = []
        # Iterate meta.fields (not kwargs) so the SET clause order follows
        # the dataclass declaration order, producing deterministic SQL
        # regardless of kwargs insertion order.  Each value can be either
        # a literal (becomes a $N parameter) or a SQLRenderable
        # expression like T.count + 1 / cygnet.fn(...)/ OtherTable.col
        # (renders in place — needed for both `count = count + 1` self-
        # referential updates and UPDATE FROM joins where the SET value
        # references another table).  The `len(params)`-based numbering
        # naturally interleaves: a renderable that itself appends params
        # advances the counter for any literal kwargs that follow.
        for f in meta.fields:
            if f.attr_name in kwargs:
                value = kwargs[f.attr_name]
                if hasattr(value, "render_sql"):
                    rhs = value.render_sql(params)
                else:
                    params.append(value)
                    rhs = f"${len(params)}"
                set_clauses.append(f"{quote_ident(f.column_name)} = {rhs}")

        # An empty SET is always a bug — UPDATE(db).SET(T) with no object
        # and no kwargs would emit invalid SQL, and silently no-opping was
        # the dangerous kind of safety rail (typos in field names also
        # landed here pre-validation).  Raising here makes the mistake loud.
        if not set_clauses:
            raise ValueError("UPDATE SET requires at least one field")

        sql = f"{with_prefix}UPDATE {meta.sql_table} SET {', '.join(set_clauses)}"

        # UPDATE … FROM other_tables: PG-specific extension for join-like
        # updates where the SET values reference columns from another
        # table.  Multiple FROM tables are comma-separated; the user's
        # WHERE clause supplies the join condition (this is PG's
        # convention, not a separate JOIN syntax).
        if b._from_tables:
            from_parts: list[str] = []
            for t in b._from_tables:
                tname = t._meta.sql_table
                # Honor aliases the same way SelectBuilder does.
                if getattr(t, "_alias", None):
                    tname += f" AS {t._alias}"
                from_parts.append(tname)
            sql += f" FROM {', '.join(from_parts)}"

        # WHERE is mandatory for UPDATE (safety rail).
        # SET params are numbered before WHERE params, so $N numbering
        # continues correctly across the SET and WHERE clauses.
        checked = self._check_predicates(b._predicates, "UPDATE")
        if checked:
            where = self._render_where(checked, params)
            sql += f" WHERE {where}"

        # RETURNING runs last so its column-list params (rare, but possible
        # via cygnet.op() / cygnet.lit() expressions) are numbered after
        # SET and WHERE.
        if b._returning is not None:
            ret_cols = ", ".join(c.render_sql(params) for c in b._returning)
            sql += f" RETURNING {ret_cols}"

        return sql, params

    async def run_update(self, b: Any) -> Any:
        # render_update either returns a real SQL string or raises; there is
        # no longer a silent-no-op short-circuit.  See the empty-SET branch
        # in render_update for why.  Without RETURNING the awaited result is
        # None (matching the historical signature); with RETURNING it's the
        # list of affected rows as tuples.
        sql, params = self.render_update(b)
        if b._returning is not None:
            return await self._db.execute(sql, params)
        await self._db.execute(sql, params)
        return None

    # ── DELETE ────────────────────────────────────────────────────────────────

    def render_delete(self, b: Any) -> tuple[str, list[Any]]:
        if b._table is None:
            raise ValueError("DELETE requires FROM(table) before WHERE / await")
        params: list[Any] = []
        meta = b._table._meta
        # WHERE is mandatory for DELETE (safety rail).
        checked = self._check_predicates(b._predicates, "DELETE")
        # Same ordering rule as render_update: WITH params come first.
        sql = self._render_with_prefix(b._ctes, params)
        sql += f"DELETE FROM {meta.sql_table}"
        # USING other_tables: PG-specific extension.  Emitted between
        # FROM and WHERE; the join condition lives in WHERE itself.
        if b._using_tables:
            using_parts: list[str] = []
            for t in b._using_tables:
                tname = t._meta.sql_table
                if getattr(t, "_alias", None):
                    tname += f" AS {t._alias}"
                using_parts.append(tname)
            sql += f" USING {', '.join(using_parts)}"
        if checked:
            where = self._render_where(checked, params)
            sql += f" WHERE {where}"
        if b._returning is not None:
            ret_cols = ", ".join(c.render_sql(params) for c in b._returning)
            sql += f" RETURNING {ret_cols}"
        return sql, params

    async def run_delete(self, b: Any) -> Any:
        # See run_update: None when no RETURNING, list of tuples when set.
        sql, params = self.render_delete(b)
        if b._returning is not None:
            return await self._db.execute(sql, params)
        await self._db.execute(sql, params)
        return None

    # ── SAVE (upsert) ─────────────────────────────────────────────────────────

    async def run_save(self, obj: Any) -> None:
        """Upsert: INSERT ... ON CONFLICT (pk) DO UPDATE SET ...

        Behaviour depends on PK type and value:
          - DBKey + None   → plain INSERT with RETURNING (new row);
            delegates to run_insert.
          - DBKey + value  → INSERT ... ON CONFLICT DO UPDATE (upsert).
          - AppKey + None  → ValueError (app must supply the key).
          - AppKey + value → INSERT ... ON CONFLICT DO UPDATE (upsert).

        The upsert path is DEFAULT-aware in the same way run_insert and
        run_create are: a None-valued column whose schema entry carries
        a DEFAULT is omitted from BOTH the INSERT column list AND the
        DO UPDATE SET clauses, then refreshed via RETURNING.
        Consequences:
          - New row (no conflict): the schema DEFAULT fires; the obj's
            field is patched with the populated value.
          - Existing row (conflict): the DEFAULTed column is not touched
            by the UPDATE (preserving the existing value), and RETURNING
            still refreshes the obj to match the DB row.  So save() cannot
            write NULL to a DEFAULTed column; use UPDATE for that (ADR 0037).
            Columns that were sent are not re-read.
        RETURNING is omitted entirely when nothing is DEFAULT-omitted —
        the SQL shape then matches the historical contract (no
        execute_one, no obj mutation), so adapters that don't implement
        ``column_defaults`` (FakeDB and any custom adapter that opts
        out) see no behaviour change.
        """
        meta = TableProxy(type(obj))._meta

        # Unreachable via TableProxy: TableMeta enforces exactly one PK at
        # introspection, so building the proxy above already raised.
        if meta.pk is None:  # pragma: no cover
            raise TypeError(
                f"{type(obj).__name__} has no primary key — "
                f"cannot use save(), use INSERT or UPDATE directly"
            )

        pk_val = getattr(obj, meta.pk.attr_name)

        # DBKey with no value → first insert, delegate to the INSERT path
        # which handles RETURNING and in-place PK mutation.  run_insert
        # is already DEFAULT-aware (commit a2156bf), so this branch
        # naturally fires schema DEFAULTs.
        if meta.pk.primary_key == DBKey and pk_val is None:
            from .builders import InsertBuilder

            b = InsertBuilder(self._db)
            b._table = TableProxy(type(obj))
            b._obj = obj
            await self.run_insert(b)
            return

        if pk_val is None:
            raise ValueError(
                f"{type(obj).__name__}.{meta.pk.attr_name} is AppKey but value is None"
            )

        # Upsert path with DEFAULT-aware column omission.  Reuses
        # _extract_insert_fields with the same defaulted-columns set an
        # ordinary INSERT would use.  The DBKey-None / AppKey-None
        # branches inside that helper are unreachable here because the
        # PK is known to be non-None at this point (we just checked).
        params: list[Any] = []
        kwargs = {f.attr_name: getattr(obj, f.attr_name) for f in meta.fields}
        defaulted = await self._get_defaulted_columns(meta)
        columns, omitted = self._extract_insert_fields(meta, kwargs, params, defaulted)

        placeholders = [f"${i + 1}" for i in range(len(columns))]

        # EXCLUDED.col is PG's name for "the row that would have been
        # inserted".  SET clauses cover only non-PK columns that ALSO
        # made it into the INSERT column list — DEFAULT-omitted columns
        # must NOT be touched on conflict (otherwise the existing row's
        # DEFAULT value would be clobbered to whatever EXCLUDED reads
        # for the omitted slot, which defeats the omission).
        # Compare raw names, render quoted ones.
        pk_sql = quote_ident(meta.pk.column_name)
        set_clauses = [
            f"{q} = EXCLUDED.{q}"
            for q in (quote_ident(cn) for cn in columns if cn != meta.pk.column_name)
        ]
        if not set_clauses:
            # Pure-PK model or every non-PK field was DEFAULT-omitted.
            # PG requires at least one SET clause; assigning the PK to
            # its EXCLUDED value is a syntactically valid no-op.
            set_clauses = [f"{pk_sql} = EXCLUDED.{pk_sql}"]

        sql = (
            f"INSERT INTO {meta.sql_table} "
            f"({', '.join(quote_ident(c) for c in columns)}) "
            f"VALUES ({', '.join(placeholders)}) "
            f"ON CONFLICT ({pk_sql}) DO UPDATE SET "
            f"{', '.join(set_clauses)}"
        )

        if omitted:
            # RETURNING includes the PK (always known, idempotent to re-set)
            # plus each DEFAULT-omitted column.  execute_one because
            # PG always produces exactly one row from
            # ON CONFLICT DO UPDATE … RETURNING — whether the row was
            # newly inserted or updated.  None would indicate a driver
            # bug.
            returning_cols = [pk_sql] + [quote_ident(f.column_name) for f in omitted]
            sql += f" RETURNING {', '.join(returning_cols)}"
            row = await self._db.execute_one(sql, params)
            if row is None:
                raise RuntimeError(
                    f"UPSERT…RETURNING produced no row for "
                    f"{meta.cls.__name__} — driver bug?"
                )
            setattr(obj, meta.pk.attr_name, row[0])
            for i, f in enumerate(omitted, start=1):
                setattr(obj, f.attr_name, row[i])
        else:
            # Nothing DEFAULT-omitted → historical execute-without-RETURNING
            # contract.  Lets FakeDB (and any adapter that doesn't
            # implement column_defaults) see no behaviour change.
            await self._db.execute(sql, params)

    # ── Utilities ─────────────────────────────────────────────────────────────

    def _row_to_obj(self, meta: Any, row: Any) -> Any:
        """Map a database row (tuple) to a dataclass instance.

        Relies on positional correspondence: the Nth element of the row
        maps to the Nth field in meta.fields.  This works because
        _render_select emits explicit column names in meta.fields order,
        so the result columns always align with the dataclass fields
        regardless of the physical column order (attnum) in PostgreSQL.

        Construction is delegated to ``meta.row_builder`` (chosen once at
        introspection).  A row whose length differs from ``meta.fields`` raises
        when the builder is called — ``TypeError`` for positional-eligible
        models (``cls(*row)``), ``ValueError`` for the kwargs fallback
        (``strict=True``); both originate in ``meta._make_row_builder``.  The
        implicit-column SELECTs the executor emits guarantee
        ``len(row) == len(meta.fields)``, so this only surfaces on a
        misbehaving adapter.  For a CTE / Lateral / RecursiveCTE source the
        builder is the namedtuple constructor from cte.py (#68.1).
        """
        # Every row produces a NEW dataclass instance — no caching, no
        # identity map, no de-duplication.  Two SELECTs that return the
        # same DB row produce two distinct Python objects.  This is a
        # deliberate simplification compared to richer ORMs (no session,
        # no unit-of-work) and is the reason "stale instance" hazards
        # don't exist in Cygnet.
        return meta.row_builder(row)
