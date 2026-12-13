---
id: 0023
title: CO1. CTE / RecursiveCTE / Lateral duck-type a `TableProxy`
date: 2026-04-29
status: Accepted
summary: CTE, RecursiveCTE, and Lateral duck-type the minimal TableProxy surface, so they compose into FROM and JOIN with no special-case render path.
---

# 0023. CO1. CTE / RecursiveCTE / Lateral duck-type a `TableProxy`

`CTE`, `RecursiveCTE`, and `Lateral` (a CTE subclass) all expose the same minimal surface the executor reads: `_sql_name`, `_meta.table_name`, `_meta.fields`, `_alias`. They stamp `ColumnProxy` attributes on themselves at construction time so `cte.colname == 5` returns a `Predicate` just like `T.colname == 5`.

**Why:** Once the executor renders against this minimal surface, CTEs and lateral joins compose into `FROM` / `JOIN` / WHERE positions without special-case rendering paths. The placement difference (WITH clause vs JOIN LATERAL) is handled by a single `isinstance(jt, Lateral)` check inside the JOIN render loop.

**Code-debt note (carried forward from review):** the duck-typing should formalise into a `TableSourceProtocol`; the current `# type: ignore` annotations on `setattr(self, col, ColumnProxy(self, field))` are the tell.

## Addendum (2026-12-12)

The surface and rules around this duck-typing grew during the 2026-12 bug grind (#59, #68):

- **Column-alias list.** The executor always renders `name(c1, c2) AS (...)` for a CTE, RecursiveCTE and Lateral, with the names passed through `quote_ident` (ADR 0039). The list is what defines `cte.<col>`; without it the inner SQL's column names leaked through and a joined source's duplicate `id` was ambiguous.
- **Inference.** Names are inferred from the Python `attr_name` of each projected `ColumnProxy`, not the SQL column name, so `cte.user_name` mirrors `T.user_name` even for a `Column("uname")` field; the alias list renames the inner column to match. A bare `SELECT FROM T` infers the fields of T and of every JOINed source. Any non-ColumnProxy projection requires explicit `columns=[...]`, whose length is checked against the inner projection.
- **`row_builder`.** The source surface gains `_meta.row_builder`, a namedtuple factory, so a bare SELECT from or JOIN to a CTE hydrates named rows the way a model table does (#68.1).
- **Reserved-name validation.** Column names must be non-empty, unique, non-keyword Python identifiers that do not start with an underscore and do not collide with the object's own attributes (`check_reserved_names`; `anchor` and `step` are also reserved on RecursiveCTE). They become attributes, namedtuple fields and SQL aliases at once, so they are refused at construction.
- **Where each source may appear.** `WITH()` accepts only CTE and RecursiveCTE (not Lateral, a SelectBuilder or a TableProxy), and is now also available on UPDATE and DELETE so `UPDATE ... FROM(cte)` and `DELETE ... USING(cte)` resolve. FROM, UPDATE ... FROM and DELETE ... USING accept TableProxy, CTE and RecursiveCTE but refuse a Lateral (its subquery is only emitted by the JOIN renderer). JOIN, LEFT/RIGHT/FULL_JOIN take any of the three; JOIN_LATERAL and LEFT_JOIN_LATERAL require a Lateral. INSERT, UPDATE and DELETE targets must be a model TableProxy, since CTEs are read-only relations.
- **`recursive_cte(..., union=True)`** joins anchor and step with UNION instead of the default UNION ALL, which terminates a traversal over cyclic data.

CTE and Lateral names themselves are still emitted unquoted (ADR 0039). The TableSourceProtocol note above is resolved; see the ADR 0033 addendum.

## Addendum (2026-12-12)

Correction to the join rules above: `RIGHT_JOIN` and `FULL_JOIN` refuse a `Lateral` (TypeError), so the earlier statement that they take all three sources was wrong. A CTE and a RecursiveCTE are still accepted there. PG allows a LATERAL reference only under an INNER or LEFT join ("The combining JOIN type must be INNER or LEFT for a LATERAL reference"). PG accepts an uncorrelated LATERAL under RIGHT or FULL, so this refusal is stricter than PG: Cygnet cannot tell correlated from uncorrelated, so it refuses every Lateral there. Use `LEFT_JOIN_LATERAL` instead.
