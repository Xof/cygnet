# test_loop_scope.py — Regression guard for the integration `conn` fixture's
# event-loop scope.
#
# `conn` is module-scoped, so one psycopg connection serves every test in a
# module.  psycopg guards the connection with an asyncio.Lock, and a lock binds
# to the running loop the first time two coroutines contend for it.  If tests
# ran on per-function loops (the pytest-asyncio default) while the connection
# lived on the module loop, the first contended use in one test would bind the
# lock to that test's loop and the next test's contended use would raise
# "bound to a different event loop".  Each test below forces contention
# deterministically (the test holds the lock itself while a statement queues
# behind it), so the pair only passes when all tests and the fixture share one
# loop.

from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.integration


async def _contend(conn) -> None:
    # An explicit barrier instead of a slow statement: a pg_sleep only makes
    # contention likely, and a run where nothing contended would pass without
    # binding the lock to a loop, i.e. without testing anything.  Holding the
    # lock here and releasing it only once the statement is observed queued
    # makes contention certain.  asyncio.Lock exposes no public "has waiters"
    # check, so this reads its private _waiters deque (None until first wait).
    lock = conn.lock
    async with lock:
        queued = asyncio.create_task(conn.execute("SELECT 1"))
        for _ in range(1000):
            if getattr(lock, "_waiters", None):
                break
            if queued.done():
                # Finished without ever waiting.  If it failed (e.g. the lock
                # is bound to another loop), re-raise that real error.
                # Otherwise execute() did not take conn.lock at all, and the
                # test would pass without exercising any contention.
                queued.result()
                pytest.fail("execute did not wait on conn.lock")
            await asyncio.sleep(0)
        else:
            queued.cancel()
            pytest.fail("statement never queued on the connection lock")
    cur = await queued
    assert (await cur.fetchone()) == (1,)


async def test_first_contended_use_binds_connection_lock(conn):
    await _contend(conn)


async def test_second_contended_use_on_a_later_test_still_works(conn):
    await _contend(conn)
