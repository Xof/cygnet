# test_psycopg_adapter.py — Live PostgreSQL checks for PsycopgDB's SQL
# handling (#65) and early-exit streaming inside a transaction (#61).
#
# #65: statements run on AsyncRawCursor, so `%` (the modulo operator, a
# `%` inside a literal or a quoted identifier), repeated or reordered `$N`,
# and `$1` inside a literal must all reach the server intact; the former
# regex translation broke each of them.  #61: leaving a large stream early
# inside cygnet.transaction used to abort the transaction, and the COMMIT
# then silently rolled back every earlier write.  #112: cancelling a large
# stream must keep the transaction usable, and a held, unclosed stream must
# make the next statement fail after a timeout rather than hang.

from __future__ import annotations

import asyncio
import dataclasses
import gc
from contextlib import aclosing
from typing import Annotated

import psycopg
import pytest
from psycopg.pq import TransactionStatus

import cygnet
from cygnet.annotations import Column, DBKey
from cygnet.psycopg_db import PsycopgDB
from tests.integration.conftest import DSN

pytestmark = pytest.mark.integration


@cygnet.table("pa_nums")
@dataclasses.dataclass
class PNum:
    id: Annotated[int | None, DBKey] = None
    a: int = 0


# Both names fail the bare-identifier pattern, so both render quoted ("pct%",
# "cost$1"); the "$1" still sits in the SQL text as-is, inside the quotes.
@cygnet.table("pa_odd")
@dataclasses.dataclass
class POdd:
    id: Annotated[int | None, DBKey] = None
    pct: Annotated[int, Column("pct%")] = 0
    cost: Annotated[int, Column("cost$1")] = 0


@cygnet.table("pa_big")
@dataclasses.dataclass
class PBig:
    id: Annotated[int, DBKey]


NT = cygnet.Table(PNum)
OT = cygnet.Table(POdd)
BT = cygnet.Table(PBig)

# Large enough that rows are still pending when the consumer stops, which
# is when psycopg's cancel reaches the server; small results never hit it.
BIG = 100_000


@pytest.fixture(scope="module")
async def db(conn):
    await conn.execute("CREATE TEMP TABLE pa_nums (id SERIAL PRIMARY KEY, a INT)")
    await conn.execute(
        'CREATE TEMP TABLE pa_odd (id SERIAL PRIMARY KEY, "pct%" INT, "cost$1" INT)'
    )
    await conn.execute("CREATE TEMP TABLE pa_big (id INT PRIMARY KEY)")
    await conn.execute(f"INSERT INTO pa_big SELECT generate_series(1, {BIG})")
    yield PsycopgDB(conn)


@pytest.fixture
async def own_db():
    """A PsycopgDB on its own connection, opened in the test's event loop.

    The bare-break tests make statements wait on psycopg's connection lock,
    which binds that asyncio.Lock to the current loop; on the shared
    module-scoped connection the next such test, in a new loop, would fail.
    """
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as c:
        await c.execute("CREATE TEMP TABLE pa_nums (id SERIAL PRIMARY KEY, a INT)")
        yield PsycopgDB(c)


@pytest.fixture(autouse=True)
async def clean(db):
    await db.execute("DELETE FROM pa_nums")
    await db.execute("DELETE FROM pa_odd")


class TestSqlPassThrough:
    async def test_modulo_operator_in_where(self, db):
        await cygnet.INSERT(db).INTO(NT).BULK_VALUES([PNum(a=i) for i in range(1, 5)])
        odd = await cygnet.SELECT(db, NT.a).FROM(NT).WHERE(NT.a % 2 == 1).ORDER_BY(NT.a)
        assert odd == [(1,), (3,)]

    async def test_percent_in_literal_without_params(self, db):
        assert await db.execute("SELECT 'a%b'") == [("a%b",)]

    async def test_repeated_and_reordered_placeholders(self, db):
        rows = await db.execute(
            "SELECT $2::text, $1::text, $1::text", ["first", "second"]
        )
        assert rows == [("second", "first", "first")]

    async def test_dollar_and_percent_inside_lit_literal(self, db):
        await cygnet.create(db, PNum(a=1))
        rows = await (
            cygnet.SELECT(db, cygnet.lit("'$1 % text'"), NT.a).FROM(NT).WHERE(NT.a == 1)
        )
        assert rows == [("$1 % text", 1)]

    async def test_identifiers_containing_percent_and_dollar(self, db):
        obj = POdd(pct=5, cost=7)
        await cygnet.create(db, obj)
        assert obj.id is not None
        await cygnet.UPDATE(db).SET(OT, cost=8).WHERE(OT.pct == 5)
        assert await cygnet.SELECT(db).FROM(OT) == [POdd(id=obj.id, pct=5, cost=8)]


