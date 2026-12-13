---
id: 0041
title: ResourceWarning and unraisable-exception warnings are test errors
date: 2026-12-12
status: Accepted
summary: pytest's filterwarnings turns ResourceWarning and PytestUnraisableExceptionWarning into errors for every test run under the project's pytest configuration.
---

# 0041. ResourceWarning and unraisable-exception warnings are test errors

## Context

Test runs printed "unclosed event loop" `ResourceWarning`s (#116). Their
source was sync tests that spun up their own loop with `asyncio.run()`. As
warnings they scrolled past and recurred unnoticed. Cygnet is an async library whose adapters own connections,
cursors and generators, so a leaked loop or socket in a test is plausibly a
leak in the code under test.

## Decision

`[tool.pytest.ini_options]` in `pyproject.toml` sets

```toml
filterwarnings = [
    "error::ResourceWarning",
    "error::pytest.PytestUnraisableExceptionWarning",
]
```

so either warning fails the test that triggers it. The setting applies to every
pytest run using the project configuration: the unit suite, the integration
suite and `bench/`. The leaking tests were converted to async in the same
change.

## Alternatives considered

- **Leave them as warnings** — they had already been ignored long enough to
  accumulate.
- **Error on all warnings (`error`)** — catches deprecation noise from
  dependencies that Cygnet cannot fix, and would make upgrades fail for
  reasons unrelated to Cygnet. The two chosen categories are the ones that
  indicate a leak.
- **Per-test or per-module marks** — opt-in, so new tests would not be
  covered.

## Consequences

- The filter caught a second leak at once: the bench SQLAlchemy engine
  fixtures disposed their engines through an event loop they never closed,
  which turned the CI benchmark job red after every benchmark had passed
  (fixed in #124).
- A test that leaks an event loop, socket, file or connection now fails, with
  the warning as the error. New tests that build their own loop must close it.
- Unraisable exceptions (an exception in `__del__` or a finalizer, such as an
  asyncgen cleanup task failing) surface as failures rather than log lines.
- Such failures can appear in the test that happens to be running when the
  garbage collector runs, not the one that leaked. That can make them harder to
  pin to the test that leaked.
