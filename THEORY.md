# Theory of Operation

This document is for an engineer picking up Cygnet to change it. It explains how
the pieces fit and *why* they are shaped this way — the reasoning that the code
itself does not record. For the bare module map and the enumerated invariants, see
[ARCHITECTURE.md](ARCHITECTURE.md); this file cross-references that enumeration
rather than repeating it.

This document synthesises the project's decision record and cites each decision by
the id used in that record — the foundation/API/safety/parameter/DB/caching/
composition/testing entries `F1`–`T4`, the "Trade-offs explicitly deferred" list,
and the open questions `OQ1`–`OQ4` (all but `OQ2` since resolved by addenda) — so the narrative stays self-contained. (That
record, the project's Architecture Decision Record, lives in
[docs/adr/](docs/adr/README.md), one file per decision.) The per-feature
design rationale worth preserving has been folded into the
sections below; open issues live in the project's
[GitHub issues](https://github.com/Xof/cygnet/issues).

## Orientation

Cygnet calls itself "the littlest ORM." Its design is deliberately *adjacent* to
SQLAlchemy and Django rather than competitive: where those hide SQL behind a query
DSL or a manager API, Cygnet keeps SQL on the surface. The intended reader of a
Cygnet call site already knows the SQL they want; the library's job is the
mechanical glue — typed column references, parameter binding, row-to-object
hydration, transactions, `ON CONFLICT`, `RETURNING` — and nothing more. It is not a
query optimiser, a migration framework, a multi-dialect abstraction, a lazy-loading
proxy, or a unit-of-work session. That scope *narrowness is the product*, and most
of the surprising-looking choices below are it being honest about that (see
the decision log, [docs/adr/](docs/adr/README.md)).

Two big ideas carry the whole codebase, and if you internalise only these you can
place almost any new code correctly:

1. **A query is an AST of renderable nodes, not a string being concatenated.**
   `T.id == 1` does not evaluate to a bool — it builds a `Predicate`. Every node
   (column refs, predicates, function calls, window expressions, even a whole
   `SelectBuilder`) implements one method, `render_sql(params) -> str`, and renders
   itself by *appending* its values to a single shared `params` list and returning
   the SQL fragment with `$N` placeholders. Composition is free: anything that
   renders drops into any clause position with no wrapper.

2. **The model is a plain dataclass; Cygnet reaches into it, never the reverse.**
   There is no base class, no metaclass, no `objects` manager. Metadata (PK, FK,
   column-name overrides) rides inside `Annotated[...]` hints, and `meta.py`
   introspects it. Using Cygnet is opt-in *per call site*, not per model.

Everything else — the safety rails, the duck-typed `db`, the singleton proxies, the
PG-only stance — hangs off the consequences of those two ideas.

## How it's structured

The module enumeration and the strict downward dependency direction are in
ARCHITECTURE.md's component map; here is how the layers actually relate.

At the bottom, **`annotations.py`** defines passive marker objects (`DBKey`,
`AppKey`, `Column`, `ForeignKey`) that do nothing but sit inside `Annotated[]`.
**`meta.py`** is the one place that reads them, turning a dataclass into a
`TableMeta` (a list of `FieldMeta`). Everything upward treats `TableMeta` as the
description of a table. `TableMeta` also computes, once per class, the `row_builder`
that turns a result row back into an instance — see "Hydration is positional" below.

**`proxy.py`** is the bridge from Python syntax to the AST. `Table(MyModel)` returns
a `TableProxy`; attribute access (`T.col`) returns a `ColumnProxy`. The proxies are
where the operator-overloading trick lives: comparing or doing arithmetic on a
`ColumnProxy` produces a node in **`predicate.py`** (`Predicate`) or
**`expression.py`** (`FunctionCall`, `WindowExpression`, …). Those overloads are
not duplicated per class — they are collected in the **`_InfixOps`** mixin
(`predicate.py`) and mixed into `ColumnProxy`, `Predicate`, `FunctionCall`, and
`WindowExpression`, so the same `col + 1`, `a == b`, `x >= y` work uniformly
wherever they appear in the tree. (`_InfixOps` was extracted from the previously
scattered per-class overloads; the consolidation is recent — commit "extract shared
infix-operator menu into `_InfixOps` mixin".) The edge between these two modules is
one-directional at module load: `expression.py` imports `Predicate` from
`predicate.py`, never the reverse — which is what lets the operator wrapper nodes
(`PrefixOp`/`SuffixOp`) build compound `Predicate` trees for `&`/`|` without an
import cycle. The one place the reverse is needed — `Predicate.__invert__` building a
`PrefixOp` for `~` — is a *deferred* import inside the method, kept lazy precisely to
preserve that one-way edge.

**`expression.py`** owns the `SQLRenderable` protocol itself and the open-ended
expression nodes; **`functions.py`**, **`jsonb.py`**, **`arrays.py`**, and
**`fts.py`** are thin, curated catalogues built on top of it (each helper just
constructs a renderable). They are separate files purely for discoverability — none
holds special executor knowledge.

**`builders.py`** is the fluent layer the user actually touches: `SelectBuilder` and
friends accumulate clause state and return `self`. They are intentionally dumb about
SQL — they hold *intent* (which tables, which predicates, which columns), and hand
that to **`executor.py`**, which is the only component that knows how each verb
renders and how a result row maps back to objects. The split matters: a builder can
be inspected (`.sql()`), re-rendered, or embedded as a subquery without ever
executing, because rendering is a separate, stateless pass owned by the executor.

**`cte.py`** is the odd one out: `CTE`, `RecursiveCTE`, and `Lateral` are not
`TableProxy` subclasses but *duck-type* enough of its surface
(`_sql_name`, `_meta`, `_alias`, plus stamped `ColumnProxy` attributes) that the
executor renders them through the same `FROM`/`JOIN` paths as a real table. Their column names are
inferred from Python attribute names and always rendered as an explicit
`name(c1, …) AS` alias list, which is what makes `cte.col` mean what it says even
when the inner SQL column has another name (ADR 0023 addendum).

**`ident.py`** is a leaf that turns a stored column or table name into SQL text. Names
stay raw everywhere in `meta` because they are compared with catalog values and
user-supplied column lists; only the renderers quote, and only when PostgreSQL's own
`quote_ident()` would (ADR 0039).

**`psycopg_db.py`** and **`asyncpg_db.py`** sit outside the core entirely — they are
the two reference adapters (psycopg3 and asyncpg), each the sole importer of its own
driver, each behind an optional extra so the core install pulls no driver. The formal
contract they satisfy — the `@runtime_checkable` `DBAdapter` Protocol — is defined in
`expression.py`, alongside the `SQLRenderable` protocol.

## Core ideas

**The AST + single shared params list.** This is the spine. Two-pass rendering
(collect params, then format) would force every node to know its eventual `$N`
position in advance. Instead there is one pass and one list: each `render_sql`
appends its values and reads `$N = len(params)` locally, and correct global
numbering falls out *for free* as long as everyone renders in document order (ADR
`A5`, `P2`). This is why "render left-to-right" is an invariant and not a style
preference — a subquery in the SELECT list and another in the WHERE clause get
coherent numbering only because their params enter the list in textual order.

**Operator overloading to build predicates.** `T.id == 1` reading as a SQL equality
is the entire ergonomic premise, so `__eq__` (and the rest of the comparison and
arithmetic operators) are overridden to return AST nodes (ADR `A4`). The unavoidable
cost is that `ColumnProxy.__hash__` must be set to `None`: Python derives `__hash__`
from `__eq__`, and an `__eq__` that returns a `Predicate` no longer satisfies the
hash/equality contract. Making proxies unhashable is the safe failure — it turns
"proxy used as a dict key or set member" into an immediate `TypeError` instead of
nonsense. The same overload set, via `_InfixOps`, covers the rest of the expression
tree.

**The builder is itself renderable.** `SelectBuilder.render_sql` delegates to the
executor and wraps the result in parentheses (ADR `A6`). That single decision is why
there is no `subquery()` wrapper, no special-case verbs for `EXISTS`/`IN`/scalar
subqueries: once a builder renders like any other node, every expression context
"just works". The parens-on-self rule is what keeps downstream contexts from having
to parenthesise — and it is exactly why `_Exists` is a dedicated node rather than a
reuse of `PrefixOp` (which would add a *second* pair of parens; ADR `CO2`).

**The duck-typed `db`.** Cygnet's core never imports a driver (ADR `D1`). What began
as an informal four-method convention is now a formal `@runtime_checkable` `DBAdapter`
Protocol (`expression.py`): an adapter must provide `execute`, `execute_one`, and the
`_in_transaction` / `_transaction_task` flags, and *may* provide `stream` (incremental
reads) and `column_defaults` (DEFAULT-aware INSERT codegen). The two optional methods
are deliberately kept *out* of the Protocol body and probed with `hasattr` at the call
sites, so an adapter that omits them is still a conforming `DBAdapter` — it just gets
the historical behaviour (no streaming; INSERTs emit every field, NULLs included).
`@runtime_checkable` lets an adapter author sanity-check shape with
`isinstance(adapter, DBAdapter)`. Connection management, pooling, and retry stay the
caller's concern because they vary by deployment. This is also what makes the unit
suite possible: `FakeDB` is a full, legitimate adapter that happens to record SQL
instead of talking to Postgres — and the reference drivers come in two flavours,
`PsycopgDB` and the recent `AsyncpgDB` (ADR `D2`).

**Singleton proxies with identity semantics.** `TableMeta` and `TableProxy` are
cached per class in a `WeakValueDictionary` so that `Table(M)` is `Table(M)` — the
executor relies on `b._table is X` identity in places (ADR `C1`). The cache is
*weak* so dynamically generated model classes (codegen, tests) don't pin memory.
`.AS()` is the deliberate exception: self-joins need two distinct proxies for one
table, so aliased proxies are constructed fresh and bypass the cache, leaving the
canonical singleton untouched (ADR `C2`).

**Hydration is positional, and the strategy is chosen once per table.** Turning a
result row back into a dataclass was, by profiling, the single largest cost on the
read path — `_row_to_obj` measured ~35% of runtime over 2M mapped rows. The expense
was not constructing the object; it was the per-row kwargs dict and the `**` call
convention. Because `meta.fields` is declaration order and `_render_select` emits
columns in that same order, the Nth row element already lines up with the Nth
constructor parameter — so for a standard dataclass, `cls(*row)` is correct and ~5.5×
faster than `cls(**dict(...))` (`docs/specs/2026-06-22-positional-hydration-design.md`).
`TableMeta`'s build decides this *once*: `_make_row_builder` compares the
constructor's signature against `meta.fields` and stores a `row_builder` that is
either the positional `cls(*row)` or a kwargs fallback. The fallback exists for the
shapes positional construction can't serve — `kw_only=True` fields (keyword-only
parameters) and `field(init=False)` (absent from the signature) — detected from the
signature, never guessed. For init=False fields the fallback constructs from the
init=True columns and then `object.__setattr__`s the rest, so `__post_init__` runs
first and the stored value wins; an `InitVar` without a default is rejected when the
model is introspected, because no column could ever supply it. Its one prerequisite is that `meta.fields` hold *exactly*
the constructor's parameters: a sibling fix made `_introspect_fields` exclude
`ClassVar`, `InitVar`, and the bare `KW_ONLY` sentinel, which otherwise leaked into
`fields` and would have shifted the positional map by a column. Hydration is the only
place that exact alignment is load-bearing, which is why the field-filter and the
row-builder are part of the same story.

**Bulk INSERT render is the write path's hotspot, and the column shape is hoisted out
of the row loop.** The mirror image of hydration on the write side. Profiling the
render path (`bench/profile_hotspots.py`) found `_render_bulk_insert` dominating —
~855 ns/row, roughly 15× any other per-row cost — because it re-derived each row's
column list from scratch on *every* row: a throwaway kwargs dict plus the attr-set
rebuilds inside `_extract_insert_fields`, called once per object. But a bulk INSERT
requires every row to share one column shape (PG demands it), so that derivation is
row-invariant. The fix computes the shape once from the first object, then for the
rest replays the same field-order classification inline against each object's
attributes, cutting the per-row cost to ~500 ns/row (~1.64× on the 100-row render).
The instructive part is what was deliberately *not* shipped: a looser variant that
validated only the column set and blind-appended values benchmarked faster still —
but it dropped the per-row `AppKey`-None check and would have emitted `NULL` for a
missing application key instead of raising (the `S2` rail). That is a correctness
regression wearing a speedup's clothes, and it was rejected. So the shipped loop keeps
the full field-order pass, byte-identical to the single-row path it now duplicates for
speed — including that an `AppKey`-None short-circuits *before* a cross-row shape
mismatch is reported. That duplication is the cost of the hoist and is flagged as a
landmine in [ARCHITECTURE.md](ARCHITECTURE.md); ADR `PF1` records the measurements and
the rejected alternative. The loop later took over the first row too, so it can write
the `DEFAULT` keyword into a `None` cell of a DEFAULT-bearing column: one column list
has to serve every row, so bulk cannot drop the column the way single-row INSERT does
(ADR 0038).

**The round-trip is the read-throughput ceiling, so the library's lever is fewer of
them.** A real-PG spike measured what the two hotspot paragraphs above imply: end-to-end
read time is ~85–92% driver decode plus network round-trip, and the positional hydrator
already captured the hydration slice. No faster hydrator — and no alternate driver, Rust
included — meaningfully moves that ceiling, because producing N real CPython dataclass
instances is the irreducible floor the "bring your own objects" contract requires. So
Cygnet's read-throughput work is round-trip *reduction*, not decode speed:
`follow_many` collapses the N+1 FK-navigation loop (`[follow(o) for o in objs]`) into one
`WHERE pk = ANY($1)` query and re-associates the targets by PK; the same `= ANY(array)`
shape batches any by-key fetch (one array parameter, no `IN`-length limit); and
`.stream()` trades a buffered result set for rows delivered as they are produced. Connection pooling and
projection narrowing live in the application and the adapter, not in core — consistent
with the duck-typed `db` protocol that keeps Cygnet out of the connection-management
business.

## Design decisions and tradeoffs

The full record is the decision log at [docs/adr/](docs/adr/README.md) — one file
per decision; this is the synthesis a new maintainer needs, with ids to chase for
detail.

- **Plain dataclasses, no base class (`F1`).** Subclassing a framework type couples
  the model to Cygnet at import and breaks its use in serialisation/validation/pure
  tests. The accepted cost: a model can't carry `db`-aware helper methods — that
  logic lives in the user's service layer, considered a feature.
- **`Annotated[]` for metadata (`F2`).** Uses the type system's official escape
  hatch instead of inventing subscriptable generics; the cost is verbosity
  (`Annotated[int, DBKey]` rather than `DBKey[int]`), accepted to avoid custom magic.
- **PostgreSQL only, forever (`F3`).** Not a "MySQL later" placeholder. Multi-dialect
  layers force lowest-common-denominator features; the target user chose Postgres
  *for* `RETURNING`, `ON CONFLICT`, `DISTINCT ON`, `LATERAL`, JSONB. Hiding them
  would defeat the purpose.
- **Async only (`F4`).** Dual sync/async APIs double the surface and test matrix
  (SQLAlchemy's path). Single-mode keeps the codebase small; sync users adapt via
  `asyncio.run`/`anyio`.
- **`$N` placeholders, not `%s` (`P1`).** Rendered SQL uses libpq-native `$1, $2`.
  Chosen for readability in logs and parity with `EXPLAIN`. The psycopg adapter
  once translated to `%s` at the edge with a regex, which mis-handled `%`
  operators, `$1` inside literals, and repeated or reordered references; it now
  runs on psycopg's `AsyncRawCursor` (psycopg ≥ 3.2), which takes `$N` natively.
- **Quote like `quote_ident()`, at render time (ADR 0039).** Always quoting would change
  the SQL for every ordinary name, and quoting every keyword would quote `name` and
  `value`; neither buys correctness, so names go bare unless PostgreSQL itself would
  quote them (non-lowercase-snake shape, or a reserved/col_name/type_func_name keyword
  from a PG 18 snapshot). The price is that the snapshot must be regenerated for a new
  major version, that quoted names become case-sensitive, and that CTE names, `.AS()`
  aliases and `ON CONSTRAINT` names remain unquoted.
- **Safety rails that fail loudly (`S1`–`S4`).** `UPDATE`/`DELETE` without `WHERE`
  raises; `AppKey`+`None` raises; empty `SET` raises; unknown kwargs raise. The
  unifying principle: a *silent no-op is the dangerous kind of safety rail* because
  it masks bugs. Every rail here converts a likely mistake into an exception. The
  `WHERE(cygnet.all)` opt-out exists so "all rows" is a deliberate two-word act.
- **Drivers are optional extras (`D2`).** Since core never imports a driver outside
  the adapter modules, forcing one into the base install would contradict `D1`. Each
  reference adapter has its own extra — `[psycopg]` and `[asyncpg]` — so the core
  install stays driver-free and a project pulls only the driver it uses.
- **The asyncpg adapter, and "Approach A" (recent; postdates the original ADR).**
  asyncpg is not DB-API 2.0, but it speaks libpq's native `$N` placeholders — exactly
  what Cygnet emits — so `AsyncpgDB` does *no* placeholder translation. The open design question was asyncpg's
  `Record` rows, which are not plain tuples. **Approach A** converts each
  `Record`→`tuple` at the adapter boundary, so the positional `row_builder` above runs
  unchanged; the rejected **Approach B** would be a `Record`-consuming codegen builder
  that skips the conversion entirely. The conversion is a fixed per-row tax, and the
  early measurements showed the shape that predicts: asyncpg ahead on writes and
  single-row reads (nothing per-row to tax), flat around 100 rows, and slower on a
  1000-row, two-objects-per-row JOIN (1.11× slower in the design-spec results, and
  ~1.5× slower in the PostgreSQL 16 README refresh). The PostgreSQL 18
  refresh no longer shows that loss — the two Cygnet drivers are level
  on the JOIN, inside its run-to-run spread, and the driver axis is close to flat
  overall — so no net loss is claimed. The per-row cost is still the design
  rationale: asyncpg shipped as a first cut, with Approach B left as the next step if
  multi-row reads ever show that cost
  (`docs/specs/2026-06-23-asyncpg-adapter-design.md`, `…-results.md`). It also omits
  both optional protocol methods (`stream`, `column_defaults`); see "Where the bodies
  are buried".
- **Transactions are an async context manager, not a session object (`D3`).**
  `async with transaction(db)` issues `BEGIN`/`COMMIT`; nested uses promote to
  `SAVEPOINT`/`RELEASE` by checking `_in_transaction` at runtime. No new "unit of
  work" type is introduced. The limitation this buys is real — see below.
- **Testing strategy (`T1`–`T4`).** Unit tests assert on generated SQL + params via
  `FakeDB` (test Cygnet, not Postgres); integration tests run real round-trips
  across the PG 14–18 matrix (ON CONFLICT semantics, RETURNING shape, jsonb
  adapters, lock contention can only be checked against a real planner); benchmarks
  are advisory and never block merge (runner noise would create false positives);
  CI itself is dispatch-only — run by hand after a block of work lands, because work
  lands as stacks of small PRs and per-PR runs were tested against code the next
  merge was about to supersede, so no check gates a merge and the local `just check`
  is the pre-push gate;
  cross-ORM comparison exists so "fast" has a referent. `ResourceWarning` and
  unraisable-exception warnings fail the run (ADR 0041): for an async library whose
  adapters own loops, sockets and generators, a leak in a test is plausibly a leak in
  the code, and as warnings they had been scrolling past unnoticed.

Decisions consciously *deferred* (not bugs — ADR "Trade-offs explicitly deferred"):
per-field IDE autocomplete on `T.col` (needs a mypy plugin; `python -m cygnet.stubs`
is the stopgap), composite primary keys, per-branch `ORDER BY` on the *left* set-op
operand (right operands are parenthesised and keep theirs), the `save()` upsert gap for
columns it did send, and the `op()` factory-factory. Of the open questions, `OQ1`
(upsert `RETURNING`, ADR 0037), `OQ3` (the `$N` regex, gone with `AsyncRawCursor`) and
`OQ4` (`TableSourceProtocol`) are resolved; only `OQ2` (`op()`) is still open.

## Invariants, and why they hold

The enumerated list with "what breaks" clauses is in
[ARCHITECTURE.md](ARCHITECTURE.md) §Invariants. The reasoning behind the
non-obvious ones:

- **Document-order rendering.** Holds because `$N` is computed as `len(params)`
  *after* appending, with one list shared by every node. Nothing assigns positions
  ahead of time, so the only way numbering stays correct is if every node renders in
  textual order — which the executor guarantees by walking clauses left to right. A
  change that renders a later clause's params before an earlier one's silently
  produces wrong-but-valid SQL.
- **`__hash__ = None` on proxies.** Holds because the operator overloads broke the
  hash/equality contract; unhashability is the *chosen* consequence, not an
  oversight. Re-enabling `__hash__` to "fix" a `TypeError` would reintroduce the
  silent-misbehaviour class it exists to prevent.
- **`.AS()` bypasses the singleton cache.** Holds because identity comparison
  (`is`) is load-bearing elsewhere, so the canonical proxy must stay unique — but a
  self-join needs two proxies for one table, so aliases *must* be fresh. The two
  requirements are reconciled by making exactly the aliased path non-cached.
- **`_in_transaction` is per-`db`, not task-local.** This is why sharing one
  connection across `asyncio` tasks corrupts SAVEPOINT nesting: the flag is a single
  instance attribute, so concurrent tasks racing on it mis-detect nesting depth.
  One-connection-per-task is the only safe pattern (and is required by psycopg
  connections regardless). The invariant holds only under that usage (ADR `D3`).

## Where the bodies are buried

The honest section — sharp edges, intentional-looking-bugs, and real debt.

- **`lit()` is a double hazard.** It is raw (no parameterisation) and trusted (never
  build it from user input — SQL injection). (The third hazard, a `$1` or `%` in it
  being rewritten by the psycopg adapter's regex — ADR `P1` footgun, `OQ3` — went
  away with the switch to `AsyncRawCursor`.) Window-frame strings share the
  "interpolated verbatim, trusted" property.
- **`ORDER_BY` appends `ASC`/`DESC` unless the sort key is a `Literal`.** The
  executor (and `WindowSpec`) skips only the implicit `ASC` for an
  `isinstance(Literal)` key (so `lit("created_at DESC")` controls its own direction);
  an explicit `DESC` or `NULLS FIRST`/`LAST` is still appended (#70.1), while
  `ColumnProxy`, `op()` results, and `SuffixOp` all take the suffix. The earlier
  "only `ColumnProxy` gets the suffix" rule silently dropped `DESC` from `op()`
  expressions. The check was a duck-typed `_renders_own_direction` flag until #114;
  it is an `isinstance` test so the opt-out cannot be claimed by a foreign object.
- **`save()`'s upsert re-reads only what it left to the DEFAULT.** A `None` field
  whose column has a schema `DEFAULT` is omitted from both the `INSERT` list and
  `DO UPDATE SET`, and `RETURNING` reads it back; columns that were sent are not
  re-read, so triggers or generated columns can still leave the object stale. The
  same rule means `save()` cannot write NULL to a `DEFAULT`ed column: `None` there
  means "leave the stored value alone", and `UPDATE` is the way to write a NULL. This
  is deliberate (ADR 0037): sending the `None` would make a `save()` of a partly
  built `AppKey` object wipe existing values.
- **Row values carry two inherited surprises.** `RowValue` (`expression.py`) renders
  `(a, b)` and overrides the six comparisons so a tuple on the right becomes a *row*
  (`= ($1, $2)`) rather than one bound parameter — without that override the shared
  `_InfixOps.__eq__` would silently bind the whole tuple as a single `$N`. Two
  consequences fall out of reusing the existing machinery rather than special-casing
  it. First, `row(a, b) == None` takes `Predicate`'s `None` → `IS NULL` rewrite and
  emits `(a, b) IS NULL`, which PG reads as "every member is null" — *not* "the row
  is null". Deliberately not carved out: the rewrite is uniform across every
  expression type, and an exception here would be the bigger surprise. The `!=`
  half is sharper still: `IS NOT NULL` is true only when *every* member is
  non-null, so it is not the complement of `IS NULL` and a half-null row
  satisfies neither. Note the rewrite fires only on a *whole-operand* `None`;
  a `None` sitting **inside** the operand (`row(a, b) == (None, 'z')`) is a
  different animal and is refused outright by `_coerce`, on all six comparison
  operators. It has to be: the member renders as an ordinary `$N`, nothing
  compares equal to NULL, and the predicate is therefore NULL rather than a
  match for precisely the row the caller wanted — the same trap `in_` already
  refused, and the two surfaces had disagreed on identical operands. The
  refusal covers the ordering operators and `!=` too. Those are subtler
  rather than safer: a row comparison stops at the first decisive pair, so on
  PG 16.13 `(1,'x') > (2, NULL)` is false, `(3,'x') > (2, NULL)` is *true*,
  and `(1, NULL) <> (2, NULL)` is *true* — each settled before the NULL is
  reached. "Defined only when the data happens to decide it early" is not a
  rule a caller can hold in their head, and a keyset cursor carrying a NULL is
  broken from that member onward regardless, so all six refuse. Second, an
  `IN`-list's SQL *text* grows with the number of values, so PG (and asyncpg's
  statement cache) re-plans per distinct batch size — unlike the scalar
  `= ANY($1)` shape, whose text is constant. The fix would be
  `IN (SELECT * FROM unnest($1::int[], $2::text[]))`, which needs per-column *SQL*
  type names; Cygnet introspects Python types only, so it cannot emit them. Accepted
  cost, documented rather than worked around. On top of that plan-cache cost sits
  a hard one: PG's wire protocol carries the bind-parameter count in an int16, so
  no statement can ever bind more than 65535 parameters, capping a `k`-column row
  at `65535 // k` elements per `in_` call. `in_` enforces this by counting the
  parameters actually bound — measured by rendering into a throwaway list,
  because a member that renders in place can still bind one of its own
  (`fn("lower")("x")` does), so neither `len(values) * k` nor "renderables are
  free" is right — and raises `ValueError` naming the count, the ceiling, and,
  tailored to whether `left` is a row or a scalar, chunking or `arrays.any` as
  the way out. **The check is a lower bound in three separate ways, all of them
  one-directional.** It sees only this call's own parameters, not whatever else
  shares the statement's 65535 budget. asyncpg caps a statement at 32767
  arguments, so Cygnet's own asyncpg adapter halves the ceiling while psycopg
  allows the full 65535. And for the row form the server gives out long before
  either: `transformAExprIn` rewrites a row-valued `IN` list into a left-deep
  nested `OR`, one level per element, which exhausts `max_stack_depth` in the
  well under ten thousand elements — on PG 16.13 at the default 2 MB, 7000
  pairs parse and 10000
  fail with SQLSTATE 54001. So the `65535 // k` figure describes the protocol,
  not the practical cap; a composite-key batch wants chunking at a few thousand
  rows, and the wire-protocol check will essentially never be the thing that
  stops you. It is not enforceable here because the stack threshold moves with
  `max_stack_depth` and the platform. Third — and this one is refused
  rather than documented — a *nested* row cannot be compared against bound
  values at all: PG cannot infer a parameter's type inside a nested row
  constructor, so `((a,b),c) = (($1,$2),$3)` does not prepare, while the flat
  `(a,b) = ($1,$2)` prepares with no declared types whatsoever. Nesting against
  columns is legal and does work, but silently switches to composite-type
  comparison semantics, where PG treats NULLs as *equal*.
- **The boolean-context proxy trap.** `if T.a == T.b:` does not compare anything —
  it's a truthy `Predicate`. There is no way to make this raise without losing the
  overloading premise, so it is a permanent sharp edge to watch for in review.
- **CTE/Lateral duck-typing is structural, not inherited.** `cte.py` stamps `ColumnProxy`
  attributes onto itself and shares a `TableProxy`-shaped surface with it, described by
  `TableSourceProtocol` in `expression.py` (the resolution of `OQ4`). The Protocol is
  checked by mypy only (it is not `runtime_checkable`), so changing what the executor
  reads from a table source means changing the Protocol, `proxy.py` and `cte.py`
  in lockstep.
- **Foreign keys are validated eagerly at introspection time, and only ever target a
  PK.** When `meta` sees a `ForeignKey` it enforces three rules — the target is a
  dataclass class (checked at the call site, before the target's own `TableMeta` is
  built, so a non-class target fails with an error naming the model and field and
  never enters the metadata cache) with a Cygnet PK, no field is both PK and FK, and the FK field's Python
  type equals the target PK's type — the FK analogue of the `S1`–`S4` fail-loud rails.
  Because a FK always points at the referenced class's primary key (never an arbitrary
  column), `follow()` and the auto-generated `FOLLOW` ON-condition can assume a single
  PK attribute; FK-to-non-PK-column and composite FKs are out of scope by construction,
  not omission.
- **An open stream owns the connection, and `PsycopgDB` waits for it.** psycopg's
  `cursor.stream()` holds the connection lock until the generator is closed, so a
  statement issued meanwhile used to block forever (#112). Two very different callers
  hit that: one who abandoned the stream with a bare `break`, whose generator the GC
  finalizer closes a moment later in another task, and one who still holds an
  un-exhausted generator that nothing will ever close. Raising at once would have
  failed the first caller's correct-if-discouraged program at random; waiting forever
  left the second hanging. So `PsycopgDB` waits, bounded by `stream_wait_timeout`
  (5 s by default, `None` to wait forever), then raises `RuntimeError` naming
  `aclosing()` (ADR 0040). The same wait fixes an ordering problem: the bare-`break`
  cleanup (savepoint release or rollback) now runs before the caller's next statement,
  where before it could land after it. The savepoint rollback still happens only when
  the transaction is actually aborted, so whatever did succeed is kept, and it now
  also applies when a cancellation or `KeyboardInterrupt` arrives mid-fetch, not only
  to an early exit (ADR 0016 addendum). Two consequences: a stream deliberately handed to another task
  to drain while this one keeps issuing statements needs a larger timeout or `None`;
  and statements sent through psycopg directly, bypassing the adapter, get none of
  this.
  The wait is keyed to the connection, not the wrapper: psycopg's lock belongs to the
  connection, so a second `PsycopgDB` over it, which used to see no stream and block on
  the lock forever, now waits and times out like the first (#126). The same lock is why
  `PsycopgDB.aclose_streams()` exists: psycopg's connection `async with` commits or rolls
  back on exit under the lock, so a stream still held there hung the exit, and no wait
  inside the adapter could help because that commit never goes through it. The registry
  holds streams weakly so a bare-`break` stream stays finalizable (ADR 0040 addendum).
- **The asyncpg adapter is a deliberate first cut.** It implements only the two
  required protocol methods. No `stream`, so `AsyncpgDB` can't back
  `SelectBuilder.stream()`. No `column_defaults`, which has a concrete consequence: a
  `None`-valued *non-PK* field of an object with a schema-side `DEFAULT` is inserted as
  an explicit `NULL` rather than letting the DEFAULT fire (`VALUES(**kwargs)` is the
  exception: it sends only the named fields) (and a `NOT NULL DEFAULT` column then
  errors). A SERIAL/`DBKey` PK is unaffected — it is omitted unconditionally and read
  back via `RETURNING`. Don't reach for `AsyncpgDB` on a schema that leans on non-PK
  DEFAULTs without first implementing `column_defaults` (copy psycopg's). The per-row
  `Record`→`tuple` conversion (Approach A, above) is the other thing to keep in mind:
  it is a fixed per-row cost that large multi-row reads would pay (the README's
  benchmarks currently show no driver-level penalty on the 1000-row JOIN).

## Making common changes

Grounded in the real structure (signatures are in the code — this is the *shape*):

- **Add a curated PG function.** Add a wrapper in `functions.py` that returns a
  `FunctionCall` (or use `fn("name")` ad hoc). It composes everywhere automatically
  because `FunctionCall` is a `SQLRenderable` and mixes in `_InfixOps`.
- **Add a JSONB / array / FTS operator.** Same pattern in `jsonb.py` / `arrays.py` /
  `fts.py` — construct an `op(...)`/`ops(...)` renderable; no executor change needed.
- **Add a new expression node.** Implement `render_sql(self, params)` (append values,
  return the fragment with `$N`). That is the *entire* contract — it then works in
  every clause position. Mix in `_InfixOps` if it should support `==`/arithmetic.
- **Add or change a SQL verb or clause.** Two edits in lockstep: a fluent method on
  the relevant builder in `builders.py` (store intent, return `self`) and a render
  branch in `executor.py`. Keep the builder ignorant of SQL; put the SQL in the
  executor.
- **Change row→object hydration.** Two seams now: the construction *strategy*
  (positional vs kwargs) is chosen once per table in `meta.py` (`_make_row_builder`);
  the per-query *mapping* (single-source vs columnar-tuple vs JOIN) lives in
  `executor.py`. Remember the multi-source JOIN contract: a tuple per row, `None` on a
  side meaning an outer-join miss (detected via the PK column, falling back to
  all-NULL). `FOLLOW`/`LEFT_FOLLOW` ride this same path — they generate the
  ON-condition from FK metadata and delegate to `JOIN`/`LEFT_JOIN`, adding no executor
  or row-mapping code of their own, so a change here affects them too.
- **Add a `db` adapter.** Satisfy the `DBAdapter` Protocol (ARCHITECTURE §Invariants);
  copy `psycopg_db.py` or `asyncpg_db.py` as the template, and use
  `isinstance(adapter, DBAdapter)` to check shape. The two optional methods are
  opt-in: implement `stream` to back `SelectBuilder.stream()` (return an async iterator
  that yields rows as they arrive), and `column_defaults` to enable DEFAULT-aware INSERTs.
- **Add PK/FK/column semantics.** A passive marker in `annotations.py` plus the
  `isinstance` branch that reads it in `TableMeta._introspect_fields`. Keep markers passive —
  they must not mutate the dataclass.

---

When this document and the code disagree, the code is authoritative and this file is
stale — fix it. When this document and the decision log ([docs/adr/](docs/adr/README.md))
disagree, the log is the older artifact: reconcile deliberately rather than assuming
either is right.
