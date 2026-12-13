# test_psycopg_db.py — Unit tests for the PsycopgDB adapter's own logic.
#
# A fake connection and a fake AsyncRawCursor (patched into
# cygnet.psycopg_db) stand in for psycopg, so these run without a server.
# They pin what the adapter sends and how it reacts to the cursor state:
# $N SQL passed through untouched (#65.1/#65.2), execute_one on a statement
# without a result set (#65.3), the autocommit warning (#65.4), the
# COMMIT-reported-as-ROLLBACK check and the per-stream savepoint (#61).
# tests/integration/test_psycopg_adapter.py checks the same behaviour
# against a real PostgreSQL.

from __future__ import annotations

import warnings
from collections.abc import AsyncIterator
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any

import pytest

psycopg = pytest.importorskip("psycopg")

from psycopg.pq import TransactionStatus  # noqa: E402

import cygnet.psycopg_db as psycopg_db  # noqa: E402
from cygnet.psycopg_db import PsycopgDB  # noqa: E402


class FakeConn:
    """Records every statement; scripted per-SQL cursor outcomes.

    ``results`` maps SQL text to (description, rows, statusmessage); any
    other statement behaves like a utility command (no result set).
    ``stream_rows`` feeds cursor.stream(); ``stream_error`` makes the
    stream raise after yielding those rows.
    """

    def __init__(self, *, autocommit: bool = True) -> None:
        self.autocommit = autocommit
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.log: list[tuple[str, Any]] = []
        self.results: dict[str, tuple[Any, list[tuple[Any, ...]], str]] = {}
        self.stream_rows: list[tuple[Any, ...]] = []
        self.stream_error: Exception | None = None
        self.stream_closed = False
        # Transaction status psycopg's stream cleanup leaves behind (e.g.
        # INERROR when its cancel aborted the transaction); None = unchanged.
        self.status_after_stream: TransactionStatus | None = None
        self.fail_on: str | None = None
        self.status_on_fail: TransactionStatus | None = None

    # The pre-#65 adapter used conn.cursor(); serving the same fake there
    # makes these tests fail on that code by behaviour, not by AttributeError.
    def cursor(self) -> FakeCursor:
        return FakeCursor(self)


class FakeCursor:
    def __init__(self, conn: FakeConn) -> None:
        self._conn = conn
        self.description: Any = None
        self.statusmessage: str | None = None
        self._rows: list[tuple[Any, ...]] = []

    async def __aenter__(self) -> FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def execute(self, sql: str, params: Any = None) -> None:
        self._conn.log.append((sql, params))
        if self._conn.fail_on is not None and sql.startswith(self._conn.fail_on):
            if self._conn.status_on_fail is not None:
                self._conn.info.transaction_status = self._conn.status_on_fail
            raise psycopg.errors.InFailedSqlTransaction("scripted failure")
        description, rows, status = self._conn.results.get(sql, (None, [], "OK"))
        self.description, self._rows, self.statusmessage = description, rows, status

    async def fetchall(self) -> list[tuple[Any, ...]]:
        if self.description is None:
            raise psycopg.ProgrammingError("the last operation didn't produce records")
        return self._rows

    async def fetchone(self) -> tuple[Any, ...] | None:
        if self.description is None:
            raise psycopg.ProgrammingError("the last operation didn't produce records")
        return self._rows[0] if self._rows else None

    async def stream(self, sql: str, params: Any = None) -> AsyncIterator[Any]:
        self._conn.log.append((sql, params))
        try:
            for row in self._conn.stream_rows:
                yield row
            if self._conn.stream_error is not None:
                raise self._conn.stream_error
        finally:
            self._conn.stream_closed = True
            if self._conn.status_after_stream is not None:
                self._conn.info.transaction_status = self._conn.status_after_stream


@pytest.fixture(autouse=True)
def fake_raw_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(psycopg_db, "AsyncRawCursor", FakeCursor, raising=False)


def _db(conn: FakeConn) -> PsycopgDB:
    return PsycopgDB(conn)  # type: ignore[arg-type]


def _sqls(conn: FakeConn) -> list[str]:
    return [sql for sql, _ in conn.log]


