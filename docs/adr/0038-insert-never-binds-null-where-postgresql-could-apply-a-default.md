---
id: 0038
title: INSERT never binds NULL where PostgreSQL could apply a DEFAULT
date: 2026-12-12
status: Accepted
summary: Single-row INSERT renders DEFAULT VALUES when every column is omitted, BULK_VALUES writes DEFAULT per None cell of a defaulted column, VALUES(**kwargs) sends only named fields, and an INSERT with no value source raises.
---

# 0038. INSERT never binds NULL where PostgreSQL could apply a DEFAULT

## Context

The INSERT paths disagreed about columns the caller did not supply (#58,
#64.1, #64.2):

- Single-row `VALUES(obj)`, `create()` and `save()` omit a `None` `DBKey` and,
  with `column_defaults`, a `None` field whose column has a DEFAULT. When
  that left no columns, they rendered `INSERT INTO t () VALUES ()`, a syntax
  error.
- `BULK_VALUES` ignored `column_defaults` and bound NULL, which raises on
  `NOT NULL DEFAULT` columns and stores NULL instead of the default on
  nullable ones.
- `VALUES(**kwargs)` bound NULL for every field the caller did not name.

## Decision

- An empty column list renders `INSERT INTO t DEFAULT VALUES`; ON CONFLICT
  and RETURNING follow it unchanged.
- `BULK_VALUES` introspects `column_defaults` like single-row INSERT. A `None`
  cell in a DEFAULT-bearing non-PK column renders the `DEFAULT` keyword and
  binds no parameter. RETURNING adds every such column that had at least one
  DEFAULT cell, and only those cells are patched back onto their objects. An
  `AppKey` bulk insert with DEFAULT cells now uses RETURNING too.
- A bulk insert with no columns left (a `DBKey`-only model) renders
  `(pk) VALUES (DEFAULT), (DEFAULT), …`, so RETURNING still yields one key
  per object.
- `VALUES(**kwargs)` emits only the named fields; an unnamed `AppKey` still
  raises (ADR 0013). An explicitly named `None` is unchanged: it is omitted
  when the column has a DEFAULT and `column_defaults` is available, and sent
  as NULL otherwise.
- `INSERT(db).INTO(T)` with no `VALUES` / `BULK_VALUES` / `SELECT` raises
  `ValueError`. An explicit `VALUES()` is how to ask for an all-default row.

## Alternatives considered

- **Bulk: omit a column only when it is `None` in every row.** Rejected: a
  mixed batch would still send NULL for the `None` rows, so the bug would
  only be partly fixed.
- **Bulk with no columns: raise `ValueError`.** Rejected: the
  `(pk) VALUES (DEFAULT), …` form is valid PG and keeps the PK patch-back.
- **Treat a bare `INTO(T)` as DEFAULT VALUES.** Rejected: a forgotten
  `VALUES` call would silently insert a default row; failing loudly matches
  the empty-SET rule (ADR 0015).

## Consequences

- `.sql()` still cannot introspect, so it shows NULL parameters where an
  awaited bulk insert would write `DEFAULT`, as for single-row INSERT.
- The bulk render loop now covers the first row as well (ADR 0026 addendum)
  and builds placeholders per row because DEFAULT cells take no parameter.
- Adapters without `column_defaults` get the schema DEFAULT for unnamed
  kwargs fields instead of NULL; object-based paths still send NULL for them.

## Addendum (2026-12-12), scope of the title

The title overclaims. The "never binds NULL" guarantee holds only where the adapter exposes the optional `column_defaults` method (`PsycopgDB` does). Without it (`FakeDB`, a custom adapter that did not opt in) every object-based insert path (`VALUES(obj)`, `create()`, `save()`, `BULK_VALUES`) still emits every field and binds NULL for a `None`, as before; only the `DBKey` omission, the all-columns-omitted `DEFAULT VALUES` form, `VALUES(**kwargs)` naming only the given fields, and the empty-INSERT error are adapter-independent. An explicit `None` in a column with no DEFAULT, or a column that PostgreSQL reports no default for (for example `DEFAULT NULL`), is also still sent as NULL, which is the intended meaning.
