# _commit.py — Recognises commit statements for the reference adapters.
#
# PostgreSQL answers a commit on an aborted transaction by rolling back and
# reporting the status tag ROLLBACK, with no error (#61).  PsycopgDB and
# AsyncpgDB both turn that tag into an exception, but only when the statement
# they sent was a commit: an explicit ROLLBACK reports the same tag and is not
# a failure.  Keeping the matcher (and the error text) here gives both
# adapters one definition, so a spelling one of them accepts cannot slip past
# the other (#95).  This module imports no driver, so either adapter can use
# it without pulling in the other's optional dependency.

from __future__ import annotations

import re

# Detects the commit statements cygnet or a caller sends as a single plain
# statement; multi-statement strings are out of scope.  That covers COMMIT
# and its PostgreSQL synonym END, the optional noise word WORK or
# TRANSACTION, the optional AND [NO] CHAIN, and one trailing semicolon, in
# any case and with any whitespace between tokens.  SQL comments are not
# recognised, and COMMIT PREPARED is a different command whose status tag
# never reports ROLLBACK.
_COMMIT_RE = re.compile(
    r"\s*(?:COMMIT|END)"
    r"(?:\s+(?:WORK|TRANSACTION))?"
    r"(?:\s+AND\s+(?:NO\s+)?CHAIN)?"
    r"\s*;?\s*",
    re.IGNORECASE,
)

# Shared by both adapters so callers see the same explanation whichever
# driver raised it.
COMMIT_ROLLED_BACK_MESSAGE = (
    "COMMIT performed a ROLLBACK: the transaction had already "
    "been aborted by an earlier error, so none of its "
    "changes were committed"
)


def is_commit_statement(sql: str) -> bool:
    """Return True when ``sql`` is a single commit statement (see above)."""
    return _COMMIT_RE.fullmatch(sql) is not None