class TestExecuteOne:
    async def test_returns_none_for_update_without_returning(self, db):
        assert await db.execute_one("UPDATE pa_nums SET a = a WHERE false") is None


class TestAutocommit:
    async def test_non_autocommit_connection_warns(self):
        async with await psycopg.AsyncConnection.connect(DSN) as c:
            with pytest.warns(RuntimeWarning, match="autocommit=True"):
                PsycopgDB(c)


class TestStreamEarlyExitInTransaction:
    async def test_adapter_stream_early_exit_keeps_earlier_writes(self, db, conn):
        async with cygnet.transaction(db) as tx:
            await cygnet.create(tx, PNum(a=1000))
            async with aclosing(tx.stream(f"SELECT generate_series(1, {BIG})")) as rows:
                async for _ in rows:
                    break
            # The stream's savepoint rollback has already run.
            assert conn.info.transaction_status == TransactionStatus.INTRANS
        assert await db.execute("SELECT a FROM pa_nums") == [(1000,)]

    async def test_builder_stream_early_exit_keeps_earlier_writes(self, db):
        async with cygnet.transaction(db) as tx:
            await cygnet.create(tx, PNum(a=2000))
            async with aclosing(cygnet.SELECT(tx).FROM(BT).stream()) as rows:
                async for big in rows:
                    assert isinstance(big, PBig)
                    break
        assert await db.execute("SELECT a FROM pa_nums") == [(2000,)]

    async def test_bare_break_then_write_keeps_the_write(self, own_db):
        """Without aclosing, the stream's cleanup is left to the GC
        finalizer; the caller's next write waits for it (#112) and must
        survive it, not be rolled back."""
        async with cygnet.transaction(own_db) as tx:
            await cygnet.create(tx, PNum(a=1))
            async for _ in cygnet.SELECT(tx).FROM(NT).stream():
                break
            await cygnet.create(tx, PNum(a=2))
        assert sorted(await own_db.execute("SELECT a FROM pa_nums")) == [(1,), (2,)]

    async def test_bare_break_before_commit_is_clean(self, own_db):
        """Without aclosing, the COMMIT waits for the GC-driven cleanup
        (#112), which releases the stream's savepoint first; neither may
        fail or log an error."""
        errors: list[dict[str, object]] = []
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        try:
            async with cygnet.transaction(own_db) as tx:
                await cygnet.create(tx, PNum(a=5))
                async for _ in tx.stream("SELECT generate_series(1, 3)"):
                    break
            for _ in range(5):
                await asyncio.sleep(0)
            gc.collect()
        finally:
            loop.set_exception_handler(previous)
        assert errors == []
        assert await own_db.execute("SELECT a FROM pa_nums") == [(5,)]

    async def test_stream_inside_transaction_fully_consumed(self, db):
        async with cygnet.transaction(db) as tx:
            await cygnet.create(tx, PNum(a=3))
            n = 0
            async for _ in tx.stream("SELECT generate_series(1, 50)"):
                n += 1
        assert n == 50
        assert await db.execute("SELECT a FROM pa_nums") == [(3,)]

    async def test_stream_early_exit_outside_transaction(self, db, conn):
        async with aclosing(db.stream(f"SELECT generate_series(1, {BIG})")) as rows:
            async for _ in rows:
                break
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert await db.execute("SELECT 1") == [(1,)]


class TestCommitOfAbortedTransaction:
    async def test_commit_of_aborted_transaction_raises(self, db, conn):
        """A caught SQL error leaves the transaction aborted; its COMMIT is
        executed by PG as ROLLBACK and must not look like success."""
        with pytest.raises(psycopg.errors.InFailedSqlTransaction):
            async with cygnet.transaction(db) as tx:
                await cygnet.create(tx, PNum(a=4000))
                with pytest.raises(psycopg.errors.DivisionByZero):
                    await tx.execute("SELECT 1/0")
        assert db._in_transaction is False
        assert conn.info.transaction_status == TransactionStatus.IDLE
        assert await db.execute("SELECT a FROM pa_nums") == []

    @pytest.mark.parametrize("sql", ["END", "commit work;", "COMMIT AND NO CHAIN"])
    async def test_commit_spelling_variant_of_aborted_transaction_raises(
        self, db, conn, sql
    ):
        # #95(b): every commit spelling, not just the bare word, is checked.
        await db.execute("BEGIN")
        with pytest.raises(psycopg.errors.DivisionByZero):
            await db.execute("SELECT 1/0")
        with pytest.raises(psycopg.errors.InFailedSqlTransaction):
            await db.execute(sql)
        assert conn.info.transaction_status == TransactionStatus.IDLE


