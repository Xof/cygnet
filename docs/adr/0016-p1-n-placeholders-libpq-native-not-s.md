---
id: 0016
title: P1. `$N` placeholders (libpq-native), not `%s`
date: 2026-04-29
status: Accepted
summary: Rendered SQL uses libpq-native $N placeholders, translated to %s only at the psycopg adapter edge.
---

# 0016. P1. `$N` placeholders (libpq-native), not `%s`

All rendered SQL uses positional `$1, $2, ...` placeholders. The reference psycopg adapter translates them to psycopg's native `%s` at the edge via regex.

**Why:** `$N` reads more naturally in logs (numbered, distinguishable from `%`-formatted Python strings) and matches what `EXPLAIN` and other PG tooling show. The single-place translation in the adapter is cheap; the readability win in dev/debug is permanent.

**Cost:** A regex-based translator. The translation is documented as position-insensitive (psycopg consumes params in list order, the same order Cygnet appends them); a hypothetical out-of-order `$2 before $1` would break it, but the executor's left-to-right render guarantees that can't happen.

**Footgun (documented in review):** `cygnet.lit("'$1 some text'")` gets translated too, because the regex doesn't know SQL syntax. Use `lit()` carefully.

## Addendum (2026-12-12)

The regex translation described above is gone (#65). `PsycopgDB` runs every statement on psycopg's `AsyncRawCursor`, which sends the `$N` text to the server unchanged, so PostgreSQL's own lexer decides what a parameter is. The footgun above no longer exists: a `$1` inside a string literal, a `%` operator or a reordered reference all pass through. The cost moves to the driver floor: raw cursors arrived in psycopg 3.2, so the `[psycopg]` extra and the dev/bench groups now require `psycopg>=3.2`. Raw SQL under `PsycopgDB` no longer needs, or accepts, `%%` / `%s`, and a `cursor_factory` configured on the connection is not used.

The same change fixed three adapter behaviours:

- `stream()` inside a transaction (libpq status INTRANS, so transactions opened outside Cygnet count) runs under its own savepoint. An early exit whose cancel aborted the transaction rolls back to it, so the caller's COMMIT still works; a normal finish releases it.
- A COMMIT that PostgreSQL answers with the tag ROLLBACK (the transaction was already aborted) raises `psycopg.errors.InFailedSqlTransaction` instead of silently losing the block's writes (#61).
- Constructing `PsycopgDB` on a connection that is not in autocommit mode emits a `RuntimeWarning`, not an error.

`AsyncpgDB` was always native `$N` and is unaffected.

## Addendum (2026-12-12)

The stream-savepoint rule in the first bullet above is broader since #112. When
a stream ends abnormally and leaves the transaction aborted, `PsycopgDB` rolls
back to the stream's savepoint for any exception that is not a `psycopg.Error`:
an early exit (`GeneratorExit`), a task cancellation or `KeyboardInterrupt`
delivered mid-fetch, or anything else raised while psycopg's cancel hit. The
enclosing transaction stays usable. A SQL error raised by the streamed
statement itself still leaves the transaction aborted, as from `execute()`.
After a bare `break`, the cleanup now runs before the caller's next statement
on the same adapter, because that statement waits for open streams (ADR 0040).
