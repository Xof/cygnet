# test_meta_concurrency.py — first use of a model from several threads (#67).
#
# TableMeta and TableProxy publish into their caches before the build runs (a
# self/mutual FK needs to find the in-progress instance), so a second thread
# arriving mid-build used to see a half-built object.  These tests make the
# race deterministic: a patched get_type_hints parks the first builder inside
# introspection until the second thread has had every chance to read the
# cache.  With the build lock the second thread waits; without it, it returns
# early with a half-built proxy or re-runs introspection on the shared meta.

# No `from __future__ import annotations`: the function-local models below
# use eagerly evaluated annotations so their FK targets resolve.
import dataclasses
import os
import signal
import threading
import time
from typing import Annotated, Any

import pytest

import cygnet
import cygnet.meta as meta_mod
from cygnet.annotations import DBKey
from cygnet.meta import TableMeta, _cache
from cygnet.proxy import _proxy_cache

_WAIT = 5.0


def _park_first_introspection(monkeypatch: pytest.MonkeyPatch, target: type):
    """Make the first get_type_hints(target) call block until released.

    Returns (entered, release): `entered` is set once the first builder is
    inside introspection (and so holds whatever guard the build uses);
    setting `release` lets it continue.  Later calls pass straight through,
    so a second, unguarded build would complete while the first is parked.
    """
    real = meta_mod.get_type_hints
    entered = threading.Event()
    release = threading.Event()
    first = [True]

    def slow(obj: Any, *args: Any, **kwargs: Any) -> Any:
        if obj is target and first[0]:
            first[0] = False
            entered.set()
            release.wait(_WAIT)
        return real(obj, *args, **kwargs)

    monkeypatch.setattr(meta_mod, "get_type_hints", slow)
    return entered, release


def _run_two(fn, entered, release, snapshot=lambda r: None):
    """Run fn in two threads; the second starts once the first is parked.

    `snapshot` is applied to each result the moment fn returns, on the
    returning thread: the first builder later finishes the very object a
    racing caller received, so inspecting it after both threads end would
    hide that it was handed out half-built.
    """
    results: dict[int, Any] = {}

    def worker(i: int) -> None:
        try:
            r = fn()
            results[i] = ("ok", r, snapshot(r))
        except BaseException as e:  # noqa: BLE001 — surfaced via results
            results[i] = ("err", e, None)

    t0 = threading.Thread(target=worker, args=(0,))
    t0.start()
    assert entered.wait(_WAIT), "first builder never reached introspection"
    t1 = threading.Thread(target=worker, args=(1,))
    t1.start()
    # Give the second thread ample time to read the cache.  Unguarded, it
    # finishes here (half-built proxy / re-run introspection); guarded, it is
    # still blocked on the build lock.
    t1.join(0.2)
    release.set()
    t0.join(_WAIT)
    t1.join(_WAIT)
    assert not t0.is_alive() and not t1.is_alive(), "builder deadlocked"
    return results


def _model() -> type:
    @dataclasses.dataclass
    class W:
        id: Annotated[int, DBKey]
        name: str
        email: str

    return W


def test_concurrent_first_table_returns_fully_built_proxy(monkeypatch):
    W = _model()
    entered, release = _park_first_introspection(monkeypatch, W)
    results = _run_two(
        lambda: cygnet.Table(W),
        entered,
        release,
        snapshot=lambda p: (hasattr(p, "_meta"), hasattr(p, "email")),
    )
    assert results[0][0] == "ok", results[0]
    assert results[1][0] == "ok", results[1]
    p0, p1 = results[0][1], results[1][1]
    assert p0 is p1
    # A half-built proxy has neither _meta nor stamped columns.
    assert results[1][2] == (True, True)
    assert results[0][2] == (True, True)
    assert [f.attr_name for f in p1._meta.fields] == ["id", "name", "email"]
    assert p1.name.render_sql([]) == "ws.name"
    assert _proxy_cache.get(W) is p0


def test_concurrent_first_tablemeta_builds_once(monkeypatch):
    W = _model()
    entered, release = _park_first_introspection(monkeypatch, W)
    results = _run_two(
        lambda: TableMeta(W),
        entered,
        release,
        snapshot=lambda m: [f.attr_name for f in m.fields],
    )
    # Unguarded, the second thread re-ran introspection on the shared
    # instance: a spurious "more than one primary key" or doubled fields.
    assert results[0][0] == "ok", results[0]
    assert results[1][0] == "ok", results[1]
    m0, m1 = results[0][1], results[1][1]
    assert m0 is m1
    assert results[1][2] == ["id", "name", "email"]
    assert [f.attr_name for f in m0.fields] == ["id", "name", "email"]
    assert m0.pk is not None and m0.pk_idx == 0
    assert callable(m0.row_builder)
    assert _cache.get(W) is m0


