# psycopg_db.py — Reference psycopg3 adapter for Cygnet's db protocol.
#
# Wraps a psycopg.AsyncConnection so it satisfies cygnet.DBAdapter:
# execute / execute_one plus the _in_transaction / _transaction_task
# attributes, and the optional stream / column_defaults methods.
# Cygnet generates $N placeholders (libpq native style); every statement runs
# on a psycopg AsyncRawCursor, which sends that text to the server unchanged,
# so PostgreSQL's own lexer decides what is a parameter (#65).  There is
# deliberately no client-side $N -> %s rewrite: a regex cannot tell a bind
# parameter from a `%` operator, a `$1` inside a string literal or quoted
# identifier, or a repeated/reordered reference, and each of those used to
# break.  Raw cursors arrived in psycopg 3.2, hence the >=3.2 floor in pyproject.
#
# This module is the only place Cygnet itself imports psycopg, which
# is why psycopg lives in the optional `[psycopg]` extra rather than
# the package's required dependencies.  Importing this module without
# the extra installed surfaces a helpful error pointing at the install
# command, instead of a bare ModuleNotFoundError on `psycopg`.
#
# The connection must be in autocommit mode: cygnet.transaction() issues
# its own BEGIN/COMMIT and assumes the server is idle between
# statements, which psycopg's implicit transactions break.

from __future__ import annotations

import asyncio
import itertools
import warnings
import weakref
from collections.abc import AsyncGenerator
from typing import Any, cast

try:
    import psycopg
    from psycopg import AsyncRawCursor
except ImportError as e:  # pragma: no cover — exercised via install matrix
    # psycopg is in the [psycopg] extra, not the core deps.  A clear
    # error here saves the user from deciphering a generic
    # ModuleNotFoundError when they tried to use the reference adapter
    # without installing it, or with a psycopg older than 3.2 (no
    # AsyncRawCursor); the extra's install command upgrades it.
    raise ImportError(
        "cygnet.psycopg_db requires psycopg >= 3.2. Install the optional "
        "extra:\n"
        "    pip install 'cygnet-orm[psycopg]'\n"
        "or bring your own adapter — Cygnet's db protocol is duck-typed "
        "(see cygnet.DBAdapter for the required members)."
    ) from e

from psycopg.pq import TransactionStatus

from cygnet._commit import COMMIT_ROLLED_BACK_MESSAGE, is_commit_statement

# Unique names for the per-stream savepoints; a process-wide counter is
# enough because savepoint names only need to be distinct within one
# server transaction.
_stream_savepoint_ids = itertools.count(1)

_Row = tuple[Any, ...]


class _ConnStreams:
    """Open-stream state shared by every PsycopgDB over one connection.

    psycopg's lock belongs to the connection, so the state that guards it
    must too: kept per wrapper, a second PsycopgDB over the same connection
    could not see the first one's stream and blocked on the lock (#126.3).
    """

    def __init__(self) -> None:
        self.count = 0
        # Recreated per open period rather than once here so it binds to
        # whichever event loop the stream runs on.
        self.closed = asyncio.Event()
        # The open streams themselves, for aclose_streams().  Weak, so a
        # stream abandoned with a bare break can still be finalized.
        self.generators: weakref.WeakSet[AsyncGenerator[_Row, None]] = weakref.WeakSet()

    # The generator registers itself through these rather than holding a
    # local reference, which would keep its own frame alive in a cycle.  The
    # weak reference is already dead when the asyncgen finalizer closes a
    # stream abandoned with a bare break (CPython clears weak references
    # before finalizing); the WeakSet has dropped it by then.
    def add(self, ref: weakref.ref[AsyncGenerator[_Row, None]]) -> None:
        gen = ref()
        if gen is not None:  # pragma: no branch — the running caller holds it
            self.generators.add(gen)

    def discard(self, ref: weakref.ref[AsyncGenerator[_Row, None]]) -> None:
        gen = ref()
        if gen is not None:
            self.generators.discard(gen)


# Keyed weakly so the state goes away with the connection.
_conn_streams: weakref.WeakKeyDictionary[Any, _ConnStreams] = (
    weakref.WeakKeyDictionary()
)


