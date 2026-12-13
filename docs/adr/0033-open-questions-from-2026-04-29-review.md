---
id: 0033
title: Open questions (from 2026-04-29 review)
date: 2026-04-29
status: Proposed
summary: Running list of four unresolved questions (OQ1-OQ4) from the 2026-04-29 fresh-eyes review.
---

# 0033. Open questions (from 2026-04-29 review)

Not blockers; recorded so future work has the running list:

- **OQ1.** `save()` upsert RETURNING — deliberate trade-off or oversight? Affects in-memory object refresh on upsert path.
- **OQ2.** `op()` 1-arg factory-factory usage — is it earning its keep?
- **OQ3.** Regex-based `$N` → `%s` translation footgun for `lit()` — document explicitly in the lit() docstring or accept silently?
- **OQ4.** Promote `cte._meta` / TableProxy duck-typed surface to a real `TableSourceProtocol` to remove the `# type: ignore` annotations.

Full review at `docs/reviews/review-20260429-175335.md`.

## Addendum (2026-12-12)

OQ1 is resolved: the upsert `RETURNING` behaviour of `save()` is a deliberate
choice, recorded in ADR 0037.

OQ4 is resolved: `TableSourceProtocol` / `MetaProtocol` in `cygnet/expression.py`
type the surface that `TableProxy`, `CTE`, `RecursiveCTE` and `Lateral` share, and the
`# type: ignore` annotations in `cte.py` are gone. The Protocol is structural and not
`runtime_checkable`, so conformance is checked by mypy only.

## Addendum (2026-12-12), continued

OQ3 is resolved by removing the problem: `PsycopgDB` now uses `AsyncRawCursor` and no longer rewrites `$N` to `%s` by regex, so `lit()` text is no longer scanned for placeholders (ADR 0016 addendum). OQ2 remains open; the record's status stays Proposed for that reason.

## Addendum (2026-12-12), review file

The local copy of `docs/reviews/review-20260429-175335.md` has been deleted. Every finding in it was resolved in code or accepted as a documented tradeoff, and GitHub issues are now the canonical tracker. The file remains in git history: `git show fc17756^:docs/reviews/review-20260429-175335.md`.
