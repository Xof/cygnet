---
id: 0040
title: PsycopgDB waits, with a timeout, for an open stream before running another statement
date: 2026-12-12
status: Accepted
summary: A statement issued on a PsycopgDB while one of its stream() generators is open waits up to stream_wait_timeout seconds (default 5, None = forever) for it to close, then raises RuntimeError.
---

# 0040. PsycopgDB waits, with a timeout, for an open stream before running another statement

## Context

`PsycopgDB.stream()` iterates psycopg's `cursor.stream()`, which holds the
connection's lock until the stream is exhausted or closed. A statement issued on
the same connection meanwhile (`execute`, `execute_one`, another `stream`, or
the `COMMIT` of `cygnet.transaction`) blocked on that lock with no timeout
(#112). Two cases reach this:

- A bare `break` out of the loop. The stream is closed by the asyncgen
  finalizer in a separate task, which has usually not run yet when the caller's
  next statement arrives. This path is documented as working (outside a
  transaction it is merely discouraged).
- A stream the caller still holds (an un-exhausted generator kept in a
  variable). Nothing will ever close it, so the next statement hung forever.

## Decision

`PsycopgDB` counts its open streams. `execute`, `execute_one` and `stream`
first wait for the count to reach zero, bounded by a new constructor keyword,
`PsycopgDB(conn, stream_wait_timeout=5.0)`; `None` waits indefinitely. On
timeout they raise `RuntimeError` telling the caller to close the stream with
`contextlib.aclosing()` or exhaust it. A stream counts as closed once psycopg's
generator has released the connection lock, and before the stream's own
savepoint cleanup runs, so that cleanup does not wait on itself.

The guard lives in the adapter, not in the `DBAdapter` protocol (ADR 0018):
`stream` is an optional protocol method and the lock is psycopg's.

## Alternatives considered

- **Keep blocking on psycopg's lock (status quo)** — a held stream deadlocks the
  task silently, with no error and no pointer to the cause.
- **Raise immediately when a stream is open** — breaks the bare-`break` path:
  the finalizer that would close the stream has not run yet, so a correct
  program would fail nondeterministically.
- **Close the open stream automatically** — silently truncates a stream the
  caller still intends to read.
- **Wait with no timeout as the only behaviour** — fixes the bare-`break` race
  but leaves the held-stream case a hang. It remains available as
  `stream_wait_timeout=None`.

## Consequences

- A side effect is a fixed cleanup order: after a bare `break`, the stream's
  savepoint cleanup (ADR 0016 addendum) runs before the caller's next statement
  on the same `PsycopgDB`, instead of possibly after it. That fixed a large
  stream abandoned with a bare `break` leaving the transaction aborted.
- Statements issued on the connection without going through this `PsycopgDB`
  (psycopg's own API, another adapter on the same connection) do not wait.
- The default of 5 seconds is a judgement: long enough for a finalizer to run,
  short enough that a held stream fails visibly. A caller that hands a stream
  to another task to drain concurrently needs `None` or a larger value.
- The open-stream event is recreated per open period so it binds to whichever
  event loop the stream runs on.
- `AsyncpgDB` has no `stream` and is unaffected.

## Addendum (2026-12-12)

Two gaps in the decision above closed in #126.

**Open-stream state is per connection, not per adapter.** The count, the
event and the set of open streams now live in a module-level
`WeakKeyDictionary` keyed by the psycopg connection, so every `PsycopgDB`
over one connection shares them. The lock being guarded is the connection's;
with per-adapter state, a second `PsycopgDB` over the same connection did not
see the first one's stream and its statement blocked on the lock forever. The
Consequences bullet saying another adapter on the same connection does not
wait is narrowed accordingly: any `PsycopgDB` waits; only statements issued
through psycopg's own API (or a non-`PsycopgDB` adapter) do not.

**`PsycopgDB.aclose_streams()` closes every open stream on the connection.**
psycopg 3.3's `AsyncConnection.__aexit__` calls `commit()` on normal exit and
`rollback()` on an exception, and both take the connection lock, so a held,
unclosed stream made leaving the connection's `async with` hang; the wait
above does not help, because those calls do not go through the adapter. The
new method closes each open stream as `aclose()` would, so savepoint cleanup
still runs. It closes the streams of every adapter over the connection, not
only its own, because releasing the shared lock is what unblocks the exit. A
stream that has not started holds nothing and is left alone. If one close
raises, the rest are still closed and the first error is re-raised. Callers
must close their streams, or call this, before the connection's `async with`
ends; this is documented, not enforced, since the adapter does not own the
connection's lifetime.

To find its own generator, `stream()` is now a plain method returning the
async generator, which registers itself through a weak reference once it
holds the connection. A strong self-reference would be a cycle and would
postpone the asyncgen finalizer that the bare-`break` path depends on until
the cycle collector runs.
