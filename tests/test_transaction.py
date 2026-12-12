# test_transaction.py — Tests for cygnet.transaction() context manager.
#
# Uses a separate FakeTransactionalDB (not the conftest FakeDB) that logs
# every SQL statement as a string, including transaction control commands
# (BEGIN, COMMIT, ROLLBACK, SAVEPOINT, RELEASE).  Tests verify the correct
# sequence of statements for normal commits, exception rollbacks, nested
# savepoints, and _in_transaction flag management.

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import cygnet


class FakeTransactionalDB:
    """Records all executed statements including BEGIN/COMMIT/SAVEPOINT."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self._in_transaction = False

    async def execute(self, sql: str, params: list | None = None) -> list:
        self.log.append(sql)
        return []

    async def execute_one(self, sql: str, params: list | None = None) -> Any:
        self.log.append(sql)
        return None


class TestTransaction:
    async def test_commit_on_success(self):
        db = FakeTransactionalDB()
        async with cygnet.transaction(db):
            pass
        assert db.log == ["BEGIN", "COMMIT"]

    async def test_rollback_on_exception(self):
        db = FakeTransactionalDB()
        with pytest.raises(ValueError):
            async with cygnet.transaction(db):
                raise ValueError("boom")
        assert db.log == ["BEGIN", "ROLLBACK"]

    async def test_nested_becomes_savepoint(self):
        db = FakeTransactionalDB()
        async with cygnet.transaction(db) as tx:
            async with cygnet.transaction(tx):
                pass
        assert db.log[0] == "BEGIN"
        assert any("SAVEPOINT" in s and "ROLLBACK" not in s for s in db.log)
        assert any("RELEASE SAVEPOINT" in s for s in db.log)
        assert db.log[-1] == "COMMIT"

    async def test_nested_rollback_to_savepoint(self):
        db = FakeTransactionalDB()
        with pytest.raises(ValueError):
            async with cygnet.transaction(db) as tx:
                async with cygnet.transaction(tx):
                    raise ValueError("inner boom")
        assert any("ROLLBACK TO SAVEPOINT" in s for s in db.log)
        assert db.log[-1] == "ROLLBACK"

    async def test_inner_rollback_outer_commits(self):
        """Primary savepoint use case: inner fails, outer catches and commits."""
        db = FakeTransactionalDB()
        async with cygnet.transaction(db) as tx:
            try:
                async with cygnet.transaction(tx):
                    raise ValueError("inner boom")
            except ValueError:
                pass  # outer catches, continues
        assert db.log[0] == "BEGIN"
        assert any("ROLLBACK TO SAVEPOINT" in s for s in db.log)
        assert db.log[-1] == "COMMIT"

    async def test_new_transaction_after_rollback(self):
        """After a rollback, _in_transaction should be reset so a new one works."""
        db = FakeTransactionalDB()
        with pytest.raises(ValueError):
            async with cygnet.transaction(db):
                raise ValueError("boom")
        assert not db._in_transaction
        async with cygnet.transaction(db):
            pass
        assert db.log == ["BEGIN", "ROLLBACK", "BEGIN", "COMMIT"]

    async def test_transaction_returns_same_db(self):
        db = FakeTransactionalDB()
        async with cygnet.transaction(db) as tx:
            assert tx is db

    async def test_transaction_instance_reuse_does_not_leak_savepoint(self):
        """Reusing a transaction object across two `async with` blocks must
        not emit RELEASE SAVEPOINT against a fresh BEGIN/COMMIT.
        """
        db = FakeTransactionalDB()
        # First use: nested, so the inner instance acquires a savepoint.
        async with cygnet.transaction(db) as tx:
            inner = cygnet.transaction(tx)
            async with inner:
                pass
        # Second use of the SAME inner instance: now top-level, must
        # produce BEGIN/COMMIT — not RELEASE SAVEPOINT against the new BEGIN.
        async with inner:
            pass
        # Last two log entries should be BEGIN, COMMIT — not a stray
        # RELEASE SAVEPOINT from the prior savepoint name.
        assert db.log[-2:] == ["BEGIN", "COMMIT"]
        assert not any("RELEASE SAVEPOINT" in s for s in db.log[-2:])

    async def test_cross_task_nesting_raises(self):
        """S10: a second asyncio task that nests into a transaction
        opened by a *different* task must raise.  The ``_in_transaction``
        flag lives on the db adapter, not the task; without the guard a
        silently-nested SAVEPOINT would run inside the other task's
        transaction and corrupt commit boundaries.
        """
        import asyncio

        db = FakeTransactionalDB()

        # Two Events deterministically interleave the tasks:
        # 1. task_a enters its transaction and signals task_a_inside.
        # 2. The test task tries to enter (must raise).
        # 3. task_a_can_exit is set so task_a can finish cleanly.
        task_a_inside = asyncio.Event()
        task_a_can_exit = asyncio.Event()

        async def task_a():
            async with cygnet.transaction(db):
                task_a_inside.set()
                await task_a_can_exit.wait()

        task_a_handle = asyncio.create_task(task_a())
        await task_a_inside.wait()
        try:
            with pytest.raises(RuntimeError, match="different asyncio task"):
                async with cygnet.transaction(db):
                    pass
        finally:
            task_a_can_exit.set()
            await task_a_handle

    async def test_sequential_cross_task_transactions_work(self):
        """Cross-task usage is only a problem when *concurrent*; sequential
        transactions on the same db from different tasks must work, since
        the outermost ``__aexit__`` clears both ``_in_transaction`` and
        ``_transaction_task``.
        """
        import asyncio

        db = FakeTransactionalDB()

        async def task_a():
            async with cygnet.transaction(db):
                pass

        await asyncio.create_task(task_a())
        # task_a is finished; ownership is cleared.  Entering here (in
        # the test task) must take the outermost BEGIN path, not raise.
        async with cygnet.transaction(db):
            pass
        assert db.log == ["BEGIN", "COMMIT", "BEGIN", "COMMIT"]

    async def test_in_transaction_resets_when_commit_raises(self):
        """If COMMIT itself raises, _in_transaction must still be reset so a
        subsequent transaction on the same connection takes the BEGIN path
        rather than (incorrectly) treating itself as nested.
        """

        class FailFirstCommitDB(FakeTransactionalDB):
            def __init__(self) -> None:
                super().__init__()
                self._commits_seen = 0

            async def execute(self, sql: str, params: list | None = None) -> list:
                self.log.append(sql)
                if sql == "COMMIT":
                    self._commits_seen += 1
                    if self._commits_seen == 1:
                        raise RuntimeError("commit failed")
                return []

        db = FailFirstCommitDB()
        with pytest.raises(RuntimeError, match="commit failed"):
            async with cygnet.transaction(db):
                pass
        assert db._in_transaction is False
        # The next transaction must take the BEGIN path.  If the prior
        # finally block was missing, _in_transaction would still be True
        # and this would emit SAVEPOINT instead.
        async with cygnet.transaction(db):
            pass
        assert db.log[-2:] == ["BEGIN", "COMMIT"]

    async def test_nested_rollback_releases_savepoint(self):
        """S33: a savepoint rolled back on the error path is also RELEASEd, so
        it doesn't linger on the transaction's savepoint stack when the outer
        block catches the inner exception and continues."""
        db = FakeTransactionalDB()
        async with cygnet.transaction(db) as tx:
            try:
                async with cygnet.transaction(tx):
                    raise ValueError("inner boom")
            except ValueError:
                pass
        rollback_to = next(s for s in db.log if s.startswith("ROLLBACK TO SAVEPOINT"))
        sp = rollback_to.removeprefix("ROLLBACK TO SAVEPOINT ")
        release = f"RELEASE SAVEPOINT {sp}"
        assert release in db.log
        # RELEASE comes after the matching ROLLBACK TO SAVEPOINT.
        assert db.log.index(release) > db.log.index(rollback_to)

    async def test_rollback_failure_chains_original_exception(self):
        """B8: if the body raises and the outer ROLLBACK then also fails, the
        rollback error must not silently replace the original — the real error
        is preserved as __cause__ (and the flags still reset)."""

        class RollbackFailsDB(FakeTransactionalDB):
            async def execute(self, sql: str, params: list | None = None) -> list:
                self.log.append(sql)
                if sql == "ROLLBACK":
                    raise RuntimeError("rollback failed")
                return []

        db = RollbackFailsDB()
        with pytest.raises(RuntimeError, match="rollback failed") as exc_info:
            async with cygnet.transaction(db):
                raise ValueError("original boom")
        assert isinstance(exc_info.value.__cause__, ValueError)
        assert str(exc_info.value.__cause__) == "original boom"
        assert db._in_transaction is False

    async def test_nested_savepoint_rollback_failure_chains_original(self):
        """B8 (nested): a failing ROLLBACK TO SAVEPOINT must likewise chain the
        original exception rather than silently replacing it."""

        class SavepointRollbackFailsDB(FakeTransactionalDB):
            async def execute(self, sql: str, params: list | None = None) -> list:
                self.log.append(sql)
                if sql.startswith("ROLLBACK TO SAVEPOINT"):
                    raise RuntimeError("savepoint rollback failed")
                return []

        db = SavepointRollbackFailsDB()
        with pytest.raises(RuntimeError, match="savepoint rollback failed") as exc:
            async with cygnet.transaction(db) as tx:
                async with cygnet.transaction(tx):
                    raise ValueError("inner boom")
        assert isinstance(exc.value.__cause__, ValueError)
        assert str(exc.value.__cause__) == "inner boom"


class YieldingTransactionalDB(FakeTransactionalDB):
    """execute() yields to the event loop, as every real driver does, which
    opens the window between sending BEGIN and getting its reply."""

    def __init__(self) -> None:
        super().__init__()
        self._transaction_task: Any = None

    async def execute(self, sql: str, params: list | None = None) -> list:
        self.log.append(sql)
        await asyncio.sleep(0)
        return []


class TestTransactionOwnershipAndReentry:
    async def test_concurrent_outermost_entries_race_raises(self):
        """#62: a second task entering while the first awaits BEGIN must hit
        the cross-task guard, not also take the outermost path (whose
        ROLLBACK would discard the first task's work)."""
        db = YieldingTransactionalDB()
        release = asyncio.Event()

        async def first() -> None:
            async with cygnet.transaction(db):
                await release.wait()

        async def second() -> None:
            try:
                async with cygnet.transaction(db):
                    pass
            finally:
                release.set()

        results = await asyncio.gather(first(), second(), return_exceptions=True)
        assert results[0] is None
        assert isinstance(results[1], RuntimeError)
        assert "different asyncio task" in str(results[1])
        assert db.log == ["BEGIN", "COMMIT"]
        assert db._in_transaction is False
        assert db._transaction_task is None

    async def test_begin_failure_releases_the_claim(self):
        """#62: ownership is claimed before BEGIN is awaited, so a failing
        BEGIN must undo the claim and leave the instance enterable."""

        class BeginFailsOnceDB(YieldingTransactionalDB):
            async def execute(self, sql: str, params: list | None = None) -> list:
                await super().execute(sql, params)
                if sql == "BEGIN" and self.log.count("BEGIN") == 1:
                    raise RuntimeError("begin failed")
                return []

        db = BeginFailsOnceDB()
        tx = cygnet.transaction(db)
        with pytest.raises(RuntimeError, match="begin failed"):
            async with tx:
                pass
        assert db._in_transaction is False
        assert db._transaction_task is None
        async with tx:
            pass
        assert db.log == ["BEGIN", "BEGIN", "COMMIT"]

    async def test_cancel_during_begin_releases_the_claim(self):
        db = YieldingTransactionalDB()

        async def enter() -> None:
            async with cygnet.transaction(db):
                pass

        task = asyncio.create_task(enter())
        await asyncio.sleep(0)  # task is now awaiting inside BEGIN
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db._in_transaction is False
        assert db._transaction_task is None

    async def test_reentering_an_active_instance_raises(self):
        """#62: nested re-entry of one instance used to RELEASE its savepoint
        twice and skip COMMIT, wedging the connection.  It must raise before
        any SQL and leave the outer transaction to commit normally."""
        db = FakeTransactionalDB()
        tx = cygnet.transaction(db)
        async with tx:
            with pytest.raises(RuntimeError, match="already active"):
                async with tx:
                    pass
        assert db.log == ["BEGIN", "COMMIT"]
        assert db._in_transaction is False
        # Exit cleared the active mark, so sequential reuse still works.
        async with tx:
            pass
        assert db.log[-2:] == ["BEGIN", "COMMIT"]

    async def test_reentry_check_survives_a_failing_exit(self):
        """A COMMIT that raises still clears the active mark."""

        class CommitFailsDB(FakeTransactionalDB):
            async def execute(self, sql: str, params: list | None = None) -> list:
                self.log.append(sql)
                if sql == "COMMIT" and self.log.count("COMMIT") == 1:
                    raise RuntimeError("commit failed")
                return []

        db = CommitFailsDB()
        tx = cygnet.transaction(db)
        with pytest.raises(RuntimeError, match="commit failed"):
            async with tx:
                pass
        async with tx:
            pass
        assert db.log == ["BEGIN", "COMMIT", "BEGIN", "COMMIT"]
