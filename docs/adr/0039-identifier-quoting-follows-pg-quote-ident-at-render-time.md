---
id: 0039
title: Identifier quoting follows PostgreSQL quote_ident(), applied at render time
date: 2026-12-12
status: Accepted
summary: Column and table names are double-quoted only when PostgreSQL's quote_ident() would quote them (non-lowercase-snake shapes or reserved, col_name and type_func_name keywords), at render time only, with stored names left raw and pre-quoted names rejected.
---

# 0039. Identifier quoting follows PostgreSQL quote_ident(), applied at render time

## Context

Column and table names were interpolated into SQL verbatim (#56). A reserved-word column (`Column("order")`), a mixed-case one (`Column("MixedCase")`) or a table with a space (`@table("My Table")`) produced a syntax error or resolved to the wrong, case-folded object. `to_regclass` also returned NULL for such tables, which silently turned off DEFAULT-aware INSERT. The only workaround was for users to pre-quote the name themselves, e.g. `Column('"order"')`.

## Decision

`cygnet/ident.py` owns the policy; every render site routes names through it.

- A name is emitted bare only when it matches `[a-z_][a-z0-9_]*` and is not a PostgreSQL 18 reserved, col_name or type_func_name keyword (`pg_get_keywords()` catcode R, C, T; 164 words, a frozen snapshot). Anything else is wrapped in double quotes with embedded quotes doubled. This is PostgreSQL's own `quote_ident()` rule; `$` is quoted even though the lexer allows it after the first character, to match.
- Unreserved keywords (`name`, `value`, `label`, `version`, ...) stay bare.
- Quoting happens at render time only. `FieldMeta.column_name` and `TableMeta.table_name` stay raw, because they are compared against `pg_attribute.attname`, user-supplied INSERT ... SELECT column lists and the bulk-insert shape check. `TableMeta.sql_table` holds the quoted table name, and `column_defaults` receives it so `to_regclass` resolves.
- Table names are split on `.` and each part is quoted on its own, so `@table("public.users")` still means schema public. A literal dot inside one table name cannot be expressed.
- An empty column or table name is rejected, and so is a name that is already wrapped in double quotes (`Column('"order"')`, `@table('"My Table"')`), at definition time. Re-quoting would double the quotes and fail only at query time.
- The recursive/non-recursive CTE and LATERAL column-alias lists go through `quote_ident` too.

## Alternatives considered

- **Always quote every identifier.** Rejected: it changes the SQL for every ordinary snake_case name, hurting readability of logs and `.sql()` output and breaking byte-identical output for existing users, for no correctness gain.
- **Quote every PostgreSQL keyword, unreserved included.** Rejected after review: unreserved keywords are accepted bare wherever the grammar expects an identifier, so quoting them would alter SQL for common column names (`name`, `value`) with no benefit.
- **Mutate the stored names to the quoted form.** Rejected: the raw names are compared with catalog values and user-supplied strings.
- **Accept pre-quoted names and skip quoting for them.** Rejected: ambiguous for names that merely start and end with a quote, and it keeps two spellings of the same thing alive. They raise instead.

## Consequences

- The keyword table is exact for PostgreSQL 18. For another major version it can under-quote a word that version adds or moves out of the unreserved category; regenerate it when the supported major version changes.
- Quoting makes a name case-sensitive as written: `Column("MixedCase")` matches only a column created as `"MixedCase"`, and a mixed-case Python attribute used as the default column name no longer folds to lowercase.
- Models that pre-quoted names now raise at definition time and must pass the bare name.
- Residual unquoted positions: CTE and LATERAL names (emitted as given in WITH, FROM, JOIN and as column qualifiers), `.AS()` aliases (emitted verbatim; FOLLOW's auto-generated alias is quoted by FOLLOW itself, and a caller who needs a quoted alias passes it quoted), and `ON CONSTRAINT` names. A CTE or alias name that needs quoting is not supported.

## Addendum (2026-12-12)

Two residual gaps in the identifier policy, found during the #92 review, are accepted rather than fixed:

- **CTE and LATERAL names are compared raw, table names quoted.** `CTE._sql_name` is the raw, unquoted name, whereas `TableProxy._sql_name` is the quoted table name. In-query checks that compare names across the two kinds of source (the executor's FOR UPDATE OF scope check on `_sql_name`, and `builders._reference_name`, which quotes a table's bare name but returns a CTE's raw one) therefore agree only for CTE names that need no quoting. This follows from the unquoted-CTE-name residual above: a CTE name that needs quoting is unsupported.
- **A partially quoted column name is accepted.** The pre-quoted rejection tests both ends, so `Column('"order')` (one quote only) passes the check and renders as `"""order"`, a column literally named `"order`. It is a legal PostgreSQL identifier, so this is left as-is rather than rejecting a name that can exist.
