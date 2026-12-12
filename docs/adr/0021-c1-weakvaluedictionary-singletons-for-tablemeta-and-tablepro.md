---
id: 0021
title: C1. `WeakValueDictionary` singletons for `TableMeta` and `TableProxy`
date: 2026-04-29
status: Accepted
summary: TableMeta and TableProxy are per-class singletons in WeakValueDictionary caches, so identity comparisons hold without pinning model classes.
---

# 0021. C1. `WeakValueDictionary` singletons for `TableMeta` and `TableProxy`

Both classes implement a `__new__` + `_initialised` flag pattern that returns the cached instance for a given dataclass. The caches are `weakref.WeakValueDictionary` so a model class that goes out of scope (e.g., declared inside a test function) takes its meta/proxy with it.

**Why:** `cygnet.Table(MyModel)` is `cygnet.Table(MyModel)` — identity comparison (`b._table is X`) works elsewhere in the codebase because the proxy is the same object. Plain `dict` caching would pin every model class ever wrapped for the lifetime of the process, a slow leak for codebases that dynamically generate dataclasses (codegen, tests).

## Addendum (2026-12-12)

The `_initialised` flag was only safe single-threaded: both `__new__`s published the instance before building it, so a second thread could receive a half-built proxy or re-run introspection on a shared `TableMeta` (#67). The build now runs inside `__new__` under one module-level `threading.RLock` (`meta._BUILD_LOCK`) shared by both caches, and a `_ready` flag set as the last build step replaces `_initialised`. A lock-free fast path returns ready entries; the lock is reentrant because FK validation re-enters `TableMeta` (and `TableProxy` calls `TableMeta`) on the building thread, which receives its own in-progress instance. `WeakValueDictionary.setdefault` was rejected as the alternative: it is not atomic, and self/mutual FKs would still need an in-progress map. Concurrent first use of a model is now a documented guarantee (ARCHITECTURE.md invariants).

## Addendum (2026-12-12), fork safety

`_BUILD_LOCK` is also held across `fork()` through `os.register_at_fork` (acquire before; release in the parent and in the child; skipped where `register_at_fork` is absent, i.e. Windows). Without it, a child forked while another thread was mid-build would inherit the lock held by a thread that no longer exists and hang on its first build of any model, and could inherit half-built (not-ready) cache entries. Holding the lock across the fork guarantees no build is in progress at the fork point, the same pattern the stdlib `logging` module uses for its own lock. Cost: a fork waits for any in-flight model build.
