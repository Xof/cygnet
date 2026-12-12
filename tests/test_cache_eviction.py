# test_cache_eviction.py — failed-build eviction seen through the executor.
#
# cygnet.create / cygnet.save build a TableProxy for type(obj) themselves
# rather than going through cygnet.Table, so they are separate entry points to
# the proxy and metadata caches.  These tests pin the invariant from
# cygnet/meta.py ("every cached entry is fully initialised") for those entry
# points: a failed build leaves nothing cached, even while the exception — and
# so the failing frame — is still held.  The cygnet.Table path is covered in
# test_meta.py.

from __future__ import annotations

import pytest

import cygnet
from cygnet.meta import _cache
from cygnet.proxy import _proxy_cache
from tests.conftest import FakeDB


@pytest.mark.parametrize("op", [cygnet.create, cygnet.save], ids=["create", "save"])
async def test_create_save_non_dataclass_obj_raises_and_evicts(op):
    class NotDC:
        pass

    db = FakeDB()
    with pytest.raises(TypeError, match="NotDC is not a dataclass") as exc:
        await op(db, NotDC())
    # exc keeps the traceback, and with it the half-built proxy, alive here.
    assert exc.value.__traceback__ is not None
    assert NotDC not in _proxy_cache
    assert NotDC not in _cache
    with pytest.raises(TypeError, match="NotDC is not a dataclass"):
        await op(db, NotDC())
    assert db.calls == []
