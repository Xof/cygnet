# Architecture

Cygnet is a small, async, **PostgreSQL-only** ORM that maps plain dataclasses to
tables and keeps SQL visible. The one fact to hold first: there is no query DSL
behind which SQL hides — every query verb builds an AST of **`SQLRenderable`**
nodes that render, in a single left-to-right pass over one shared params list, to
parameterised PG SQL (`$1, $2, …`). Almost everything else falls out of that.

For *why* any of this is shaped the way it is, see [THEORY.md](THEORY.md). For
install/build/test/usage, see [README.md](README.md). Open issues are tracked in the
project's [GitHub issues](https://github.com/Xof/cygnet/issues).

## Component map

Authoritative module enumeration. Dependency direction is strictly downward at
module load: `__init__` → `builders` → `executor` →
`proxy`/`cte`/`predicate`/`expression` → `meta` → `annotations`, with no cycles; `ident` is a leaf (no intra-package imports) used by `annotations`, `meta`, `proxy`, `builders` and `executor`.
Would-be cycles are broken by *deferred* (in-function) imports instead of
module-load ones — notably `executor.run_save` → `builders` (the save→builder
edge) and `predicate.__invert__` → `expression.PrefixOp` (the reverse of
`expression`'s module-load import of `Predicate`, needed only for `~`).

| Module | Responsibility | Key symbols |
|---|---|---|
| `__init__.py` | Public API surface (`__all__` is the contract; re-exports `TableProxy`/`ColumnProxy`/builders/`Literal` for annotations); query-verb factories | `Table`, `SELECT`/`INSERT`/`UPDATE`/`DELETE`/`TRUNCATE`, `get`/`save`/`create`/`follow`/`follow_many`, `lit`/`op`/`ops`/`exists`/`row`/`in_`, `transaction`, `cte`/`recursive_cte`/`lateral` |
| `annotations.py` | Passive metadata markers, introspected by `meta` | `DBKey`, `AppKey`, `Column`, `ForeignKey`, `@table` |
| `ident.py` | SQL identifier quoting, applied at render time only (ADR [0039](docs/adr/0039-identifier-quoting-follows-pg-quote-ident-at-render-time.md)) | `quote_ident`, `quote_table_name` (splits on `.`), `check_not_prequoted` |
| `meta.py` | Dataclass → `TableMeta`/`FieldMeta` introspection; picks the per-class `row_builder` (positional vs kwargs) | `TableMeta` (WeakValueDict-cached per class; `.fields` excludes ClassVar/InitVar/KW_ONLY; `.row_builder`) |
| `proxy.py` | Attribute access → predicate AST | `TableProxy[T]`, `ColumnProxy[FT]` (per-class singletons; `.AS()` bypasses cache) |
| `predicate.py` | Comparison/predicate AST + the operator-overload menu | `Predicate`, `Literal`, `_All`, **`_InfixOps`** mixin |
| `expression.py` | `SQLRenderable` + `DBAdapter` protocols + expression nodes | `SQLRenderable`, **`DBAdapter`** (`@runtime_checkable`), `op`/`ops`, `PrefixOp`/`SuffixOp`, `FunctionCall`, `WindowExpression`, `_Exists`, `exists`/`not_exists`, `RowValue`, `row`/`in_` |
| `builders.py` | Fluent, awaitable query builders | `SelectBuilder`, `InsertBuilder`, `UpdateBuilder`, `DeleteBuilder`, `_LockClause` |
| `executor.py` | Render + execute each verb; row→object mapping | `render_*`/`run_*` per verb, hydration |
| `cte.py` | WITH-clause / lateral sources that duck-type `TableProxy` | `CTE`, `RecursiveCTE`, `Lateral` |
| `functions.py` | Curated PG function wrappers | `count`, `sum`, `coalesce`, `row_number`, `lag`/`lead`, … + `fn(name)` escape hatch |
| `jsonb.py` / `arrays.py` / `fts.py` | Operator/function helpers for JSONB, arrays, full-text | `->`/`->>`/`@>`, `&&`/`ANY`/`ALL`, `to_tsvector`/`@@`/`ts_rank` |
| `psycopg_db.py` | Reference psycopg3 adapter | `PsycopgDB` (imports psycopg ≥ 3.2; native `$N` via `AsyncRawCursor`, no translation; needs an `autocommit=True` connection; gated behind `[psycopg]` extra) |
| `asyncpg_db.py` | Reference asyncpg adapter | `AsyncpgDB` (imports asyncpg; native `$N`, no translation; gated behind `[asyncpg]` extra; first cut — no `stream`/`column_defaults`) |
| `stubs.py` | `python -m cygnet.stubs` codegen for IDE autocomplete | — |
| `py.typed` | PEP 561 typed-library marker | — |

Tests: `tests/` unit suite against `tests/conftest.py:FakeDB` (no DB; CI matrix
Python 3.12–3.14); `tests/integration/` real-PG round-trips (CI matrix PG 14–18 on
3.12, plus PG 18 on 3.14); `bench/` advisory pytest-benchmark + cross-ORM comparison.
`pyproject.toml`'s pytest `filterwarnings` makes `ResourceWarning` and
`PytestUnraisableExceptionWarning` errors in every run, `bench/` included: a test or
fixture that leaks an event loop, socket or connection fails, possibly in whichever test
the GC happens to run during (ADR [0041](docs/adr/0041-resource-and-unraisable-exception-warnings-are-test-errors.md)).
CI coverage is combined across all unit and integration legs by the `coverage` job
(report-only, job summary; no Codecov) — `psycopg_db.py` is covered only by
integration, so a unit-only run shows it at 0%. `.python-version` pins local runs to 3.12, the
floor, so lazy annotations on 3.14 cannot hide a 3.12 break.

**CI is dispatch-only.** `.github/workflows/ci.yml` has no `push`/`pull_request`
trigger — only `workflow_dispatch` plus a weekly cron that runs just the dependency
audit. Run the full pipeline by hand after a block of work lands
(`gh workflow run ci.yml --ref main`) or on a branch before merging
(`--ref my-branch`; non-`main` refs also get a bench diff against main's last
artifact). PRs therefore carry **no status checks** and nothing gates a merge
automatically: `just check` (fmt-check + lint + typecheck + unit tests) is the
pre-push gate, and integration tests (need PostgreSQL) run only on dispatch or via
`just test-all`.

## Invariants

Load-bearing rules. THEORY.md §"Invariants, and why they hold" supplies the *why*;
this is the enumeration.

- **`UPDATE` and `DELETE` must call `.WHERE()`.** Breaks: raises `ValueError` at render *and* `.sql()` time. Opt out of the rail with `WHERE(cygnet.all)`; mixing `cygnet.all` with a real predicate also raises.
- **`ColumnProxy.__eq__` (and `__ne__`/`__lt__`/arithmetic) return a `Predicate`, not a `bool`; `__hash__` is `None`.** Breaks: a proxy comparison used in a boolean/`if` context is always truthy (it's an AST node) — a silent logic bug, not an error. Proxies are unhashable on purpose (can't go in a set/dict key).
- **One shared `params: list` threads through the whole render, numbered monotonically in document order (`$N = len(params)` after append).** Breaks: every renderable must append in left-to-right textual order; any out-of-order or two-pass rendering corrupts `$N` numbering (the server binds parameters by that number).
- **Anything in a WHERE/SELECT-list/ORDER BY/HAVING/SET-RHS position must implement `render_sql(self, params) -> str`.** Breaks: non-renderables don't compose; this protocol is the only contract the executor relies on.
- **`TableProxy`/`TableMeta` are per-class singletons (WeakValueDictionary); code compares them by identity (`b._table is X`).** Breaks: a non-singleton proxy fails identity checks in the executor. `.AS(alias)` deliberately returns a *fresh* proxy (self-joins need two); the canonical `Table(cls)` stays singleton.
- **Every *ready* entry in `_cache` (`TableMeta`) and `_proxy_cache` (`TableProxy`) is fully built; a not-ready entry is visible only to the thread building it.** Both `__new__`s build under `meta._BUILD_LOCK` (one module-level `RLock` shared by both caches; reentrant because FK validation re-enters `TableMeta` and `TableProxy` calls `TableMeta`). They publish the instance *before* `_build` runs (so a self/mutual FK finds it), set `_ready = True` as the last step, and evict the entry on any `BaseException` before re-raising. The lock-free fast path returns only `_ready` entries; under the lock, a not-ready entry is returned only because it is this thread's own in-progress build. `__init__` is a no-op on both. Breaks: work added outside `_build` (or after `_ready` is set) is visible half-done to other threads; a failed build left cached would be handed out as an in-progress one. **Thread-safety contract:** concurrent first use of a model (`Table`, `get`, `create`, `save` from several threads, or free-threaded Python) returns one fully built proxy/meta; nothing else in Cygnet is promised thread-safe (adapters remain per-task, see below). `os.register_at_fork` holds the lock across `fork()`, so a child forked mid-build never inherits a held lock or a half-built entry.
- **A `ForeignKey` target must be a dataclass class — not a string, not a non-class — checked in `TableMeta._validate_foreign_keys` *before* `TableMeta(target)` is called.** `TableMeta` itself also rejects a non-class/non-dataclass target (`TypeError`, entry evicted), so this is not what prevents a leaked cache entry; the call-site check exists because it names the model and field, and keeps the bad target out of `_cache` entirely. A string target (`ForeignKey("Parent")`) gets its own `TypeError`: `get_type_hints` does not evaluate strings nested in `Annotated` metadata, so it is unsupported on every Python version. Forward/self references work by making the *annotation* lazy (`from __future__ import annotations` on 3.12/3.13; default on 3.14), with the class name unquoted inside `ForeignKey(...)`.
- **A model's field names must not collide with `TableProxy`'s own attributes** (`_meta`, `_alias`, anything defined on the class such as `_sql_name`, `_ready`, `AS`). Breaks: `Table(cls)` raises `ValueError` naming the model and field; the column-proxy stamping would otherwise overwrite proxy state or shadow a method. `@cygnet.table(...)` is read from the class's own `__dict__`, so it is not inherited: an undecorated subclass gets its own default name.
- **Column and table names are stored raw and quoted only when rendered, through `ident.quote_ident` / `quote_table_name`.** `FieldMeta.column_name` and `TableMeta.table_name` stay unquoted because they are compared with `pg_attribute.attname`, user-supplied column lists and the bulk shape check; `TableMeta.sql_table` is the quoted form. Breaks: interpolating a raw name into SQL, or storing a quoted one, yields a syntax error or a case-folded wrong object. Names already wrapped in double quotes are rejected at definition time, not re-quoted.
- **Exactly one `DBKey` or `AppKey` field per model.** Breaks: `TableMeta._introspect_fields` raises; composite PKs are unsupported by design (a recorded deferral: ADR [0032](docs/adr/0032-trade-offs-explicitly-deferred.md) item 2).
- **`DBKey` + `frozen=True` is rejected at introspection time.** Breaks: post-INSERT the executor `setattr`s the generated PK; a frozen instance would raise `FrozenInstanceError` deep in insert — caught early so the error names the model.
- **`AppKey` + `None` at INSERT raises; empty `UPDATE … SET` raises; unknown `SET`/INSERT/`DO UPDATE` kwargs raise.** Breaks: these are anti-silent-no-op rails — a typo'd field name must fail loudly, not emit a no-op.
- **Row hydration is positional by column order: the Nth element of a result row maps to the Nth `meta.fields` entry.** Declaration order = SELECT-emission order = positional `__init__` order, which is what lets `meta.row_builder` construct via `cls(*row)`. Breaks: reordering a model's fields relative to the emitted column order silently mis-hydrates (right type, wrong attribute — no error). Models whose constructor isn't positionally bindable (`kw_only`, `field(init=False)`) are detected once per class and fall back to kwargs construction, which passes the init=True columns to the constructor and then `object.__setattr__`s the init=False ones (after `__post_init__`, so the stored value wins; works on frozen/slots). An `InitVar` without a default is rejected at introspection (no column can supply it). `.fields` excluding ClassVar/InitVar/KW_ONLY is what keeps the alignment honest.
- **The `db` object satisfies the `@runtime_checkable DBAdapter` Protocol (`expression.py`): required `execute`, `execute_one`, `_in_transaction: bool`, `_transaction_task`; optional (probed by `hasattr`, *not* in the Protocol) `stream` and `column_defaults`. It is per-task.** Breaks: `_in_transaction`/`_transaction_task` are per-`db`-instance, not task-local; sharing one connection across `asyncio` tasks corrupts SAVEPOINT nesting and the task-locality guard. A missing optional method silently disables its feature (no `stream` → `SelectBuilder.stream()` raises; no `column_defaults` → object-based INSERTs emit every field except a `None` `DBKey`, including explicit NULLs; `VALUES(**kwargs)` emits only the named fields).
- **Core never imports a driver; each reference adapter imports exactly its own driver (`psycopg_db.py`→psycopg, `asyncpg_db.py`→asyncpg), both behind optional extras.** Breaks: pulling a driver into core contradicts the bring-your-own-adapter design and the driver-free core install.

## Landmines

Non-obvious things a cold worker gets wrong. Each prevents a specific wrong action.

- **`cygnet.lit(sql)` is raw and trusted.** No parameter substitution happens inside `lit()` — it is a SQL-injection surface; never build it from untrusted input. Both reference adapters send `$N` to the server unchanged, so a `$1` or `%` inside a literal is left alone; a custom adapter that rewrites placeholders would see `lit()` text too. The same goes for rendered identifiers, whose text may contain `%` or `$N` (`Column("pct%")` and `Column("cost$1")` render as `"pct%"` and `"cost$1"`): such an adapter must not touch them.
- **Awaiting a builder twice re-renders and re-executes it.** Builders hold no rendered SQL/params between calls — intentional, so `.sql()`-then-`await` is safe, but a reused builder is a fresh query each time.
- **`save()`'s upsert branch re-reads only DEFAULT-omitted columns, and cannot write NULL to a `DEFAULT`ed column.** A `None` field whose column has a schema `DEFAULT` is left out of both the `INSERT` column list and `DO UPDATE SET` (an existing row keeps its value) and is read back via `RETURNING`; with nothing omitted there is no `RETURNING`. Columns that *were* sent are not re-read, so triggers / generated columns / update-time logic can leave the object stale. Use `UPDATE` to write a literal NULL. Breaks: carrying the object's `None` into `SET` would make a `save()` of a partly built `AppKey` object NULL out existing rows (or fail on `NOT NULL DEFAULT`). ADR [0037](docs/adr/0037-save-upsert-leaves-defaulted-columns-alone-when-none.md).
- **Bulk INSERT's per-row loop replicates `_extract_insert_fields` inline for speed.** `_render_bulk_insert` replays `_extract_insert_fields`' field-order classification inline for every row (a precomputed `(attr, column, is_dbkey, is_pk, is_defaulted)` plan + `getattr`); row 0's column list fixes the shape the other rows must match. It does **not** call `_extract_insert_fields` per row (that per-row call was the codebase's single largest CPU cost; ADR `PF1`). One deliberate difference: a `None` in a DEFAULT-bearing column renders the `DEFAULT` keyword for that cell, because one column list must serve every row, where single-row INSERT drops the column (ADR [0038](docs/adr/0038-insert-never-binds-null-where-postgresql-could-apply-a-default.md)). Breaks: changing the single-row classification in `_extract_insert_fields` without mirroring it in the bulk loop silently diverges bulk INSERT from single-row INSERT. Keep the same omit/raise rules, and an `AppKey`-None must still short-circuit (raise) *before* a cross-row shape mismatch is reported; `tests/test_bulk_insert_shape.py` and `tests/test_insert_defaults.py` are the guards.
- **`GROUP_BY` requires explicit columns: `SELECT(db, col1, …)`.** Bare `SELECT(db)` + `GROUP_BY` raises `ValueError`.
- **Window-frame strings are interpolated verbatim** (e.g. `ROWS BETWEEN …`) — trusted, not parameterised. Another injection surface.
- **`CTE`/`RecursiveCTE`/`Lateral` duck-type `TableProxy`** by stamping `ColumnProxy` attrs on themselves; the surface they share with `TableProxy` is the `TableSourceProtocol` in `expression.py` (mypy-checked only: the Protocol is structural, not `runtime_checkable`). Treat `_sql_name`/`_meta`/`_alias`/`_meta.row_builder` as the surface the executor reads. Column names are inferred from the Python `attr_name` and always rendered as the `name(c1, …) AS` alias list; they are validated at construction (identifier, no leading underscore, no clash with the object's own attributes, `anchor`/`step` reserved on `RecursiveCTE`). `WITH()` takes only CTE/RecursiveCTE (SELECT, UPDATE, DELETE); a `Lateral` is valid only in `JOIN`/`JOIN_LATERAL`, never FROM/USING/WITH. ADR [0023](docs/adr/0023-co1-cte-recursivecte-lateral-duck-type-a-tableproxy.md).
- **Some names are still emitted unquoted:** CTE/Lateral names, `.AS()` aliases (verbatim; FOLLOW quotes its own generated alias) and `ON CONSTRAINT` names. A name needing quotes there must be passed pre-quoted, or avoided (ADR 0039).
- **`PsycopgDB` makes transaction-safety moves a custom adapter does not get for free.** `stream()` inside a transaction runs under its own savepoint, rolled back when an early exit, task cancellation or `KeyboardInterrupt` (any non-`psycopg.Error`) left the transaction aborted; a SQL error from the stream still aborts it. A `COMMIT` that PG answers with `ROLLBACK` raises `InFailedSqlTransaction` instead of silently dropping the writes. Not in the `DBAdapter` contract; ADR [0016](docs/adr/0016-p1-n-placeholders-libpq-native-not-s.md) addenda.
- **An open `PsycopgDB.stream()` holds the connection.** Open streams are tracked per psycopg connection (module-level `WeakKeyDictionary` in `psycopg_db.py`), not per `PsycopgDB`, so every wrapper over the same connection waits on them. Every other statement through any such adapter (`COMMIT` included) first waits up to `stream_wait_timeout` (default 5 s, `None` = forever) for open streams to close, then raises `RuntimeError`. The open-stream count drops *before* the stream's savepoint cleanup runs, so that cleanup's own `execute()` does not wait on itself; keep that order. The wait is what makes a bare `break`'s GC-driven cleanup run before the caller's next statement; statements sent on the connection outside the adapter do not wait. `PsycopgDB.aclose_streams()` closes every open stream on the connection (savepoint cleanup included); psycopg's connection `async with` commits/rolls back on exit under the same lock, so it hangs if a stream is still held. Landmines: `PsycopgDB(conn)` needs a weakref-able, hashable connection (a `SimpleNamespace` mock raises `TypeError`); `aclose_streams()` cannot close a stream another task is currently iterating (`aclose()` on a running async generator raises); `stream()` is a plain method returning the generator, not an `async def`. ADR [0040](docs/adr/0040-psycopgdb-waits-with-a-timeout-for-an-open-stream.md).
- **`_Exists` is dedicated, not `PrefixOp("EXISTS", …)`** — because `SelectBuilder.render_sql` already wraps itself in parens, reusing `PrefixOp` would emit `EXISTS ((SELECT …))`. `~exists(b)` toggles `EXISTS ↔ NOT EXISTS` rather than wrapping in `NOT (…)`.
- **`AsyncpgDB` is a first cut: no `stream`, no `column_defaults`.** Without `column_defaults`, a `None`-valued *non-PK* field of an object (`VALUES(obj)`, `create`, `save`, `BULK_VALUES`) whose column carries a schema `DEFAULT` is inserted as an explicit NULL — the DEFAULT does not fire (a `NOT NULL DEFAULT` column then raises); a SERIAL/`DBKey` PK is unaffected (omitted unconditionally, read back via `RETURNING`). It uses **Approach A**: convert each asyncpg `Record`→`tuple` at the adapter boundary so hydration stays on the positional fast path. That per-row conversion is a fixed tax — the cost Approach B would remove if multi-row reads ever show it; the current benchmarks show the drivers level on the 1000-row JOIN (THEORY covers the Approach-A tradeoff).

## Flow

`cygnet.SELECT(db, …)` returns a `SelectBuilder`; fluent methods (`FROM`, `WHERE`,
`JOIN`, `ORDER_BY`, …) mutate it and return `self`. The terminal action is
`await builder` → `__await__` → `_execute()` → `Executor.render_<verb>(b, params)`
(single pass, document order) → `db.execute(sql, params)` → row tuples →
`Executor` maps rows back to dataclass instances via `meta.row_builder`
(positional `cls(*row)` fast path, kwargs fallback; single-source) or
`(left, right, …)` tuples (multi-source JOIN; `None` on a side signals an
outer-join miss). `.sql()` renders without executing; `.stream()` async-iterates
rows as they arrive (psycopg single-row mode) instead of buffering. A `SelectBuilder` is itself a
`SQLRenderable`, so it drops into any expression position as a subquery with no
wrapper.

## Where to change X

- **Add a curated PG function** → `functions.py` (or reach `fn("name")` at call site).
- **Add a JSONB / array / FTS operator** → `jsonb.py` / `arrays.py` / `fts.py`.
- **Add or alter a SQL verb / clause** → fluent method in `builders.py` + render branch in `executor.py`.
- **Change row→object hydration** → construction strategy in `meta.py` (`_make_row_builder`); per-query mapping in `executor.py`.
- **Add a new expression node** → implement `render_sql(self, params)`; it composes everywhere automatically (the operator-overload menu is the `_InfixOps` mixin in `predicate.py`).
- **Add PK/FK/column semantics** → marker in `annotations.py` + introspection in `meta.py`.
- **Change how column types render in generated stubs** → `stubs._format_type` (classes by `__qualname__`, via `isinstance(t, type)`; unions/generics via `str()`); model classes in the generated `TableProxy[...]`/`cygnet.Table(...)` text are likewise `__qualname__`. Known out-of-scope stub inputs (no imports emitted for model or column types; user classes inside unions/generics render module-qualified; classes defined inside a function do not parse; imported proxies are detected from top-level `import` statements in the module source, so star-imports and other bindings count as defined here) are the residuals list in the `stubs.py` module header and `_format_type` docstring — record newly found ones there rather than patching case by case. `meta._type_name` is a deliberate duplicate for error messages and uses `__name__`; keep the discriminators in step.
- **Add a `db` adapter** → satisfy the `DBAdapter` Protocol (`expression.py`); `psycopg_db.py` / `asyncpg_db.py` are the two references (`isinstance(adapter, DBAdapter)` checks shape).

---

For the reasoning behind all of the above, see [THEORY.md](THEORY.md).
