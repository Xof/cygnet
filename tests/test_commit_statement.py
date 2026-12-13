# test_commit_statement.py — Unit tests for cygnet._commit.is_commit_statement,
# the matcher both reference adapters use to decide whether a statement's
# ROLLBACK status tag means "COMMIT on an aborted transaction" (#61, #95).
# Pins the accepted spellings (COMMIT/END, WORK/TRANSACTION, AND [NO] CHAIN,
# trailing ";", any case and spacing) and that look-alikes are rejected.

from __future__ import annotations

import pytest

from cygnet._commit import is_commit_statement


@pytest.mark.parametrize(
    "sql",
    [
        "COMMIT",
        "commit",
        "  Commit  ",
        "COMMIT;",
        "COMMIT ;",
        "END",
        "end;",
        "COMMIT WORK",
        "COMMIT TRANSACTION",
        "END WORK",
        "END TRANSACTION;",
        "COMMIT AND CHAIN",
        "COMMIT AND NO CHAIN",
        "commit work and no chain;",
        "END TRANSACTION AND CHAIN",
        "\n\tCOMMIT\n  WORK\t;\n",
    ],
)
def test_commit_spellings_match(sql: str) -> None:
    assert is_commit_statement(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "ROLLBACK",
        "ABORT",
        "BEGIN",
        "COMMIT PREPARED 'gid'",
        "COMMITX",
        "COMMITWORK",
        "COMMIT WORK TRANSACTION",
        "COMMIT AND",
        "COMMIT CHAIN",
        "COMMIT;;",
        "COMMIT; SELECT 1",
        "SELECT 'COMMIT'",
        "RELEASE SAVEPOINT s",
        "ENDING",
        "",
    ],
)
def test_non_commit_statements_do_not_match(sql: str) -> None:
    assert not is_commit_statement(sql)
