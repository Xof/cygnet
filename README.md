# CYGNET

A small but fierce ORM. Bring your own objects, write real SQL.

CYGNET is a PostgreSQL-first ORM for Python 3.12+ that keeps SQL visible.
SQL keywords are uppercase method names. Python utilities are lowercase.
If you're comfortable with SQL and just want some help writing it, CYGNET
is for you.

It's small but full-featured: dataclass models, foreign keys with
`FOLLOW`/`LEFT_FOLLOW` joins, upsert via `ON CONFLICT DO UPDATE`,
LATERAL joins and EXISTS / IN subqueries, `FOR UPDATE` row locking,
savepoint-aware transactions, full mypy strictness, and an expression
protocol that lets `cygnet.op()` / `cygnet.ops()` / `cygnet.lit()`
extend the query API without touching internals.

## Documentation

This README covers installation and usage. For the internals:

- **[ARCHITECTURE.md](ARCHITECTURE.md)** — module map, load-bearing invariants, and landmines. The fast orientation for picking up the code cold.
- **[THEORY.md](THEORY.md)** — the theory of operation: why Cygnet is built the way it is, the rejected alternatives, and the tradeoffs.
- **[GitHub Issues](https://github.com/Xof/cygnet/issues)** — open issues and bug reports.

## Installation

```
pip install cygnet-orm                # core only — bring your own db adapter
pip install 'cygnet-orm[psycopg]'     # + reference psycopg3 adapter
pip install 'cygnet-orm[asyncpg]'     # + reference asyncpg adapter
```

Cygnet itself doesn't depend on a particular database driver: the `db`
object is duck-typed (two methods and two attributes, plus two optional
methods — see [The db object](#the-db-object) below).  If you want the
bundled `PsycopgDB` reference adapter, install the `[psycopg]` extra;
otherwise the core install stays driver-free and you supply your own
adapter: the required `execute` / `execute_one` methods and the
`_in_transaction` / `_transaction_task` attributes, optionally `stream` and
`column_defaults`.

Requires Python 3.12+ and PostgreSQL 14+.

## Quick start

```python
import dataclasses
from typing import Annotated
import cygnet

@dataclasses.dataclass
class Account:
    id: Annotated[int, cygnet.DBKey]   # database-assigned primary key
    name: str
    email: str

AccountTable = cygnet.Table(Account)
```

### SELECT

```python
# All rows
accounts = await cygnet.SELECT(db).FROM(AccountTable)

# With WHERE
accounts = await cygnet.SELECT(db).FROM(AccountTable).WHERE(
    AccountTable.name == "Fred"
)

# Compound predicates
accounts = await cygnet.SELECT(db).FROM(AccountTable).WHERE(
    (AccountTable.name == "Fred") & (AccountTable.id > 10)
)

# Specific columns — returns list of tuples
rows = await cygnet.SELECT(db, AccountTable.id, AccountTable.name).FROM(AccountTable)

# Pagination — ORDER BY + LIMIT + OFFSET
accounts = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .ORDER_BY(AccountTable.name)
    .LIMIT(20)
    .OFFSET(40)        # third page of 20
)

# ORDER BY descending
accounts = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .ORDER_BY(AccountTable.name, DESC=True)
)

# Mixed ASC/DESC: chain multiple ORDER_BY calls.  A single call applies
# one direction to all of its arguments.
accounts = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .ORDER_BY(AccountTable.name)                  # ASC
    .ORDER_BY(AccountTable.id, DESC=True)         # DESC
)

# NULLS placement: NULLS="FIRST" or NULLS="LAST" (exact upper case; anything
# else raises) is added after the direction, e.g. "DESC NULLS LAST".
accounts = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .ORDER_BY(AccountTable.email, DESC=True, NULLS="LAST")
)

# GROUP BY (requires explicit columns)
rows = await (
    cygnet.SELECT(db, AccountTable.name)
    .FROM(AccountTable)
    .GROUP_BY(AccountTable.name)
)
```

### JOIN

```python
@dataclasses.dataclass
@cygnet.table("log_entries")       # override table name
class LogEntry:
    id: Annotated[int, cygnet.DBKey]
    account_id: int
    message: str

LogTable = cygnet.Table(LogEntry)

# INNER JOIN — returns list of (Account, LogEntry) tuples
rows = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
)

# LEFT JOIN — right side is None when there is no match
rows = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
)
for account, entry in rows:
    print(account.name, entry.message if entry else "(no log)")

# RIGHT JOIN — left (FROM-side) is None when there is no match
rows = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .RIGHT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
)
for account, entry in rows:
    print(account.name if account else "(orphan log)", entry.message)

# FULL JOIN — either side can be None (matched rows populate both)
rows = await (
    cygnet.SELECT(db)
    .FROM(AccountTable)
    .FULL_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
)
for account, entry in rows:
    a = account.name if account else "(no account)"
    e = entry.message if entry else "(no log)"
    print(a, e)

# Self-join via aliases — same table referenced twice in one query
A = AccountTable.AS("a")
B = AccountTable.AS("b")
pairs = await (
    cygnet.SELECT(db, A.name, B.name)
    .FROM(A)
    .JOIN(B, ON=A.id != B.id)
)
```

### Lateral joins

LATERAL subqueries reference columns from preceding `FROM` / `JOIN`
tables — the canonical "top-N per group" pattern, or any per-row
correlated subquery a regular `JOIN` can't express:

```python
# Most recent log entry per account
recent = (
    cygnet.SELECT(db, LogTable.message)
    .FROM(LogTable)
    .WHERE(LogTable.account_id == AccountTable.id)   # outer reference
    .ORDER_BY(LogTable.id, DESC=True)
    .LIMIT(1)
)
recent_lat = cygnet.lateral("recent", recent, columns=["message"])

rows = await (
    cygnet.SELECT(db, AccountTable.name, recent_lat.message)
    .FROM(AccountTable)
    .LEFT_JOIN_LATERAL(recent_lat)        # NULL for accounts with no logs
)
```

`JOIN_LATERAL` and `LEFT_JOIN_LATERAL` accept an optional `ON=`
predicate (defaults to `cygnet.lit("true")` since PG syntax requires
`ON` even when there's no extra filter to express). Column inference
follows the same rules as `cygnet.cte()`: explicit `ColumnProxy`
projections work without `columns=[…]`; opaque expressions need it.

### INSERT

```python
# From a dataclass instance — DBKey fields with None are omitted,
# and the generated key is written back onto the object via RETURNING
acc = Account(id=None, name="Fred", email="fred@example.com")
await cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
print(acc.id)   # populated by PostgreSQL

# From keyword arguments
await cygnet.INSERT(db).INTO(AccountTable).VALUES(
    name="Wilma", email="wilma@example.com"
)

# Bulk INSERT — one statement, many rows, one round-trip.  Each
# object's DBKey is populated in input order from the RETURNING result.
accs = [
    Account(id=None, name="Fred", email="fred@example.com"),
    Account(id=None, name="Wilma", email="wilma@example.com"),
    Account(id=None, name="Barney", email="barney@example.com"),
]
ids = await cygnet.INSERT(db).INTO(AccountTable).BULK_VALUES(accs)
# ids == [acc.id for acc in accs]

# INSERT … SELECT — copy or transform rows in one statement.  Target
# columns are inferred from the source's ColumnProxy projection;
# pass columns=[…] explicitly when the source uses opaque expressions.
source = (
    cygnet.SELECT(db, AccountTable.name, AccountTable.email)
    .FROM(AccountTable)
    .WHERE(AccountTable.id > 1000)
)
# Any model with matching columns can be the target.
@dataclasses.dataclass
class Archive:
    id: Annotated[int, cygnet.DBKey]
    name: str
    email: str

ArchiveTable = cygnet.Table(Archive)
new_ids = await cygnet.INSERT(db).INTO(ArchiveTable).SELECT(source)
```

A `DBKey` that is `None` is never sent.  With an adapter that implements
`column_defaults` (`PsycopgDB` does), a `None` field whose column has a
schema `DEFAULT` is not sent either and is read back via `RETURNING`; in
`BULK_VALUES` that cell is written as `DEFAULT`.  `VALUES(**kwargs)` sends
only the fields you name.  When nothing is left to send, the statement
becomes `INSERT … DEFAULT VALUES` (bulk: `(id) VALUES (DEFAULT), …`).
`INSERT(db).INTO(T)` with no `VALUES` / `BULK_VALUES` / `SELECT` raises
`ValueError`; call `VALUES()` to insert an all-default row.

### UPDATE

```python
# Partial update via kwargs
await (
    cygnet.UPDATE(db)
    .SET(AccountTable, name="Frederick")
    .WHERE(AccountTable.id == 1)
)

# Full object update (pk excluded from SET clause)
acc.name = "Frederick"
await cygnet.UPDATE(db).SET(AccountTable, acc).WHERE(AccountTable.id == acc.id)

# Expressions on the right-hand side render in place rather than as
# parameters — that's how `count = count + 1` and any computed update
# work.  Any SQLRenderable (column ref, op(), fn(), lit(), …) is fine.
await (
    cygnet.UPDATE(db)
    .SET(AccountTable, name=cygnet.fn("upper")(AccountTable.name))
    .WHERE(AccountTable.id == 1)
)

# Cross-table UPDATE: pull values from another table.  PG joins via the
# WHERE clause (not a separate JOIN/ON), unlike SELECT.
await (
    cygnet.UPDATE(db)
    .SET(AccountTable, email=LogTable.message)
    .FROM(LogTable)
    .WHERE(AccountTable.id == LogTable.account_id)
)

# RETURNING gives back the updated rows (a list of tuples).
[(new_name,)] = await (
    cygnet.UPDATE(db)
    .SET(AccountTable, name="Updated")
    .WHERE(AccountTable.id == 1)
    .RETURNING(AccountTable.name)
)
```

`UPDATE` requires an explicit `.WHERE()` clause — a mass-mutation
safety rail.  Pass `cygnet.all` to opt in: `.WHERE(cygnet.all)`.
Because `all` is in `cygnet.__all__`, `from cygnet import *` shadows
Python's builtin `all` with this sentinel; prefer `import cygnet`.

### DELETE

```python
# DELETE always requires WHERE (the same safety rail).
await cygnet.DELETE(db).FROM(LogTable).WHERE(LogTable.account_id == 42)

# To wipe every row, opt in with cygnet.all.
await cygnet.DELETE(db).FROM(LogTable).WHERE(cygnet.all)

# Cross-table DELETE: USING references other tables; the join condition
# lives in WHERE.  PG's syntactic mirror of UPDATE … FROM.
await (
    cygnet.DELETE(db)
    .FROM(LogTable)
    .USING(AccountTable)
    .WHERE(
        (LogTable.account_id == AccountTable.id)
        & (AccountTable.name == "Fred")
    )
)

# RETURNING gives back the deleted rows.
deleted = await (
    cygnet.DELETE(db)
    .FROM(LogTable)
    .WHERE(LogTable.account_id == 42)
    .RETURNING(LogTable.id, LogTable.message)
)
```

For "drop every row" workflows, `cygnet.TRUNCATE` is faster (acquires
a stronger lock and resets sequences):

```python
await cygnet.TRUNCATE(db, LogTable)
await cygnet.TRUNCATE(db, LogTable, AccountTable, cascade=True)
```

### ON CONFLICT — explicit conflict handling

For finer control than `save()`, the INSERT builder exposes PG's full
`ON CONFLICT` family.  Currently scoped to single-row `VALUES(obj)`;
bulk + INSERT…SELECT variants will land in a follow-up.

```python
# Skip the row if it conflicts with any unique constraint.
# Returns None on skip; the object's PK is left unset.
await (
    cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
    .ON_CONFLICT_DO_NOTHING()
)

# Skip if conflict on a specific column / set of columns.
await (
    cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
    .ON_CONFLICT(AccountTable.email).DO_NOTHING()
)

# Or skip if a named constraint fires.
await (
    cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
    .ON_CONFLICT_CONSTRAINT("uq_accounts_email").DO_NOTHING()
)

# DO UPDATE: rewrite the existing row with literal kwarg values.
await (
    cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
    .ON_CONFLICT(AccountTable.email)
    .DO_UPDATE(name="Updated", email="new@example.com")
)

# DO UPDATE with an expression: SQL expressions render in place (as in
# UPDATE … SET), so an upsert counter works.
@dataclasses.dataclass
class Counter:
    id: Annotated[str, cygnet.AppKey]
    n: int

CounterTable = cygnet.Table(Counter)

await (
    cygnet.INSERT(db).INTO(CounterTable).VALUES(Counter(id="hits", n=1))
    .ON_CONFLICT(CounterTable.id)
    .DO_UPDATE(n=CounterTable.n + 1)
)

# DO UPDATE FROM EXCLUDED: rewrite the existing row with the values
# the new row tried to insert.  This is what save() does internally.
await (
    cygnet.INSERT(db).INTO(AccountTable).VALUES(acc)
    .ON_CONFLICT(AccountTable.email)
    .DO_UPDATE_FROM_EXCLUDED(AccountTable.name, AccountTable.email)
)

# DO UPDATE … WHERE: update the conflicting row only where the condition
# holds; otherwise the row is left alone.  EXCLUDED (the row the INSERT
# proposed) is referenced with cygnet.lit.
await (
    cygnet.INSERT(db).INTO(CounterTable).VALUES(Counter(id="hits", n=7))
    .ON_CONFLICT(CounterTable.id)
    .DO_UPDATE_FROM_EXCLUDED(CounterTable.n)
    .WHERE(CounterTable.n < cygnet.lit("EXCLUDED.n"))
)
```

`WHERE` on an INSERT is accepted only right after `DO_UPDATE` /
`DO_UPDATE_FROM_EXCLUDED`, and only once (combine conditions with `&`);
anywhere else it raises `TypeError`, since INSERT itself has no WHERE
clause.  Its parameters are numbered after the `SET` values.

This differs from `SELECT`, `UPDATE` and `DELETE`, where repeated `WHERE`
calls are ANDed together: a second `WHERE` after `DO_UPDATE` raises
`ValueError` instead.

When `DO NOTHING` skips a row, or a `DO UPDATE … WHERE` condition is
false, `INSERT … RETURNING` returns no rows and the awaited builder
yields `None`.  These are the *only* cases where an empty `RETURNING`
is treated as a normal outcome — without `ON_CONFLICT`, an empty
`RETURNING` still raises (the same silent-failure guard as before).

A conflict target needs an action: `ON_CONFLICT(...)` or
`ON_CONFLICT_CONSTRAINT(...)` without `DO_NOTHING` / `DO_UPDATE` /
`DO_UPDATE_FROM_EXCLUDED` raises `ValueError` when rendered.  Target and
`DO_UPDATE_FROM_EXCLUDED` columns must belong to the `INTO` table.

### save() — upsert

```python
# New object (DBKey + None) -> INSERT ... RETURNING, pk populated
acc = Account(id=None, name="Fred", email="fred@example.com")
await cygnet.save(db, acc)

# Existing object -> INSERT ... ON CONFLICT DO UPDATE
acc.name = "Frederick"
await cygnet.save(db, acc)
```

`save()` is DEFAULT-aware (matches `INSERT` and `create()` since 2026-05-22):
a field whose in-memory value is `None` and whose column has a schema
`DEFAULT` is omitted from both the `INSERT` column list and the `DO UPDATE
SET` clause, then refreshed via `RETURNING`.  Consequences:

- New row (no conflict): the schema `DEFAULT` fires (e.g. `now()` for
  `created_at`), and `obj.created_at` is patched with the populated value.
- Existing row (conflict): the `DEFAULT`ed column is *not* touched by the
  `UPDATE` — the existing value is preserved — and `RETURNING` still
  refreshes `obj` to match the DB row.
- Explicit override: a non-`None` value is always written through, so the
  app can override the `DEFAULT` when it wants to.

In other words, `obj.created_at = None` is now a signal to "leave the DB's
value alone"; use `UPDATE` if you need to write a literal NULL to a
`DEFAULT`ed column.  Only the omitted columns are read back: a column
that was sent is not re-read, so a value changed by a trigger or a
generated column is not reflected on `obj`.  Adapters that don't implement the optional
`column_defaults` protocol method (e.g. `FakeDB`) see the historical
shape: every field emitted, no `RETURNING`.

For surgical updates of individual columns, use `UPDATE`.

### get() — fetch by primary key

```python
acc = await cygnet.get(db, AccountTable, id=42)  # Account | None
```

### create() — INSERT without ON CONFLICT

```python
# Equivalent to INSERT … RETURNING; duplicate-key violations propagate
# from the database rather than being silently upserted.  Use this when
# you want the database to tell you "this already existed" loudly.
acc = await cygnet.create(db, Account(id=None, name="Fred", email="f@x.com"))
```

### Foreign keys and FOLLOW

Annotate a field with `cygnet.ForeignKey(Target)` to declare a foreign
key.  Cygnet validates the reference at introspection time (target must
be a dataclass with a PK; types must match) and uses it to power
`FOLLOW` / `LEFT_FOLLOW` and `cygnet.follow`:

```python
@dataclasses.dataclass
@cygnet.table("log_entries")
class LogEntry:
    id: Annotated[int, cygnet.DBKey]
    account_id: Annotated[int, cygnet.ForeignKey(Account)]
    message: str

LogTable = cygnet.Table(LogEntry)

# FOLLOW is an INNER JOIN with the FK condition spelled out for you.
# Returns tuples of (LogEntry, Account):
rows = await cygnet.SELECT(db).FROM(LogTable).FOLLOW(LogTable.account_id)

# LEFT_FOLLOW for the outer-join variant; the right side is None when
# the FK is NULL or the target row is missing.
rows = await cygnet.SELECT(db).FROM(LogTable).LEFT_FOLLOW(LogTable.account_id)

# Load a single related object on demand (returns Account | None).
log = await cygnet.get(db, LogTable, id=1)
account = await cygnet.follow(db, log, LogTable.account_id)

# Following an FK for a whole list?  Don't loop cygnet.follow — that is N
# round-trips (the classic N+1).  cygnet.follow_many does it in ONE query
# (WHERE pk = ANY($1)) and returns the targets aligned to the inputs:
logs = await cygnet.SELECT(db).FROM(LogTable)
accounts = await cygnet.follow_many(db, logs, LogTable.account_id)
# accounts[i] is logs[i]'s Account — or None if the FK is NULL or the row
# is missing.  Objects sharing an FK value share the returned instance.
```

`FOLLOW` needs `FROM` first. When the target table is already in the query
(a self-referencing FK such as `Node.parent_id`, or a second FK to the same
table), `FOLLOW` joins it under the alias `<table>_<fk column>`, so
`FROM(NodeTable).FOLLOW(NodeTable.parent_id)` emits
`INNER JOIN nodes AS nodes_parent_id`. To filter on the followed row, build
the matching proxy: `parent = NodeTable.AS("nodes_parent_id")`, then
`WHERE(parent.label == "root")`. When the generated alias needs quoting
(for example a mixed-case table name, whose alias is `"Nodes_parent_id"`),
`AS()` must be given the quoted form, exactly as it renders:
`NodeTable.AS('"Nodes_parent_id"')`. A non-proxy argument to `FOLLOW`,
`cygnet.follow` or `cygnet.follow_many` raises `TypeError`.

`ForeignKey(target)` always references the target's primary key —
composite PKs aren't supported. The target must be the class itself: a
string such as `ForeignKey("Account")` is rejected with a `TypeError`. For a
forward or self reference, make the annotation lazy with `from __future__
import annotations` (Python 3.12/3.13; 3.14 defers evaluation by default)
and write the class name unquoted.

Against real PostgreSQL the per-query round-trip dominates read cost, so
collapsing N lookups into one is the high-leverage win — prefer
`follow_many` over a `follow` loop. For an arbitrary batch-by-key fetch
(not via a declared FK), the same one-query shape is
`WHERE T.id == cygnet.arrays.any([...])` (here and below, `T` stands for any
table proxy that has the column shown), which binds the whole list as a
single array parameter (no `IN`-list length limit). For large scans that
you consume row-by-row rather than re-associate, use `.stream()` (a
server-side cursor) instead of buffering the whole result.

### Subquery predicates: EXISTS / IN

A `SelectBuilder` is itself an SQL expression — it renders as a
parenthesised inline subquery wherever an expression is expected.
That makes `EXISTS`, `IN (SELECT …)`, and scalar subqueries work
without any extra builder methods:

```python
# EXISTS — is there at least one matching row?  Correlated subqueries
# reference outer-query columns directly (no LATERAL needed).
any_log = (
    cygnet.SELECT(db, cygnet.lit("1"))
    .FROM(LogTable)
    .WHERE(LogTable.account_id == AccountTable.id)
)
authors = await (
    cygnet.SELECT(db).FROM(AccountTable).WHERE(cygnet.exists(any_log))
)

# NOT EXISTS — anti-join idiom.  ~cygnet.exists(b) works too;
# both render as `NOT EXISTS (…)` (not `NOT (EXISTS …)`).
silent = await (
    cygnet.SELECT(db).FROM(AccountTable).WHERE(cygnet.not_exists(any_log))
)

# IN (subquery) — uses cygnet.op since `in` isn't a Python overload.
active_ids = (
    cygnet.SELECT(db, AccountTable.id)
    .FROM(AccountTable)
    .WHERE(AccountTable.email == "fred@example.com")
)
fred_logs = await (
    cygnet.SELECT(db)
    .FROM(LogTable)
    .WHERE(cygnet.op(LogTable.account_id, "IN", active_ids))
)

# Scalar subquery in the SELECT list — the builder is rendered directly.
log_count = (
    cygnet.SELECT(db, cygnet.fn("count")(cygnet.lit("*")))
    .FROM(LogTable)
    .WHERE(LogTable.account_id == AccountTable.id)
)
rows = await cygnet.SELECT(db, AccountTable.name, log_count).FROM(AccountTable)
```

`$N` parameter numbering threads correctly through the inner-then-outer
pieces.

### Row values: composite comparisons and keyset pagination

`cygnet.row(...)` builds SQL's row constructor — `(a, b)` — which compares
against another row as a single unit. Compare it with a tuple, with another
row, or use `cygnet.in_` for membership:

```python
# (log_entries.account_id, log_entries.message) = ($1, $2)
cygnet.SELECT(db).FROM(LogTable).WHERE(
    cygnet.row(LogTable.account_id, LogTable.message) == (1, "boot")
)

# Membership against a list of tuples — one predicate, one round-trip.
# (a, b) IN (($1, $2), ($3, $4))
cygnet.SELECT(db).FROM(LogTable).WHERE(
    cygnet.in_(
        cygnet.row(LogTable.account_id, LogTable.message),
        [(1, "boot"), (2, "halt")],
    )
)
```

Row comparison is **lexicographic**, not element-wise — which is what makes
it the right tool for keyset pagination over a multi-column sort. Given
rows `(1,'x') (1,'y') (2,'x') (2,'y')`, the row form matches `(2,'x')` and
`(2,'y')`, while the tempting `(a > 1) & (b > 'y')` matches *nothing*:

```python
# Resume after the last row of the previous page.  PG can drive this
# straight from an (account_id, id) index.
page = await (
    cygnet.SELECT(db).FROM(LogTable)
    .WHERE(cygnet.row(LogTable.account_id, LogTable.id) > (last.account_id, last.id))
    .ORDER_BY(LogTable.account_id, LogTable.id)
    .LIMIT(50)
)
```

`cygnet.in_` also takes a scalar left operand (`cygnet.in_(T.id, [1, 2, 3])`
→ `T.id IN ($1, $2, $3)`), but for a single column prefer
`T.id == cygnet.arrays.any([...])`: it binds the whole list as *one* array
parameter, so the SQL text stays constant no matter how long the list gets.
An `IN`-list's text grows with the number of values, which means PostgreSQL
(and asyncpg's statement cache) re-plans once per distinct batch size. For
`IN (SELECT …)` use `cygnet.op(col, "IN", subquery)` — a subquery needs no
parameterisation, so it isn't `in_`'s job.

`cygnet.in_` is deliberately strict about its value list, because every
shape it rejects is one that would otherwise produce a *silently wrong*
query rather than an error. It refuses an empty sequence (PostgreSQL has no
`IN ()`), a bare string, a set/dict/generator (no dependable order — and a
dict would bind its **keys**), a value whose arity doesn't match the row,
and any value containing `None`. That last one matters: `IN` compares with
`=`, and nothing equals NULL, so `(a, b) IN ((NULL, 'z'))` returns **zero
rows** even when exactly that row exists. The comparison operators refuse the
same operand for the same reason (see below), so the two surfaces agree.

Five edges worth knowing:

- **A `None` *inside* the compared value is refused**, on all six comparison
  operators, the same way `cygnet.in_` refuses it — `row(a, b) == (None, "z")`
  raises rather than emitting a predicate that silently finds nothing.
  Nothing compares equal to NULL, so `(a, b) = ($1, $2)` with a NULL bound
  evaluates to NULL, not to a match, for exactly the row you were looking
  for. (The ordering operators and `!=` are subtler rather than safer: a row
  comparison stops at the first decisive pair, so `(3,'x') > (2,NULL)` is
  true while `(1,'x') > (2,NULL)` is false. "Defined only when the data
  happens to decide it early" is not a rule worth relying on, so all six
  refuse.) There is
  no row-level rewrite to reach for: `(a, b) IS NULL` means something else
  (below), and `a IS NOT DISTINCT FROM $1 AND …` stops being a row comparison
  and can no longer be driven from a multi-column index. Test that column
  separately with `is_null()`.
- `cygnet.row(a, b) == None` — the *whole* operand, not a member — renders
  `(a, b) IS NULL`, following the same `None` → `IS NULL` rewrite every Cygnet
  comparison gets. Careful: PG reads that as "**every** member is null", not
  "the row is null" — a row with one null member does not match.
- `!= None` renders `IS NOT NULL`, which is **not** the complement of the
  above. It is true only when every member is non-null, so a half-null row
  satisfies neither `== None` nor `!= None`. Use `~(row(...) == None)` if you
  want the actual negation.
- **Nested rows** (`row(row(a, b), c)`) are refused against bound values, and
  fail with an error saying so. PostgreSQL cannot infer a parameter's type
  inside a nested row constructor — `((a,b),c) = (($1,$2),$3)` won't even
  prepare — so Cygnet rejects the shape rather than emit SQL no server will
  run. Nesting against *columns* binds nothing and stays legal, but note it
  becomes a composite-type comparison, in which PG treats NULLs as equal.
- **There's a hard ceiling on list length — and the practical one is much
  lower.** PostgreSQL's wire protocol caps a statement at 65535 bound
  parameters, and `in_` raises `ValueError` if its own value list alone would
  exceed that, counting the parameters actually bound rather than assuming
  `len(values) * k`. Passing that check is a lower bound, not a promise the
  query runs: the rest of the statement shares the same budget, asyncpg caps
  a statement at 32767 arguments (so Cygnet's asyncpg adapter halves the
  ceiling), and — the one that actually bites — a **row**-valued `IN` list is
  rewritten by the parser into a nested `OR`, one level per element, which
  exhausts `max_stack_depth` well under ten thousand elements. On PG 16.13
  at the default
  2 MB, 7000 pairs work and 10000 fail with `stack depth limit exceeded`.
  That threshold moves with configuration, so Cygnet can't enforce it; chunk
  composite-key batches at a few thousand rows.

### Row-level locking

```python
# FOR UPDATE — exclusive lock; blocks other locks until commit.
acc = await (
    cygnet.SELECT(db).FROM(AccountTable).WHERE(AccountTable.id == 1)
    .FOR_UPDATE()
)

# Skip rows that someone else has locked — the queue-worker pattern.
batch = await (
    cygnet.SELECT(db).FROM(LogTable)
    .ORDER_BY(LogTable.id)
    .LIMIT(10)
    .FOR_UPDATE(skip_locked=True)
)

# Restrict the lock to specific tables in a join with `of=`.
rows = await (
    cygnet.SELECT(db).FROM(AccountTable)
    .JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
    .FOR_UPDATE(of=AccountTable)            # lock accounts only
)

# FOR SHARE — shared lock; allows concurrent reads, blocks writes.
await cygnet.SELECT(db).FROM(AccountTable).WHERE(...).FOR_SHARE()
```

Both verbs accept `nowait=True` (fail immediately if any row is locked)
and `skip_locked=True` (silently skip locked rows; mutually exclusive
with `nowait`).  The rarer modes ride as flags:
`FOR_UPDATE(no_key=True)` → `FOR NO KEY UPDATE`,
`FOR_SHARE(key=True)` → `FOR KEY SHARE`.

### Inspecting SQL without executing

Every builder exposes `.sql()`, returning the rendered SQL plus the
parameter list — same validation as `await`, but no round trip:

```python
sql, params = (
    cygnet.SELECT(db, AccountTable.name)
    .FROM(AccountTable)
    .WHERE(AccountTable.id == 1)
    .sql()
)
# sql == "SELECT accounts.name FROM accounts WHERE (accounts.id = $1)"
# params == [1]
```

`UPDATE` / `DELETE` `.sql()` calls run the same WHERE-required
validation as execution, so the safety rail isn't bypassable through
inspection.

### Functions and operators

The snippets from here through the full-text and DISTINCT examples use `T`
for "any table proxy that has the columns shown"; the other examples use the
models defined above (`AccountTable`, `LogTable`) or the small models they
define in place.

```python
import cygnet.functions as f
from datetime import datetime
from decimal import Decimal

@dataclasses.dataclass
class Order:
    id: Annotated[int, cygnet.DBKey]
    amount: Decimal
    created_at: datetime

OrderTable = cygnet.Table(Order)

# Aggregates
total = await cygnet.SELECT(db, f.count(), f.sum(OrderTable.amount)).FROM(OrderTable)

# COUNT(*) is the empty-args form
rows = await cygnet.SELECT(db, f.count()).FROM(AccountTable)

# In WHERE / HAVING via comparison overloads
busy = await (
    cygnet.SELECT(db, AccountTable.name)
    .FROM(AccountTable)
    .GROUP_BY(AccountTable.name)
    .HAVING(f.count() > 1)
)

# Anything not curated is reachable via cygnet.fn(name)
await cygnet.SELECT(db, cygnet.fn("date_trunc")("day", OrderTable.created_at)).FROM(OrderTable)
```

For inline operators (`ILIKE`, `~~`, `@@`, etc.) use `cygnet.op` /
`cygnet.ops` / `cygnet.is_null` / `cygnet.is_not_null`. For raw SQL
fragments, `cygnet.lit("...")`. **Operator and function names are
trusted strings** — never pass user input as an operator or function
name.

Comparing a column to `None` is NULL-safe: `T.col == None` renders
`col IS NULL` and `T.col != None` renders `col IS NOT NULL` — so a value that
is `None` at runtime does the right thing instead of silently matching no rows.
`cygnet.is_null(col)` / `cygnet.is_not_null(col)` are the explicit equivalents.

`cygnet.op` has three arities:

```python
# 3-arg: one-shot infix predicate
.WHERE(cygnet.op(T.name, "ILIKE", "%fred%"))

# 2-arg: prefix operator (NOT, EXISTS-style)
.WHERE(cygnet.op("NOT", T.active == True))

# 1-arg: factory — bind the operator once, reuse the callable.
# Idiomatic when the same non-standard operator appears repeatedly:
ILIKE = cygnet.op("ILIKE")
.WHERE(ILIKE(T.name, "%fred%") | ILIKE(T.email, "%fred%"))
```

The 1-arg form is a closure capturing the operator string and
returning a `(left, right) -> Predicate` callable.  Operands are
still parameterised; only the operator string is interpolated
verbatim — same trusted-string rule as the other arities.

### JSONB, arrays, and full-text search

Three curated submodules wrap the most common PG-native operators
and functions. Each is a thin layer over `cygnet.op` / `cygnet.fn`,
so anything not curated is still reachable directly.

```python
import cygnet.jsonb as jb
import cygnet.arrays as arr
import cygnet.fts as fts

# JSONB — `data ->> 'name' = 'Fred'`, `data @> '{"active": true}'`, etc.
.WHERE(jb.get_text(T.payload, "name") == "Fred")
.WHERE(jb.contains(T.payload, {"active": True}))
.WHERE(jb.has_key(T.payload, "email"))

# Arrays — @>, <@, &&, ANY/ALL, length
.WHERE(arr.contains(T.tags, ["python", "sql"]))
.WHERE(arr.overlaps(T.tags, ["python", "go"]))
.WHERE(T.id == arr.any([1, 2, 3]))               # T.id = ANY($1)
.WHERE(arr.length(T.items) > 0)

# Full-text — to_tsvector / web_query / matches / rank
user_input = "fast database"   # untrusted search text; web_query parses it safely
.WHERE(fts.matches(
    fts.to_tsvector(T.body),
    fts.web_query(user_input)
))
.ORDER_BY(
    fts.rank(fts.to_tsvector(T.body), fts.web_query(user_input)),
    DESC=True,
)
```

For dict-to-JSONB autoadaptation in psycopg, register the dumper
once at startup:

```python
import psycopg
from psycopg.types.json import JsonbDumper
psycopg.adapters.register_dumper(dict, JsonbDumper)
```

### DISTINCT and DISTINCT ON

```python
# Plain DISTINCT — deduplicate every selected row.
await cygnet.SELECT(db, T.country).FROM(T).DISTINCT()

# DISTINCT ON (cols) — PG-specific: keep one row per distinct value of
# the listed columns, picked according to ORDER BY.
await (
    cygnet.SELECT(db, T.country, T.name)
    .DISTINCT_ON(T.country)
    .FROM(T)
    .ORDER_BY(T.country, T.name)   # determines which row wins per country
)
```

An expression that contains a plain value binds a fresh `$N` every time it is
rendered, so repeating it in `GROUP_BY`, `DISTINCT_ON` or `ORDER_BY` does not
match the same expression in the SELECT list:
`date_trunc($1, ts)` in the list and `date_trunc($2, ts)` in `GROUP BY` are
different expressions to PostgreSQL, which rejects the query. Refer to the
SELECT-list entry by ordinal with `cygnet.lit("1")`, or build the expression
from a `cygnet.lit()` constant (`cygnet.lit("'day'")`) so no parameter is bound.

### Set operations

```python
# UNION dedupes; UNION_ALL preserves duplicates.
combined = await (
    cygnet.SELECT(db, A.name).FROM(A)
    .UNION(cygnet.SELECT(db, B.name).FROM(B))
    .ORDER_BY(A.name)                # applies to the COMPOUND result
    .LIMIT(100)
)
# After a set op, ORDER BY takes output columns only: a column proxy renders
# as its bare column name, lit("name") / lit("1") pass through, and other
# expressions raise ValueError (PostgreSQL rejects them there).
# Chains evaluate left to right: a.UNION(b).INTERSECT(c) is (a ∪ b) ∩ c.

# Other set ops: INTERSECT / INTERSECT_ALL / EXCEPT_ / EXCEPT_ALL.
# (EXCEPT_ has a trailing underscore because `except` is a Python keyword.)
diff = await (
    cygnet.SELECT(db, A.name).FROM(A)
    .EXCEPT_(cygnet.SELECT(db, B.name).FROM(B))
)
```

### Streaming large result sets

```python
# `async for ...` instead of `await ...`: rows arrive one at a time
# as the server produces them, so the full result set never lives in
# process memory.
async for entry in (
    cygnet.SELECT(db)
    .FROM(LogTable)
    .WHERE(LogTable.account_id == 42)
    .ORDER_BY(LogTable.id)
    .stream()
):
    process(entry)
```

The db adapter must implement a `stream(sql, params)` method that returns an
async iterator (an async generator works); `PsycopgDB.stream` is the
reference implementation — see
`cygnet/psycopg_db.py`. It uses psycopg's `cursor.stream()` (libpq
single-row mode), which needs no transaction; streaming inside
`cygnet.transaction(db)` works too.

Inside a transaction, wrap the loop in `contextlib.aclosing(...)` (or
exhaust the stream) — this is required, not advice. A bare `break` leaves
cleanup to garbage collection, which runs it in a separate task: your next
statement waits for it (see below), but an error there surfaces only as
"Task exception was never retrieved". Stopping early cancels the query;
inside a transaction, `PsycopgDB` runs the stream under a savepoint and, if
that cancel aborted the transaction, rolls back to it on early exit, so the
rest of the transaction survives. If the enclosing transaction ends up
aborted anyway, `PsycopgDB` raises at `COMMIT` instead of letting
PostgreSQL silently turn it into a `ROLLBACK`.
Outside a transaction a bare `break` is less harmful but still defers
cleanup, so prefer `aclosing` there too.

Cancelling the task that is iterating a stream (or a `KeyboardInterrupt`)
also cancels the query; inside a transaction `PsycopgDB` rolls back to the
stream's savepoint, so the enclosing transaction stays usable. A SQL error
raised by the streamed statement itself still aborts the transaction, as it
would from `execute()`.

While a stream is open it holds the connection. Another statement on the
same `PsycopgDB` waits up to `stream_wait_timeout` seconds (a
`PsycopgDB(conn, stream_wait_timeout=...)` argument; default 5, `None` to
wait indefinitely) for the stream to close, then raises `RuntimeError`
instead of hanging. The wait covers a bare `break`, whose cleanup runs
shortly afterwards; a stream you still hold a reference to must be closed
with `aclosing` or exhausted. Open streams are tracked per connection, so
this holds across several `PsycopgDB` objects wrapping the same connection.

Close every stream before the connection's own `async with` block ends.
psycopg commits (or rolls back) when that block exits, which needs the
connection lock an open stream holds, so a stream still held there makes the
exit hang. When a stream may still be open, call `await db.aclose_streams()`
first: it closes every open stream on the connection, including those opened
through another `PsycopgDB` over it, running each one's savepoint cleanup.

```python
async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
    db = PsycopgDB(conn)
    rows = db.stream("SELECT ...")
    ...
    await db.aclose_streams()  # before the block exits
```

### Window functions

```python
import cygnet.functions as f
from decimal import Decimal

@dataclasses.dataclass
class Employee:
    id: Annotated[int, cygnet.DBKey]
    name: str
    dept: str
    salary: Decimal

EmployeeTable = cygnet.Table(Employee)

# `row_number() OVER (PARTITION BY dept ORDER BY salary DESC)`
rn = f.row_number().OVER(
    partition_by=[EmployeeTable.dept],
    order_by=[(EmployeeTable.salary, "DESC")],
)
rows = await (
    cygnet.SELECT(db, EmployeeTable.name, EmployeeTable.dept, rn)
    .FROM(EmployeeTable)
)

# Aggregates work as windows too
avg_salary = f.avg(EmployeeTable.salary).OVER(
    partition_by=[EmployeeTable.dept]
)

# LAG / LEAD pull from neighbouring rows
prev = f.lag(EmployeeTable.salary, 1).OVER(order_by=[EmployeeTable.id])

# Frames are passed as raw SQL strings (interpolated verbatim — trusted)
running_sum = f.sum(EmployeeTable.salary).OVER(
    order_by=[EmployeeTable.id],
    frame="ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW",
)
```

An `order_by` direction is `ASC` or `DESC`, optionally followed by
`NULLS FIRST` or `NULLS LAST`, matched case-insensitively with whitespace
folded (`"desc nulls last"` works). Anything else — `USING <op>`, a bare
`NULLS FIRST`, any other text — raises `ValueError`, because the direction is
interpolated into the SQL.

The available curated window functions: `row_number`, `rank`,
`dense_rank`, `percent_rank`, `cume_dist`, `ntile`, `lag`, `lead`,
`first_value`, `last_value`, `nth_value`. Anything else reaches via
`cygnet.fn("name")(...).OVER(...)`.

### CTEs (WITH clauses)

```python
# Build the inner SELECT, wrap it in a CTE, then reference it like a table.
active = cygnet.cte(
    "active",
    cygnet.SELECT(db, AccountTable.id, AccountTable.name)
        .FROM(AccountTable)
        .WHERE(AccountTable.id > 100),
)
results = await (
    cygnet.SELECT(db, active.name, LogTable.message)
    .WITH(active)
    .FROM(active)
    .LEFT_JOIN(LogTable, ON=active.id == LogTable.account_id)
)
```

CTE column names are inferred from the inner SELECT's `ColumnProxy`
arguments. For inner SELECTs that use opaque expressions
(`cygnet.fn`, `cygnet.lit`, …), pass `columns=[…]` explicitly:

```python
counts = cygnet.cte(
    "counts",
    cygnet.SELECT(db, AccountTable.id, cygnet.fn("count")(LogTable.id))
        .FROM(AccountTable)
        .LEFT_JOIN(LogTable, ON=AccountTable.id == LogTable.account_id)
        .GROUP_BY(AccountTable.id),
    columns=["id", "n"],
)
```

Either way the names are rendered as the CTE's column list
(`WITH counts(id, n) AS (…)`), so they are the names PostgreSQL uses.
Inferred names are the fields' attribute names: a field `user_name`
declared with `Column("uname")` appears as `cte.user_name`. Column names must be Python
identifiers that don't start with `_` or collide with the CTE's own
attributes; rename with `columns=[…]`. The reserved names are `table_name`,
`sql_table`, `pk`, `fields`, `cls` and `row_builder` (plus `anchor` and `step`
on a recursive CTE). If an inferred name is one of those (a model field
called `pk`, say), pass `columns=[…]` with different names; the column list
renames the inner columns by position.
A bare `SELECT(db).WITH(c).FROM(c)` returns namedtuples.

`UPDATE` and `DELETE` take `.WITH()` too, so `UPDATE … FROM(cte)` and
`DELETE … USING(cte)` work.

Multiple CTEs compose, either via repeated `.WITH()` or in one call:

```python
.WITH(active, recent)
.WITH(active).WITH(recent)
```

Recursive CTEs require explicit columns (so the recursive step can
reference them) and an anchor + step assigned after construction:

```python
counter = cygnet.recursive_cte("counter", columns=["n"])
counter.anchor = cygnet.SELECT(db, cygnet.lit("1"))
counter.step = (
    cygnet.SELECT(db, counter.n + 1)
    .FROM(counter)
    .WHERE(counter.n < 10)
)

rows = await cygnet.SELECT(db, counter.n).WITH(counter).FROM(counter)
# [(1,), (2,), …, (10,)]
```

When a recursive CTE appears in a `WITH(…)` list, the rendered SQL
uses `WITH RECURSIVE` for the whole list (PG's syntax requirement).
Anchor and step are joined with `UNION ALL`; pass
`recursive_cte(..., union=True)` for `UNION`, which discards repeated
rows and so stops a traversal over cyclic data.

### Transactions

```python
async with cygnet.transaction(db) as tx:
    await cygnet.INSERT(tx).INTO(AccountTable).VALUES(acc)
    await cygnet.INSERT(tx).INTO(LogTable).VALUES(entry)
# commits on clean exit, rolls back on exception
```

Nested `transaction` blocks transparently use `SAVEPOINT`:

```python
async with cygnet.transaction(db) as tx:
    await cygnet.save(tx, acc)
    async with cygnet.transaction(tx) as tx2:   # SAVEPOINT
        await cygnet.save(tx2, risky_entry)      # RELEASE or ROLLBACK TO
```

> **Concurrency caveat.** `cygnet.transaction` toggles a `_in_transaction`
> flag on the db handle to detect nesting, and that flag is **not** task-local.
> A single db connection must not be shared across concurrent asyncio tasks.
> psycopg connections are themselves not task-safe, so the recommended
> pattern is one connection per task — typically by acquiring from a pool
> inside each task. Fresh connections must start with `_in_transaction = False`.
>
> Cygnet actively detects cross-task misuse: the outermost
> `__aenter__` records the owning `asyncio.current_task()` on the db,
> and a nested `__aenter__` from a different task raises `RuntimeError`
> rather than silently SAVEPOINTing inside the other task's
> transaction. The guard is best-effort — it only fires when the outer
> layer uses `cygnet.transaction` rather than an externally-managed
> `BEGIN`.

## Annotations

| Annotation | Meaning |
|---|---|
| `cygnet.DBKey` | Primary key assigned by the database (`SERIAL` / `IDENTITY`). Omitted on `INSERT` when `None`; populated via `RETURNING`. Incompatible with `frozen=True`. May be annotated `int` or `int \| None` — the latter is the more precise spelling, since the attribute is `None` until the `INSERT` returns, and a foreign key typed `int` matches it either way. |
| `cygnet.AppKey` | Primary key assigned by the application (e.g. UUID). Must never be `None`. |
| `cygnet.Column("col_name")` | Override the column name for a field. |
| `cygnet.ForeignKey(Target)` | Mark a field as a foreign key referencing `Target`'s primary key. Enables `FOLLOW` / `LEFT_FOLLOW` join sugar and `cygnet.follow()`. Composite PKs are not supported. |
| `@cygnet.table("table_name")` | Override the table name for a dataclass (default: `classname.lower() + "s"`). |

Column and table names are double-quoted in the generated SQL whenever
PostgreSQL would not read them back unchanged: anything that is not
lowercase `[a-z_][a-z0-9_]*`, and every PostgreSQL 18 reserved, column-name
or type/function-name keyword (`order`, `user`, `time`, `left`). This is
the same rule as PostgreSQL's `quote_ident()`: unreserved keywords such as
`name` or `value`, and ordinary snake_case names, are emitted bare. So `Column("order")`,
`Column("MixedCase")`, `@cygnet.table("order")` and
`@cygnet.table("My Table")` all work, and quoted names are case-sensitive as
written: `Column("MixedCase")` matches only a column created as
`"MixedCase"`, and a mixed-case attribute name used as the default column
name no longer folds to lowercase. `@cygnet.table` splits on `.` to allow a
schema (`"public.users"`), so a table name cannot contain a literal dot.
Pass names bare: an empty name or an already-quoted name
(`Column('"order"')`, `@cygnet.table('"Users"')`) raises `ValueError` at
definition time.

## The db object

CYGNET does not manage connections. Pass any object that conforms to
`cygnet.DBAdapter` — a `@runtime_checkable` Protocol declared in
`cygnet/expression.py` and re-exported at the package root. Required
members:

```python
class DBAdapter(Protocol):
    _in_transaction: bool        # False on fresh adapter; toggled by cygnet.transaction
    _transaction_task: Any       # Cygnet-managed task-locality stash; init to None

    async def execute(self, sql: str, params: list | None = None) -> list[tuple]: ...
    async def execute_one(self, sql: str, params: list | None = None) -> tuple | None: ...
```

Optional methods (duck-typed via `hasattr`, not on the Protocol):

```python
# Only required for SelectBuilder.stream():
def stream(self, sql: str, params: list | None = None) -> AsyncIterator[tuple]: ...  # an async generator function also fits

# Only required for DEFAULT-aware INSERT codegen (None-valued columns
# with a schema DEFAULT omitted from INSERT, refreshed via RETURNING):
async def column_defaults(self, table_name: str) -> set[str]: ...
```

Because `DBAdapter` is `runtime_checkable`, custom adapters can
verify conformance with a plain `isinstance(my_db, cygnet.DBAdapter)`
check before shipping. The reference `PsycopgDB` adapter implements
both required AND both optional methods.

An adapter that rewrites placeholder syntax (for example `$N` to `%s`) must
leave two kinds of text alone: the payload of `cygnet.lit()`, and rendered
identifiers, whose text can itself contain `%` or `$N` (`Column("pct%")` and
`Column("cost$1")` render as `"pct%"` and `"cost$1"`). Both reference adapters pass the SQL through unchanged.

### Reference psycopg3 adapter

Install with the `[psycopg]` extra (see [Installation](#installation)),
then:

```python
import psycopg
from cygnet.psycopg_db import PsycopgDB

conn = await psycopg.AsyncConnection.connect("postgresql://...", autocommit=True)
db = PsycopgDB(conn)
accounts = await cygnet.SELECT(db).FROM(AccountTable)
```

The connection must use `autocommit=True`: `cygnet.transaction()` issues
its own `BEGIN`/`COMMIT`, and without autocommit psycopg holds every
statement in an implicit transaction, so writes outside
`cygnet.transaction()` are lost on close. `PsycopgDB` emits a
`RuntimeWarning` for a non-autocommit connection.

`PsycopgDB` runs statements on psycopg's `AsyncRawCursor` (psycopg 3.2 or
later), which sends Cygnet's `$N` placeholders to the server unchanged, so
`%` operators and `$1` inside literals need no escaping. (A
`cursor_factory` set on the connection is not used.) It implements all
the required members and both optional methods (including `stream()` via
libpq single-row mode), and tracks `_in_transaction` for `cygnet.transaction()`.

Importing `cygnet.psycopg_db` without the extra installed raises a
clear `ImportError` pointing at the install command — Cygnet's core
itself stays driver-free, so a project shipping a custom adapter
never pulls psycopg.

### Reference asyncpg adapter

Install with the `[asyncpg]` extra (see [Installation](#installation)),
then:

```python
import asyncpg
from cygnet.asyncpg_db import AsyncpgDB

conn = await asyncpg.connect("postgresql://...")
db = AsyncpgDB(conn)
accounts = await cygnet.SELECT(db).FROM(AccountTable)
```

`AsyncpgDB` satisfies the same `DBAdapter` protocol as `PsycopgDB`.
asyncpg speaks libpq's native `$N` placeholders — exactly what Cygnet
emits — so there's no `$N`→`%s` translation. This is a first cut: it
implements the two required methods but neither optional one (`stream()`
nor `column_defaults()`), so a `None`-valued non-PK field of an object with
a schema `DEFAULT` is inserted as an explicit NULL rather than letting the
`DEFAULT` fire — a SERIAL/`DBKey` primary key is unaffected. The
rationale is in **[THEORY.md](THEORY.md)**.

### Connection pooling

```python
from psycopg_pool import AsyncConnectionPool
from cygnet.psycopg_db import PsycopgDB

pool = AsyncConnectionPool("postgresql://...")
await pool.open()

async def handler(...):
    # One connection per task — never share a PsycopgDB across
    # concurrent tasks, since `_in_transaction` is per-instance and
    # not task-local.
    async with pool.connection() as conn:
        db = PsycopgDB(conn)
        async with cygnet.transaction(db):
            await cygnet.save(db, obj)
```

### Strict typing & IDE autocomplete

Out of the box, `cygnet.Table(Account)` returns `TableProxy[Account]`,
so `cygnet.get(db, AccountTable, id=1)` correctly types as
`Account | None`. What mypy *can't* infer without help is the per-field
shape: `AccountTable.name` resolves to `ColumnProxy` (effectively
`Any`), so a typo like `AccountTable.nmae` doesn't error at type-check
time and IDEs don't autocomplete attribute names.

For projects that want strict typing, `cygnet.stubs` generates a
hand-pasteable `TYPE_CHECKING` block:

```bash
$ python -m cygnet.stubs myapp.models
```

Output (paste into `myapp/models.py`, replacing the original
`XTable = cygnet.Table(X)` lines):

```python
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cygnet import ColumnProxy, TableProxy

    class _AccountTable(TableProxy[Account]):
        id: ColumnProxy[int]
        name: ColumnProxy[str]
        email: ColumnProxy[str]

    AccountTable: _AccountTable
else:
    import cygnet
    AccountTable = cygnet.Table(Account)
```

Mypy now sees `AccountTable.name` as `ColumnProxy[str]`; runtime is
unchanged. Regenerate after schema changes. The output doesn't import your
models or column types — paste it into the module that already defines or
imports them — and classes defined inside a function aren't supported.
Aliased proxies (`UA = UT.AS("u2")`) are reproduced as
`cygnet.Table(U).AS('u2')`. Proxies the module only imports are left out;
generate the stubs for the module that defines them.

### PG type adapters

psycopg3 handles most PG types natively (`uuid.UUID`, `decimal.Decimal`,
`datetime.datetime`/`date`/`time`, arrays of those, etc.). A few types
need one-line registration at app startup:

```python
import psycopg
from psycopg.types.json import JsonbDumper

# Plain Python dicts -> JSONB (Cygnet.jsonb helpers expect this).
psycopg.adapters.register_dumper(dict, JsonbDumper)
```

For ranges (`int4range`, `tstzrange`, …), psycopg provides `Range` and
`DateTimeTzRange` etc. as native Python types; no extra registration
needed. See psycopg3's docs for the full list.

## Design principles

No magic — no base class, no metaclass, no implicit queries; you call it, it
runs. SQL keywords are uppercase methods, Python utilities are lowercase,
PostgreSQL-specific features are used directly, and you bring your own
connection and transaction lifecycle. The reasoning behind each of these — and
the alternatives that were rejected — is in **[THEORY.md](THEORY.md)**.

## Development

Development requires [`uv`](https://docs.astral.sh/uv/) as the package
manager — install it via your platform's package manager (Homebrew /
apt / `pipx install uv`) before the steps below. `just bootstrap`
runs `uv sync --group dev` which honours the checked-in `uv.lock` for
reproducible installs.

```
just bootstrap       # create .venv via uv sync, install dev dependencies (locked)
just check           # fmt + lint + typecheck + unit tests
just test-integration  # integration tests against CYGNET_TEST_DSN (env or .env)
just test-all        # full suite; starts Docker PostgreSQL (see below)
just pg-psql         # open psql against the test container
```

The pytest configuration turns `ResourceWarning` and unraisable-exception
warnings into errors, so a test (or bench fixture) that leaks an event loop,
socket or connection fails rather than printing a warning.

`just test-all` starts its own Docker PostgreSQL and exports its own
`CYGNET_TEST_DSN`, ignoring any `.env`. To run the integration tests against
your own database instead, use `just test-integration` with `CYGNET_TEST_DSN`
set (the `justfile` loads a `.env` file; copy `.env.example` to `.env`). It
must be URL form,
`postgresql://user:password@host:port/dbname`: asyncpg rejects
keyword/value DSNs (`host=… dbname=…`), so the asyncpg tests would fail
even though psycopg accepts them. Integration tests are skipped when it is
unset.

The checked-in `.python-version` pins local runs to Python 3.12, the
`requires-python` floor, so `uv run` matches a CI interpreter even when a
newer Python is installed. This matters most against 3.14, whose lazy
annotations (PEP 649) let a forward reference pass that fails on 3.12.

CI does not run on push or pull request. Run `just check` before pushing;
the full pipeline (unit tests on Python 3.12–3.14, integration tests on
PostgreSQL 14–18 plus a Python 3.14 / PostgreSQL 18 leg, build, audit,
benchmarks) is dispatched by hand — `gh workflow run ci.yml --ref main`
after a block of work lands, or `--ref <branch>` to check a branch first.
Coverage from every unit and integration leg is combined into a single
report in the `coverage` job's summary; a local `just check` covers the
unit suite only, so it shows the psycopg adapter (`psycopg_db.py`) at 0%.

## Benchmarks

The `bench/` suite tracks Cygnet's performance over time (advisory in
CI — never blocks merge) and gives a feel for ORM overhead vs total
wall time.

```
just bootstrap-bench    # one-time: install pytest-benchmark + Django + SQLAlchemy
just bench              # render + overhead benchmarks (no DB, ~5s)
just bench-e2e          # end-to-end against a fresh Docker PG (~30s)
just bench-all          # everything, JSON output for CI artifact
```

Three layers of measurement, each focused on a different cost:

- **`bench/test_render.py`** — pure SQL generation against `FakeDB`.
  Sub-microsecond per call; isolates the cost of building the AST and
  rendering it to a string.
- **`bench/test_overhead.py`** — full Cygnet path through `FakeDB`,
  including row-to-object hydration. Catches regressions in the
  executor and mapper.
- **`bench/test_e2e.py`** — real PG via `PsycopgDB`. Total wall time
  including round-trip.

CI runs all three whenever the pipeline is dispatched, uploads the JSON
as an artifact, and posts a summary table in the job output. (The
pipeline is run by hand — `gh workflow run ci.yml --ref <branch>` —
rather than on every push or PR.) Regressions are
informational; the job is `continue-on-error: true` so a noisy
benchmark never wedges merging.

When dispatched on a branch other than `main`, the bench job additionally downloads main's
last successful `bench-results` artifact and renders a per-benchmark
delta table in the same step summary. Slowdowns greater than 15%
appear bold; runner-noise-sized changes (±10%) stay plain text. The
comparison gracefully no-ops when no baseline exists yet (first run
after a fresh repo, expired retention, etc.).

### Cross-ORM comparison

`bench/comparison/test_comparison.py` runs the same operations
against the same PG schema through five columns: Cygnet and
SQLAlchemy 2 (async session) each on **both** psycopg and asyncpg,
plus Django (sync ORM). Six operations (bulk INSERT at two batch sizes) ×
five columns = thirty side-by-side benchmarks — isolating two axes at once, ORM
overhead (Cygnet vs SA vs Django) and driver overhead (psycopg vs
asyncpg) within an ORM. The operations: SELECT-by-PK, SELECT-all-100,
a 1000-row JOIN (Cygnet `FOLLOW` / SQLAlchemy join / Django
`select_related`), INSERT one, and bulk INSERT of 50 and of 1000 rows.

Each ORM is benchmarked in its idiomatic mode — Cygnet and SA in
async, Django in sync — so the numbers reflect what real applications
see. SA's connection pool is clamped to a single connection
(`pool_size=1, max_overflow=0`) to match Cygnet's single connection
and Django's per-request connection, so the deltas measure ORM
overhead rather than connection management.

#### Informal results

The median across five internally-consistent runs on an Apple M3 Max,
taken after five discarded warm-up passes (Python 3.13, a local
Dockerised PostgreSQL 18 started with `fsync=off
synchronous_commit=off full_page_writes=off`, single connection, no
pooling; refreshed 2026-12-12). The bulk-INSERT rows reset the table to
its 100-row seed before each measured round, so every batch size — and
every ORM — inserts into the same clean state. **These are informal,
laptop-grade numbers — read them as orders of magnitude, not a benchmark
league table.** Median µs per operation. A cell is set in bold only if
its lead over the runner-up exceeds the run-to-run spread of both cells.

| Operation                       | Cygnet/psycopg | Cygnet/asyncpg | SA/psycopg | SA/asyncpg | Django |
| ------------------------------- | -------------- | -------------- | ---------- | ---------- | ------ |
| SELECT by primary key (1 row)   | 310            | 292            | 453        | 443        | 397    |
| SELECT all (100 rows)           | 329            | 330            | 682        | 686        | 494    |
| JOIN posts→accounts (1000 rows) | 2,445          | 2,433          | 6,547      | 6,467      | 5,886  |
| INSERT one row                  | 291            | 270            | 980        | 967        | 288    |
| Bulk INSERT (50 rows)           | 485            | 518            | 2,330      | 2,175      | 904    |
| Bulk INSERT (1000 rows)         | 3,606          | 3,490          | 24,983     | 20,686     | 9,753  |

No row clears that rule in this refresh: the largest lead over a
runner-up is 6.8% (50-row bulk INSERT), and every lead is smaller than
the spread of the cells it compares (see the first caveat below), so no
cell is bolded.

The honest reading is "Cygnet's overhead is small," not "Cygnet is
fastest." A thin SQL builder *should* sit close to the driver — there's
little between your call and the wire. Cygnet (on either driver) is
fastest-or-tied on every row, where "tied" means within run-to-run spread
(on INSERT one, Django's 288 µs sits within the spread of Cygnet/psycopg's
291 µs and Cygnet/asyncpg's 270 µs). The result that stands out is at scale:
on the **1000-row bulk INSERT**, Cygnet's single multi-row `VALUES`
statement is ~2.7–2.8× faster than Django's `bulk_create` and ~6× faster
than SQLAlchemy's unit-of-work (~5.9× on asyncpg, ~6.9× on psycopg) —
the gap *widens* with batch size, because a per-object ORM pays per
object while Cygnet emits one statement. Within Cygnet, the two drivers
are now within about 7% of each other at every size. The previous
refresh (PostgreSQL 16, before `PsycopgDB` moved to psycopg's
`AsyncRawCursor`) had Cygnet/asyncpg ~1.8× ahead of Cygnet/psycopg on
the 1000-row bulk INSERT; both the server and the adapter changed
between the two measurements, so no single cause is claimed for the gap
closing. The caveats matter as much as the numbers:

- **Read the noisy cells coarsely.** The two Cygnet JOIN cells and the
  50-row bulk Cygnet/psycopg cell ran to ~25–37% run-to-run spread;
  most other cells stayed under ~10%, with the 100-row SELECT and
  1000-row bulk rows the steadiest (~2–9%). Gaps of a few percent
  between neighbouring cells — the two Cygnet drivers on most rows, and
  the SELECT-by-PK cells — are within noise, so don't read fine-grained
  ordering into them.
- **The database is deliberately fast.** `fsync=off`,
  `synchronous_commit=off`, and `full_page_writes=off` on a localhost
  Docker PG make commits nearly free, which *maximises* the visible
  share of ORM overhead. Against a real, durable, networked database
  these per-call gaps shrink to a sliver of total query latency.
- **One connection, no pooling** — these are ORM-overhead numbers, not
  a connection-management comparison.
- **The async tax flatters the sync path (a harness artifact).** Cygnet
  and SA each pay one event-loop entry (`loop.run_until_complete`) *per
  measured op*; Django's sync path pays none. This inflates the async
  ORMs' *absolute* numbers on cheap ops — it's why Django reads as
  competitive on INSERT-one (288 µs) despite issuing the same
  `INSERT … RETURNING`. Even carrying that tax Cygnet/asyncpg edges it
  (270 µs); strip the loop spin and the gap widens. A real async app
  amortises one loop across many awaits.
- **SA's read columns understate Cygnet's lead.** The SA session is
  reused across rounds and the read ops never commit/expire, so
  `Session.get(pk)` serves from the identity map *without SQL* after
  round 1, and `select()` execution skips re-hydrating already-loaded
  rows. SA is doing strictly less work on the read rows. The identity
  map is a real SQLAlchemy feature; Cygnet has no identity map by
  design.
- **SA's writes aren't strictly like-for-like.** Those cases pay
  `AsyncSession` construction + a unit-of-work flush + BEGIN/COMMIT vs
  Cygnet's single autocommit statement; the large SA insert ratios are
  session/UoW idiom, not raw statement cost.
- **The driver axis (asyncpg vs psycopg) is close to flat.** Within
  Cygnet, asyncpg is 3–7% ahead on the single-row read, the
  single-row INSERT and the 1000-row bulk INSERT, ~7% behind on the
  (noisy) 50-row bulk INSERT, and level on the 100-row SELECT and the
  1000-row JOIN. The asyncpg adapter's Approach A converts each asyncpg
  `Record` to a tuple at the boundary (keeping hydration on Cygnet's
  fast positional path), a fixed per-row cost. The previous refresh
  measured asyncpg ~1.5× slower on the 1000-row JOIN and attributed
  that to this cost; in these numbers the two drivers are level on
  that row, inside its noise. See `THEORY.md` for the
  rationale. The SA driver swap is mixed/neutral — its ORM
  machinery dominates the driver.
- **Object richness is a real trade-off, not a measurement error.**
  Cygnet returns inert dataclasses; SA and Django return
  change-tracked instances. Cheaper objects are part of why Cygnet is
  faster.
- **Your hardware will disagree.** Re-run it and see.

Skipped automatically when `CYGNET_TEST_DSN` is unset; reproduce with:

```bash
just bootstrap-bench      # one-time: Django + SQLAlchemy + pytest-benchmark
just bench-all            # spins up a throwaway Docker PG, runs everything
# …or point it at your own database:
CYGNET_TEST_DSN=postgresql://… pytest bench/comparison/ --benchmark-only
```

## License

MIT
