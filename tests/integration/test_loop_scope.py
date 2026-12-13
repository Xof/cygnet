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
# (a slow statement holding the lock while a second one queues), so the pair
# only passes when all tests and the fixture share one loop.

from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.integration


async def _contend(conn) -> None:
    # pg_sleep keeps the first statement holding the connection lock long
    # enough for the second to queue behind it.
    slow, fast = await asyncio.gather(
        conn.execute("SELECT pg_sleep(0.02)"), conn.execute("SELECT 1")
    )
    assert (await fast.fetchone()) == (1,)
    await slow.fetchone()


async def test_first_contended_use_binds_connection_lock(conn):
    await _contend(conn)


async def test_second_contended_use_on_a_later_test_still_works(conn):
    await _contend(conn)