def test_concurrent_failed_build_raises_in_both_and_leaves_no_entry(monkeypatch):
    @dataclasses.dataclass
    class NoPK:
        name: str

    entered, release = _park_first_introspection(monkeypatch, NoPK)
    results = _run_two(lambda: cygnet.Table(NoPK), entered, release)
    for i in (0, 1):
        kind, exc, _ = results[i]
        assert kind == "err" and isinstance(exc, TypeError), results[i]
        assert "no primary key" in str(exc)
    assert NoPK not in _cache
    assert NoPK not in _proxy_cache


def _self_ref_model() -> type:
    # A function-local class cannot name itself in an eagerly evaluated
    # annotation, so the annotations are attached before @dataclass runs;
    # dataclass() decorates in place, so the FK target is this very class.
    class Node:
        pass

    Node.__annotations__ = {
        "id": Annotated[int, DBKey],
        "parent_id": Annotated[int | None, cygnet.ForeignKey(Node)],
    }
    Node.parent_id = None  # type: ignore[attr-defined]
    return dataclasses.dataclass(Node)


def test_concurrent_self_fk_model_builds_under_reentrant_lock(monkeypatch):
    # FK validation re-enters TableMeta for the same class on the building
    # thread; the lock must be reentrant and hand back the in-progress meta.
    Node = _self_ref_model()
    entered, release = _park_first_introspection(monkeypatch, Node)
    results = _run_two(
        lambda: cygnet.Table(Node),
        entered,
        release,
        snapshot=lambda p: (hasattr(p, "_meta"), hasattr(p, "parent_id")),
    )
    assert results[0][0] == "ok", results[0]
    assert results[1][0] == "ok", results[1]
    assert results[1][2] == (True, True)
    assert results[0][1] is results[1][1]
    fk = results[0][1]._meta.foreign_keys[0]
    assert fk.foreign_key.target is Node


def test_concurrent_fk_target_built_by_other_thread(monkeypatch):
    # Characterization, not a regression test (it also passes without the
    # lock): thread 0 builds Child, which builds Parent inside its FK pass
    # while holding the lock; thread 1 asks for Parent meanwhile.  Guards
    # against the lock turning this cross-thread FK shape into a deadlock or
    # a second, different Parent meta.
    @dataclasses.dataclass
    class Parent:
        id: Annotated[int, DBKey]

    @dataclasses.dataclass
    class Child:
        id: Annotated[int, DBKey]
        parent_id: Annotated[int, cygnet.ForeignKey(Parent)]

    entered, release = _park_first_introspection(monkeypatch, Child)
    results: dict[int, Any] = {}

    def build(i: int, cls: type) -> None:
        try:
            results[i] = ("ok", TableMeta(cls))
        except BaseException as e:  # noqa: BLE001
            results[i] = ("err", e)

    t0 = threading.Thread(target=build, args=(0, Child))
    t0.start()
    assert entered.wait(_WAIT)
    t1 = threading.Thread(target=build, args=(1, Parent))
    t1.start()
    t1.join(0.2)
    release.set()
    t0.join(_WAIT)
    t1.join(_WAIT)
    assert results[0][0] == "ok" and results[1][0] == "ok", results
    assert results[1][1] is TableMeta(Parent)
    assert results[1][1].pk is not None


def test_aliased_proxy_is_ready():
    # AS() builds outside the cache; it must still read as a finished proxy.
    W = _model()
    a = cygnet.Table(W).AS("w2")
    assert a._ready is True
    assert cygnet.Table(W)._ready is True
    assert TableMeta(W)._ready is True


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")  # fork() with threads
def test_fork_during_build_leaves_child_usable(monkeypatch):
    # A child forked while another thread holds the build lock must still be
    # able to build models; otherwise it hangs forever on the inherited lock.
    W = _model()

    @dataclasses.dataclass
    class Other:
        id: Annotated[int, DBKey]

    entered, release = _park_first_introspection(monkeypatch, W)
    t0 = threading.Thread(target=cygnet.Table, args=(W,))
    t0.start()
    assert entered.wait(_WAIT)
    # The fork waits for the in-progress build, so let it finish shortly.
    threading.Timer(0.2, release.set).start()
    pid = os.fork()
    if pid == 0:  # pragma: no cover — runs in the child; reported via exit code
        try:
            ok = cygnet.Table(Other).id.render_sql([]) == "others.id"
            ok = ok and cygnet.Table(W)._ready
        except BaseException:
            ok = False
        os._exit(0 if ok else 1)
    deadline = time.monotonic() + _WAIT
    status = None
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        t0.join(_WAIT)
        pytest.fail("forked child hung on the inherited build lock")
    t0.join(_WAIT)
    assert os.waitstatus_to_exitcode(status) == 0
