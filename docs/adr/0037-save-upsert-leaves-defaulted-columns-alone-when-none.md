---
id: 0037
title: save() upsert leaves DEFAULTed columns alone when the field is None
date: 2026-12-12
status: Accepted
summary: On the save() upsert branch a None field whose column has a schema DEFAULT is omitted from INSERT and DO UPDATE SET and re-read via RETURNING, so save() cannot write NULL there; UPDATE is the way to do that.
---

# 0037. save() upsert leaves DEFAULTed columns alone when the field is None

## Context

`save()` became DEFAULT-aware on 2026-05-22 (internal review item B3, open
question OQ1 resolved in favour of matching `run_insert`). Its upsert branch
omits a `None` field whose column carries a schema `DEFAULT` from both the
`INSERT` column list and `DO UPDATE SET`, then reads the column back via
`RETURNING`. README documents this, and
`tests/test_builders.py::TestSaveDefaultAwareness::test_save_omits_defaulted_none_from_set_clause`
pins it. The decision was never recorded here: ADR 0032 item 4 and ADR 0033
OQ1 still describe the earlier "upsert emits no RETURNING" state.

Issue #64.3 reported the consequence: `d.status = None; save(db, d)` leaves
the stored value unchanged and resets `d.status` from `RETURNING`, while
`UPDATE … SET(T, d)` clears it.

## Decision

Keep the behaviour. On the upsert branch, `None` in a DEFAULT-bearing column
means "leave the stored value alone". `save()` cannot write NULL to such a
column; `UPDATE` is the documented way to do that. `RETURNING` covers the PK
plus the DEFAULT-omitted columns only.

## Alternatives considered

- **Carry the object's value into `DO UPDATE SET`** (`col = $N` with `None`,
  keeping the omission on the `INSERT` half only). Rejected: an `AppKey`
  upsert of a partly built object (`save(T(id="a"))` with defaulted fields
  `None`) would start NULLing those columns in existing rows, and fail with
  `NotNullViolation` on `NOT NULL DEFAULT` columns. That breaks the main
  `AppKey` use of `save()`.
- **`SET col = EXCLUDED.col` for omitted columns.** Rejected: `EXCLUDED`
  carries the DEFAULT-applied value (checked on PG 18), so it would overwrite
  the stored value with the default rather than with NULL.

## Consequences

- `save()` and `UPDATE` treat `None` differently on DEFAULTed columns; the
  README, ARCHITECTURE and THEORY say so.
- Columns that were sent are not re-read, so values changed by triggers or
  generated columns are not reflected on the object. That remains the real
  refresh gap.
- Adapters without `column_defaults` omit nothing, so for them `save()` sends
  every field and `None` is written as NULL.