class TestPlaceholders:
    async def test_dollar_placeholders_and_percent_reach_the_cursor_unchanged(self):
        # #65.1/#65.2: no client-side rewrite, so %, repeated and reordered
        # $N, and $N inside a literal are left for the server to lex.
        conn = FakeConn()
        sql = "SELECT $2::text, $1::text, $1::text, 7 % 2, 'a%b', '$1 literal'"
        await _db(conn).execute(sql, ["first", "second"])
        assert conn.log == [(sql, ["first", "second"])]

    async def test_execute_one_and_stream_pass_sql_unchanged(self):
        conn = FakeConn()
        conn.results["SELECT $1 % $2"] = ((("x",),), [(1,)], "SELECT 1")
        conn.stream_rows = [(1,)]
        db = _db(conn)
        assert await db.execute_one("SELECT $1 % $2", [7, 2]) == (1,)
        assert [r async for r in db.stream("SELECT 'x%' || $1", ["y"])] == [(1,)]
        assert _sqls(conn) == ["SELECT $1 % $2", "SELECT 'x%' || $1"]


class TestExecute:
    async def test_returns_rows_for_statement_with_result_set(self):
        conn = FakeConn()
        conn.results["SELECT a FROM t"] = ((("a",),), [(1,), (2,)], "SELECT 2")
        assert await _db(conn).execute("SELECT a FROM t") == [(1,), (2,)]

    async def test_returns_empty_list_for_statement_without_result_set(self):
        assert await _db(FakeConn()).execute("UPDATE t SET a = 1") == []


class TestExecuteOne:
    async def test_returns_none_for_statement_without_result_set(self):
        # #65.3: UPDATE without RETURNING has no description; the protocol
        # promises None, as AsyncpgDB returns.
        conn = FakeConn()
        assert await _db(conn).execute_one("UPDATE t SET a = a WHERE false") is None

    async def test_returns_none_for_empty_result_set(self):
        conn = FakeConn()
        conn.results["SELECT 1 WHERE false"] = ((("c",),), [], "SELECT 0")
        assert await _db(conn).execute_one("SELECT 1 WHERE false") is None