class TestStreamLifecycle:
    async def test_cancel_large_stream_keeps_transaction_usable(self, own_db):
        """Cancelling the consuming task mid-fetch makes psycopg cancel the
        query, which aborts the transaction; the stream's savepoint
        rollback must undo that (#112.b)."""
        async with cygnet.transaction(own_db) as tx:
            await cygnet.create(tx, PNum(a=7))
            seen = 0

            async def consume() -> None:
                nonlocal seen
                # No await in the body: this task only yields inside the
                # stream's fetch, so the cancel lands there.
                async for _ in tx.stream(f"SELECT generate_series(1, {BIG})"):
                    seen += 1

            task = asyncio.create_task(consume())
            while seen == 0:
                await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert seen < BIG
            assert own_db._conn.info.transaction_status == TransactionStatus.INTRANS
            await cygnet.create(tx, PNum(a=8))
        assert sorted(await own_db.execute("SELECT a FROM pa_nums")) == [(7,), (8,)]

    async def test_held_stream_raises_instead_of_hanging(self):
        """A statement issued while the caller still holds an unclosed
        stream used to wait on psycopg's connection lock forever (#112.a)."""
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as c:
            db = PsycopgDB(c, stream_wait_timeout=0.2)
            async with cygnet.transaction(db) as tx:
                held = tx.stream(f"SELECT generate_series(1, {BIG})")
                # The timeout turns a regression back into a hang into a
                # failure.  It sits inside the transaction, and the stream is
                # closed in the finally, because a timeout fires only once:
                # outside, its cancel would land in the blocked statement and
                # the transaction's ROLLBACK would then block on the same
                # connection lock with nothing left to cancel it (#126.2).
                try:
                    async with asyncio.timeout(30):
                        assert await anext(held) == (1,)
                        with pytest.raises(RuntimeError, match="aclosing"):
                            await tx.execute("SELECT 1")
                finally:
                    await held.aclose()
                assert await tx.execute("SELECT 1") == [(1,)]
            assert c.info.transaction_status == TransactionStatus.IDLE

    @pytest.mark.parametrize("raise_inside", [False, True])
    async def test_aclose_streams_lets_the_connection_exit(self, raise_inside):
        """psycopg's connection `async with` commits (or rolls back) on
        exit under the connection lock, which a held stream owns; without
        aclose_streams() the exit hung (#126.1)."""

        class Boom(Exception):
            pass

        # A timeout fires only once, but here a single cancel is enough: it
        # lands in psycopg's commit/rollback and nothing else takes the lock.
        async with asyncio.timeout(30):
            try:
                async with await psycopg.AsyncConnection.connect(
                    DSN, autocommit=True
                ) as c:
                    db = PsycopgDB(c)
                    held = db.stream(f"SELECT generate_series(1, {BIG})")
                    assert await anext(held) == (1,)
                    await db.aclose_streams()
                    if raise_inside:
                        raise Boom
            except Boom:
                pass
        assert c.closed
        with pytest.raises(StopAsyncIteration):
            await anext(held)

    async def test_second_wrapper_waits_for_first_wrappers_stream(self):
        """Open-stream state is per connection: a second PsycopgDB over the
        same connection used to block on the lock forever (#126.3)."""
        async with await psycopg.AsyncConnection.connect(DSN, autocommit=True) as c:
            a = PsycopgDB(c, stream_wait_timeout=0.2)
            b = PsycopgDB(c, stream_wait_timeout=0.2)
            held = a.stream(f"SELECT generate_series(1, {BIG})")
            # Inside the connection block with the stream closed in the
            # finally, for the same reason as in the held-stream test above.
            try:
                async with asyncio.timeout(30):
                    assert await anext(held) == (1,)
                    with pytest.raises(RuntimeError, match="aclosing"):
                        await b.execute("SELECT 1")
                    await b.aclose_streams()
                    assert await b.execute("SELECT 1") == [(1,)]
            finally:
                await held.aclose()