class PsycopgDB:
    """Reference Cygnet adapter wrapping a psycopg.AsyncConnection.

    Construct from an open async connection:

        conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        db = PsycopgDB(conn)
        accounts = await cygnet.SELECT(db).FROM(AccountTable)

    For pooled use, acquire one connection per task:

        async with pool.connection() as conn:
            db = PsycopgDB(conn)
            ...

    `_in_transaction` starts False on each new instance and is
    flipped by `cygnet.transaction(db)` at outermost BEGIN / COMMIT —
    don't share an instance across concurrent tasks (the flag is not
    task-local, by design).

    The connection must have ``autocommit=True``.  Without it psycopg
    opens an implicit transaction on the first statement, so writes made
    outside ``cygnet.transaction(db)`` are lost when the connection is
    closed, and ``cygnet.transaction``'s BEGIN only draws a server
    warning.  A non-autocommit connection triggers a RuntimeWarning
    rather than an error, so callers who manage commits themselves keep
    working.

    Statements run on ``psycopg.AsyncRawCursor`` (native ``$N``
    placeholders), so a ``cursor_factory`` configured on the connection
    is not used.

    An open ``stream()`` holds the connection until it is exhausted or
    closed.  A statement issued meanwhile (``execute``, ``execute_one``
    or another ``stream``) waits up to ``stream_wait_timeout`` seconds
    (default 5; ``None`` waits indefinitely) for it to close, then raises
    RuntimeError.  The wait lets a stream abandoned with a bare ``break``
    finish its garbage-collector cleanup; a stream the caller still holds
    must be closed with ``contextlib.aclosing()`` or exhausted, or by
    ``aclose_streams()``.  Open streams are tracked per connection, so
    every PsycopgDB over the same connection waits for them.

    psycopg's connection ``async with`` commits or rolls back on exit,
    which needs the lock an open stream holds: close every stream (or call
    ``aclose_streams()``) before the connection's ``async with`` ends,
    or the exit hangs.
    """

    def __init__(
        self,
        conn: psycopg.AsyncConnection[Any],
        *,
        stream_wait_timeout: float | None = 5.0,
    ) -> None:
        # A warning, not an error: raising would break existing callers
        # who drive commits themselves on a non-autocommit connection.
        if not conn.autocommit:
            warnings.warn(
                "PsycopgDB expects a connection opened with autocommit=True; "
                "without it, writes outside cygnet.transaction() sit in an "
                "implicit transaction and are lost unless committed",
                RuntimeWarning,
                stacklevel=2,
            )
        self._conn = conn
        self._in_transaction = False
        # Cygnet's task-locality guard (S10) stashes the owning task
        # here at outermost transaction entry.  Initialised to None so
        # the cygnet.DBAdapter Protocol conformance check is honest.
        self._transaction_task: Any = None
        # Open-stream tracking (#112): without it, a statement issued while
        # a stream is still open blocks on psycopg's connection lock forever.
        # The state itself is per connection (#126.3); see _ConnStreams.
        self._stream_wait_timeout = stream_wait_timeout
        self._streams = _conn_streams.setdefault(conn, _ConnStreams())

    async def aclose_streams(self) -> None:
        """Close every open stream on this adapter's connection.

        Covers streams opened through any PsycopgDB over the same
        connection, not just this one: the connection lock is shared, and
        releasing it is the point.  Each stream is closed as by
        ``aclose()``, so its savepoint cleanup runs.  Call it before the
        connection's ``async with`` exits when a stream may still be held;
        psycopg's commit/rollback on exit would otherwise wait for the lock
        forever.  A stream that has not started yet holds nothing and is
        left alone.  If closing a stream raises, the rest are still closed
        and the first error is re-raised.
        """
        first_error: Exception | None = None
        for gen in list(self._streams.generators):
            try:
                await gen.aclose()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    async def _wait_for_open_streams(self) -> None:
        # Waiting rather than raising at once keeps the supported bare-break
        # path working: its stream is closed by the asyncgen finalizer, which
        # may not have run yet when the caller's next statement arrives.
        streams = self._streams
        if not streams.count:
            return
        try:
            async with asyncio.timeout(self._stream_wait_timeout):
                # Re-checked in a loop: another stream may open between this
                # one closing and this task resuming.
                while streams.count:
                    await streams.closed.wait()
        except TimeoutError:
            raise RuntimeError(
                "a stream() on this connection is still open; close it with "
                "contextlib.aclosing() or exhaust it before running another "
                "statement on the same connection"
            ) from None

    async def execute(
        self, sql: str, params: list[Any] | None = None
    ) -> list[tuple[Any, ...]]:
        await self._wait_for_open_streams()
        async with AsyncRawCursor(self._conn) as cur:
            await cur.execute(sql, params or [])
            # PostgreSQL answers COMMIT on an aborted transaction by rolling
            # back and reporting the tag ROLLBACK, without an error (#61).
            # Raising here turns that silent loss of every write in the
            # block into a failure the caller of cygnet.transaction sees.
            # Every commit spelling (END, COMMIT WORK, ...) is checked (#95).
            if cur.statusmessage == "ROLLBACK" and is_commit_statement(sql):
                raise psycopg.errors.InFailedSqlTransaction(COMMIT_ROLLED_BACK_MESSAGE)
            # cur.description is None when the statement didn't return
            # rows (INSERT without RETURNING, UPDATE, DELETE, DDL) —
            # this is the deterministic DB-API contract test for "no
            # result set".  S9 (2026-05-22): replaces the historical
            # ``try: fetchall except ProgrammingError`` swallow, which
            # was vulnerable to psycopg narrowing or renaming the
            # exception class out from under us.  Checking description
            # is also slightly cheaper than letting the exception
            # raise-and-catch.
            if cur.description is None:
                return []
            return await cur.fetchall()

    async def execute_one(
        self, sql: str, params: list[Any] | None = None
    ) -> tuple[Any, ...] | None:
        await self._wait_for_open_streams()
        async with AsyncRawCursor(self._conn) as cur:
            await cur.execute(sql, params or [])
            # Same "no result set" test as execute(): fetchone() raises on a
            # statement without one, where the protocol promises None.
            if cur.description is None:
                return None
            return await cur.fetchone()

    def stream(
        self, sql: str, params: list[Any] | None = None
    ) -> AsyncGenerator[_Row, None]:
        # A plain function around the generator so the generator can be
        # handed a reference to itself, for aclose_streams() to find.  The
        # reference is weak: a strong one would be a cycle, and a stream
        # abandoned with a bare break would wait for the cycle collector
        # instead of being finalized as soon as it is dropped.
        ref: list[weakref.ref[AsyncGenerator[_Row, None]]] = []
        gen = self._stream(sql, params, ref)
        ref.append(weakref.ref(gen))
        return gen

    async def _stream(
        self,
        sql: str,
        params: list[Any] | None,
        ref: list[weakref.ref[AsyncGenerator[_Row, None]]],
    ) -> AsyncGenerator[_Row, None]:
        # cursor.stream() uses libpq single-row mode: rows arrive as the
        # server produces them, and no transaction is required.  Stopping
        # early makes psycopg cancel the query; inside a transaction that
        # cancel can abort the whole transaction, whose COMMIT then
        # silently becomes a ROLLBACK (#61).  So inside a transaction the
        # stream runs under its own savepoint, and an early exit whose
        # cancel aborted the transaction rolls back to it (which also
        # undoes any effect of the streamed statement itself).  The
        # transaction state comes from libpq, not
        # _in_transaction, so transactions opened outside cygnet are
        # covered too.  Outside a transaction the cancel only ends this
        # statement, so no savepoint is needed.
        await self._wait_for_open_streams()
        savepoint: str | None = None
        if self._conn.info.transaction_status == TransactionStatus.INTRANS:
            savepoint = f"cygnet_stream_{next(_stream_savepoint_ids)}"
            await self.execute(f"SAVEPOINT {savepoint}")
        try:
            async with AsyncRawCursor(self._conn) as cur:
                # Closing this generator does not close psycopg's generator
                # it iterates, so close that one explicitly: otherwise its
                # cleanup waits for the GC finalizer and can run after the
                # caller's next statement.
                rows = cast(
                    AsyncGenerator[_Row, None],
                    cur.stream(sql, params or []),
                )
                streams = self._streams
                if not streams.count:
                    streams.closed = asyncio.Event()
                streams.count += 1
                streams.add(ref[0])
                try:
                    async for row in rows:
                        yield row
                finally:
                    # The stream counts as closed only once psycopg's
                    # generator has released the connection lock, and before
                    # the savepoint cleanup below, whose own execute() would
                    # otherwise wait on this very stream.
                    try:
                        await rows.aclose()
                    finally:
                        streams.discard(ref[0])
                        streams.count -= 1
                        if not streams.count:
                            streams.closed.set()
        except BaseException as exc:
            if savepoint is not None:
                await self._end_stream_savepoint(savepoint, exc)
            raise
        if savepoint is not None:
            await self.execute(f"RELEASE SAVEPOINT {savepoint}")

    async def _end_stream_savepoint(self, savepoint: str, exc: BaseException) -> None:
        """Close a stream's savepoint after the stream ended abnormally.

        Rolls back to the savepoint only when the stream ended for a reason
        other than a SQL error and left the transaction aborted, i.e. when
        psycopg's cancel hit: an early exit (GeneratorExit), a task
        cancellation or KeyboardInterrupt delivered mid-fetch (#112), or any
        other non-psycopg exception.  The enclosing transaction then stays
        usable.  Rolling back only on an aborted transaction keeps whatever
        did succeed: a streamed statement that completed before the early
        exit (a data-modifying one, say) keeps its effect, and a statement
        issued on the connection without going through a PsycopgDB, which
        does not wait for open streams, may already have run inside the
        savepoint.  (After a bare ``break`` this cleanup runs from the GC
        finalizer, but the caller's next statement through any PsycopgDB on
        the connection waits for
        it, so it runs first; see _wait_for_open_streams.)  A SQL error
        raised by the stream itself leaves the transaction aborted, as the
        same error from execute() would.
        """
        status = self._conn.info.transaction_status
        try:
            if (
                not isinstance(exc, psycopg.Error)
                and status == TransactionStatus.INERROR
            ):
                await self.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                await self.execute(f"RELEASE SAVEPOINT {savepoint}")
            elif status == TransactionStatus.INTRANS:
                await self.execute(f"RELEASE SAVEPOINT {savepoint}")
        except psycopg.Error as savepoint_err:
            # A late cleanup can still run after the transaction ended, when
            # the COMMIT or ROLLBACK did not go through this adapter (a
            # transaction driven with psycopg's own API, say) and so did not
            # wait for the stream; the savepoint went with the transaction
            # and there is nothing left to close.
            if self._conn.info.transaction_status == TransactionStatus.IDLE:
                return
            raise savepoint_err from exc

    async def column_defaults(self, table_name: str) -> set[str]:
        """Return the set of columns on ``table_name`` whose value the server
        supplies when the INSERT omits them: columns with a non-NULL DEFAULT
        clause (NOW(), nextval, literal, expression; generated columns also
        store one) and identity columns (``GENERATED … AS IDENTITY``).

        Used by Executor.run_insert to decide which None-valued dataclass
        fields should be omitted from the INSERT column list, so the
        schema's DEFAULT fires instead of being clobbered by an explicit
        NULL parameter.  See executor.py:run_insert and
        executor._extract_insert_fields for the consumer side.

        The result is the caller's responsibility to cache (Executor does);
        this method always re-queries.  This protocol method is *optional*
        on a db adapter — when present, Cygnet enables DEFAULT-aware INSERT
        codegen; when absent (e.g., FakeDB), Cygnet falls back to the
        historical "emit every field, NULL included" behaviour.  That
        opt-in keeps test fakes simple and protects custom adapters that
        don't have a notion of schema introspection.

        ``table_name`` arrives already quoted where needed (the executor
        passes ``TableMeta.sql_table``), which is what lets ``to_regclass``
        resolve mixed-case and space-containing names instead of folding
        them or returning NULL (#56).

        Resolves the unqualified table name through PG's own search_path
        logic via ``to_regclass($1)``, so two tables with the same name
        in different schemas (``s1.events`` / ``s2.events``) are
        correctly disambiguated by whichever appears first in
        ``current_schemas(false)``.  Returns the empty set if the table
        doesn't resolve (e.g., unknown name, hidden from the role) —
        callers treat that as "no DEFAULTs known" and fall back to the
        full-field INSERT path.
        """
        # pg_attrdef stores DEFAULT expressions keyed by (adrelid, adnum).
        # Identity columns have no pg_attrdef row (their default lives in
        # the sequence, flagged by attidentity), so the join is a LEFT JOIN
        # and identity columns are admitted explicitly; with an inner join
        # a None identity field was sent as an explicit NULL, which PG
        # rejects (#64.4).  DEFAULT NULL stores no pg_attrdef row either,
        # and stays excluded: omitting such a column changes nothing.
        #
        # Using pg_catalog directly (rather than information_schema.columns)
        # keeps the resolution explicit:
        # to_regclass($1) collapses search_path resolution into a single
        # OID, and the JOIN naturally filters to that one table.  The
        # earlier information_schema query had no schema filter at all
        # and would return the union across every same-named table the
        # role could see (B1).
        #
        # attnum > 0 skips system columns (oid, ctid, etc., attnum < 0);
        # NOT attisdropped excludes columns marked dropped by ALTER TABLE
        # DROP COLUMN, which leave the pg_attribute row in place.
        async with AsyncRawCursor(self._conn) as cur:
            await cur.execute(
                "SELECT a.attname "
                "FROM pg_catalog.pg_attribute a "
                "LEFT JOIN pg_catalog.pg_attrdef ad "
                "  ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum "
                "WHERE a.attrelid = to_regclass($1) "
                "  AND a.attnum > 0 "
                "  AND NOT a.attisdropped "
                "  AND (ad.adnum IS NOT NULL OR a.attidentity <> '')",
                [table_name],
            )
            rows = await cur.fetchall()
        return {row[0] for row in rows}
