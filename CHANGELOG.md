# Cygnet Change Log

## Unreleased

## New Features:

* `cygnet.row(*items)` — SQL row-value constructors. `cygnet.row(T.a, T.b) == (1, "x")` renders `(t.a, t.b) = ($1, $2)`; rows compare against tuples, lists, or other rows with `=`, `!=`, and the ordering operators. Row ordering is lexicographic, which makes `cygnet.row(T.a, T.b) > (last_a, last_b)` the correct keyset-pagination predicate over a multi-column sort. A `None` *inside* the compared value is refused on all six operators, matching `cygnet.in_`: nothing compares equal to NULL, so `(a, b) = ($1, $2)` with a NULL bound is NULL rather than a match for exactly the row you wanted. The ordering operators and `!=` are included because they're subtler rather than safer — a row comparison stops at the first decisive pair, so `(3,'x') > (2,NULL)` is true and `(1,'x') > (2,NULL)` is false, and a rule that holds only when the data decides early isn't one to rely on. (A whole-operand `None` — `row(a, b) == None` — still takes the usual `IS NULL` rewrite.)
* `cygnet.in_(left, values)` — membership against an explicit value list. With a row-value left operand it emits `(t.a, t.b) IN (($1, $2), ($3, $4))`, the shape a composite key needs for a batched lookup; with a scalar left operand it emits a plain `IN` list. Deliberately strict about its value list, because each rejected shape would otherwise yield a silently wrong query: it refuses an empty sequence, a bare string, a set/dict/generator (no dependable order — a dict would bind its *keys*), any value whose arity doesn't match the row, and any value containing `None` (`IN` compares with `=`, so `(a, b) IN ((NULL, 'z'))` matches zero rows even when that row exists). It also enforces PostgreSQL's hard 65535-bound-parameter wire-protocol ceiling, raising `ValueError` that names the actual parameter count and, depending on whether the left operand is a row or a scalar, points at chunking or `cygnet.arrays.any` as the way out. That check is a lower bound rather than a guarantee, in three ways: the rest of the statement shares the same budget; asyncpg caps a statement at 32767 arguments, halving the ceiling under Cygnet's asyncpg adapter; and a *row*-valued `IN` list is parsed into a nested `OR` one level deep per element, exhausting `max_stack_depth` in the low thousands (PG 16.13 at the default 2 MB: 7000 pairs parse, 10000 fail). Chunk composite-key batches at a few thousand rows. For a single column, `T.id == cygnet.arrays.any([...])` remains preferable (constant SQL text, no list-length limit); for `IN (SELECT …)` use `cygnet.op(col, "IN", subquery)`.

## Bug Fixes:

* Nested SQL operators now preserve the Python expression tree. For example, `(T.a + 1) * 2` previously multiplied only the bound values, returning 5 instead of 8 for `a = 3`. This also fixes grouping in comparisons, JSONB operations and null checks (#55).

* A foreign key is no longer rejected for pointing at a nullable primary key. `Annotated[int | None, cygnet.DBKey]` is the precise annotation for a database-assigned key — the attribute genuinely is `None` between construction and `INSERT`, which is what lets `INSERT` omit the column — but the FK type check unwrapped `Optional` only on the referencing side, so an `int` foreign key targeting an `int | None` key compared unequal and was reported as a type mismatch. Both sides are now unwrapped; a genuine mismatch such as `str | None` against `int | None` still raises, since it is the base types that are compared.
* Foreign-key type errors are no longer replaced by `AttributeError`. Formatting the mismatch message called `.__name__` on the annotated type, which `types.UnionType` does not have, so any mismatch involving a union on either side raised `AttributeError` naming neither the model nor the field, exactly where the diagnostic was needed. Both messages now render types union-safely, and parameterised generics keep their parameters (`list[str]`, not `list`).
* A `ForeignKey()` target that is not a class — `ForeignKey(int | None)`, `ForeignKey(42)` — now raises `TypeError: Model.field: foreign key target int | None is not a dataclass` instead of an `AttributeError` from reading `__name__` off the target. The target is rejected before `TableMeta` is built for it, so a failed model leaves no entry in the metadata cache for either the model or the bad target.
* A string `ForeignKey()` target such as `ForeignKey("Parent")` now raises a `TypeError` saying string targets are not supported, instead of the misleading `foreign key target Parent is not a dataclass`. String targets were never resolved — `get_type_hints` does not evaluate strings nested inside `Annotated` metadata. Pass the class itself; for a forward or self reference, add `from __future__ import annotations` and write the class name unquoted.
* `python -m cygnet.stubs` no longer emits invalid Python for a column whose type is an `enum.Enum`, `abc.ABC` or `Protocol` subclass. Classes with a custom metaclass failed the `type(t) is type` test and fell through to `str()`, so an enum-typed column generated `ColumnProxy[<enum 'Status'>]`, a `SyntaxError` in the pasted block. Classes now render by qualified name (`Status`, `Outer.Inner`); unions and parameterised generics are unchanged. The class must still be importable in the module the snippet is pasted into. The same fix makes foreign-key error messages name such a class (`Status`) instead of `<enum 'Status'>`.
* A failed `cygnet.Table(X)` no longer leaves an unusable proxy behind. The proxy was cached before its metadata was built and was not evicted when that build raised, so for as long as the exception was held — inside the `except` block, under `pytest.raises(...) as exc`, or in an interactive session — a second `cygnet.Table(X)` returned the half-built proxy instead of raising, and the failure surfaced later as an `AttributeError` on `_meta`, far from the model that caused it. The entry is now evicted on failure, so every call raises the original error.
* A target that is not a class — `cygnet.Table(42)`, `TableMeta(int | None)`, a dataclass instance — now raises `TypeError: 42 is not a dataclass — …` instead of an `AttributeError` from reading `__name__` off the target, and leaves no entry in the metadata cache.
* `python -m cygnet.stubs` now names a model class by its qualified name, as it already did for column types. A model nested in another class was emitted as `TableProxy[Nested]` and `cygnet.Table(Nested)`, which do not resolve in the pasted module; both now read `Outer.Nested`.

## Release 1.2, 2026-06-29: "Taking to water"

## New Features:

* `cygnet.follow_many(db, objs, fk_column)` — batched foreign-key navigation. Resolves the FK target for a whole collection in a single `WHERE pk = ANY($1)` round-trip instead of one query per object (the classic N+1), returning the targets aligned to the inputs (`None` for a NULL FK or a missing row).
* Faster bulk INSERT: the row-invariant column derivation is hoisted out of the per-row render loop, cutting `_render_bulk_insert` to ~500 ns/row (~1.64× faster bulk-INSERT rendering for a 100-row batch). Output is byte-identical.

## Release 1.1, 2026-06-23: "Drying out"

## New Features:

* Native asyncpg adapter (`AsyncpgDB`), available via the new `[asyncpg]` optional extra.
* Faster SELECT hydration: row-to-object construction is now positional and chosen once per table.

## Bug Fixes:

* `ClassVar`, `InitVar`, and `KW_ONLY`-sentinel attributes are no longer mistaken for table columns.

## Release 1.0, 2026-06-21: "Newly hatched"

Initial release.
