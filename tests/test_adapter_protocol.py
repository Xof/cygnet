# test_adapter_protocol.py — Structural-conformance check for every db adapter.
#
# DBAdapter is a runtime_checkable Protocol, and its data members (the
# transaction-guard attributes) count toward isinstance().  Nothing else in
# the suite asserts this, which is how FakeDB drifted out of conformance when
# `_transaction_task` was added: it kept working only because
# cygnet.transaction() assigns the attribute itself.  A real adapter that
# forgot the attribute would fail the same isinstance() check.

from __future__ import annotations

from types import SimpleNamespace

import pytest

import cygnet
from tests.conftest import DefaultsFakeDB, FakeDB


def _psycopg_db() -> object:
    pytest.importorskip("psycopg")
    from cygnet.psycopg_db import PsycopgDB

    # The constructor reads only `autocommit` (to warn when it is off) and
    # stores the connection; nothing else on it is touched here.
    return PsycopgDB(SimpleNamespace(autocommit=True))  # type: ignore[arg-type]


def _asyncpg_db() -> object:
    pytest.importorskip("asyncpg")
    from cygnet.asyncpg_db import AsyncpgDB

    return AsyncpgDB(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "factory",
    [FakeDB, DefaultsFakeDB, _psycopg_db, _asyncpg_db],
    ids=["FakeDB", "DefaultsFakeDB", "PsycopgDB", "AsyncpgDB"],
)
def test_adapter_satisfies_dbadapter_protocol(factory) -> None:
    assert isinstance(factory(), cygnet.DBAdapter)