class TestAutocommitWarning:
    def test_non_autocommit_connection_warns(self):
        with pytest.warns(RuntimeWarning, match="autocommit=True"):
            _db(FakeConn(autocommit=False))

    def test_autocommit_connection_does_not_warn(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            _db(FakeConn(autocommit=True))


class TestCommitOnAbortedTransaction:
    async def test_commit_answered_with_rollback_raises(self):
        # #61: PG reports COMMIT on an aborted transaction as ROLLBACK and
        # raises nothing; the adapter must turn that into an error.
        conn = FakeConn()
        conn.results["COMMIT"] = (None, [], "ROLLBACK")
        with pytest.raises(psycopg.errors.InFailedSqlTransaction, match="ROLLBACK"):
            await _db(conn).execute("COMMIT")

    @pytest.mark.parametrize(
        "sql",
        ["END", "COMMIT;", "commit work", "COMMIT AND NO CHAIN", "END TRANSACTION"],
    )
    async def test_other_commit_spellings_answered_with_rollback_raise(self, sql):
        # #95(b): the check matched only the bare word COMMIT, so END,
        # COMMIT WORK and the rest let an aborted transaction pass silently.
        conn = FakeConn()
        conn.results[sql] = (None, [], "ROLLBACK")
        with pytest.raises(psycopg.errors.InFailedSqlTransaction, match="ROLLBACK"):
            await _db(conn).execute(sql)

    async def test_successful_commit_and_plain_rollback_do_not_raise(self):
        conn = FakeConn()
        conn.results["COMMIT"] = (None, [], "COMMIT")
        conn.results["ROLLBACK"] = (None, [], "ROLLBACK")
        db = _db(conn)
        assert await db.execute("COMMIT") == []
        assert await db.execute("ROLLBACK") == []


def _savepoint_names(conn: FakeConn) -> list[str]:
    return [s for s in _sqls(conn) if "SAVEPOINT" in s]


class TestStreamSavepoint:
    async def test_no_savepoint_outside_a_transaction(self):
        conn = FakeConn()
        conn.stream_rows = [(1,), (2,)]
        rows = [r async for r in _db(conn).stream("SELECT x", [])]
        assert rows == [(1,), (2,)]
        assert _savepoint_names(conn) == []

    async def test_exhausted_stream_releases_its_savepoint(self):
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.stream_rows = [(1,), (2,)]
        rows = [r async for r in _db(conn).stream("SELECT x")]
        assert rows == [(1,), (2,)]
        sql = _sqls(conn)
        sp = sql[0].removeprefix("SAVEPOINT ")
        assert sql == ["SAVEPOINT " + sp, "SELECT x", f"RELEASE SAVEPOINT {sp}"]

    async def test_early_exit_that_aborted_rolls_back_after_closing_cursor(self):
        # #61: the cancel psycopg issues on early exit can abort the
        # transaction; rolling back to the stream's savepoint undoes that.
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.status_after_stream = TransactionStatus.INERROR
        conn.stream_rows = [(1,), (2,), (3,)]
        async with aclosing(_db(conn).stream("SELECT x")) as rows:
            async for _ in rows:
                break
            assert not conn.stream_closed
        # aclosing returned only after psycopg's generator was closed.
        assert conn.stream_closed
        sql = _sqls(conn)
        sp = sql[0].removeprefix("SAVEPOINT ")
        assert sql[2:] == [
            f"ROLLBACK TO SAVEPOINT {sp}",
            f"RELEASE SAVEPOINT {sp}",
        ]

    async def test_early_exit_that_did_not_abort_only_releases(self):
        # A late (GC-driven) cleanup may follow the caller's next write;
        # rolling back then would discard that write.
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.stream_rows = [(1,), (2,)]
        async with aclosing(_db(conn).stream("SELECT x")) as rows:
            async for _ in rows:
                break
        sql = _sqls(conn)
        sp = sql[0].removeprefix("SAVEPOINT ")
        assert sql[2:] == [f"RELEASE SAVEPOINT {sp}"]

    async def test_sql_error_mid_stream_leaves_transaction_aborted(self):
        # Same as the error from execute(): no savepoint rollback heals it.
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.status_after_stream = TransactionStatus.INERROR
        conn.stream_rows = [(1,)]
        conn.stream_error = psycopg.errors.DivisionByZero("boom")
        with pytest.raises(psycopg.errors.DivisionByZero):
            async for _ in _db(conn).stream("SELECT 1/0"):
                pass
        assert _sqls(conn)[1:] == ["SELECT 1/0"]

    async def test_non_sql_error_mid_stream_releases_savepoint(self):
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.stream_error = ValueError("decode failed")
        with pytest.raises(ValueError):
            async for _ in _db(conn).stream("SELECT x"):
                pass
        assert _sqls(conn)[-1].startswith("RELEASE SAVEPOINT")

    async def test_failed_savepoint_close_chains_original_error(self):
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.stream_error = ValueError("original")
        conn.fail_on = "RELEASE SAVEPOINT"
        with pytest.raises(psycopg.errors.InFailedSqlTransaction) as exc:
            async for _ in _db(conn).stream("SELECT x"):
                pass
        assert isinstance(exc.value.__cause__, ValueError)

    async def test_savepoint_close_after_transaction_ended_is_ignored(self):
        # The caller's COMMIT ran before a late cleanup; the savepoint went
        # with the transaction, so the failing RELEASE is not an error.
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        conn.fail_on = "RELEASE SAVEPOINT"
        conn.status_on_fail = TransactionStatus.IDLE
        conn.stream_rows = [(1,), (2,)]
        async with aclosing(_db(conn).stream("SELECT x")) as rows:
            async for _ in rows:
                break
        assert _sqls(conn)[-1].startswith("RELEASE SAVEPOINT")

    async def test_stream_savepoint_names_are_unique(self):
        conn = FakeConn()
        conn.info.transaction_status = TransactionStatus.INTRANS
        db = _db(conn)
        for _ in range(2):
            [r async for r in db.stream("SELECT x")]
        names = [s for s in _sqls(conn) if s.startswith("SAVEPOINT ")]
        assert len(set(names)) == 2
