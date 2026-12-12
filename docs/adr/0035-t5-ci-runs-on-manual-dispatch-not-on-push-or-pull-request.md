---
id: 0035
title: T5. CI runs on manual dispatch, not on push or pull request
date: 2026-12-12
status: Accepted
summary: The CI workflow triggers on workflow_dispatch (plus a weekly audit cron) and is run by hand after a block of work lands.
---

# 0035. T5. CI runs on manual dispatch, not on push or pull request

## Context

Work lands as stacks of small PRs merged one after another. With `push` and `pull_request` triggers, each PR cost two full pipeline runs (unit on Python 3.12/3.13, integration on PostgreSQL 14-18, build, dependency audit, benchmarks): one on the PR and one on the merge to main. Both ran against code that the next merge in the stack was about to supersede.

## Decision

`.github/workflows/ci.yml` triggers only on `workflow_dispatch` and the existing weekly cron, which runs only the dependency-audit job. The pipeline is dispatched by hand once a block of work has landed (`gh workflow run ci.yml --ref main`), or on a branch when a result is wanted before merging (`--ref my-branch`). The benchmark job's baseline download and delta comparison, previously keyed on the `pull_request` event, are keyed on `github.ref != 'refs/heads/main'`: a run on any ref other than main is diffed against main's last successful bench artifact. The local pre-push check (`just check`: format check, lint, type check, unit tests) and the post-landing dispatch are the two gates.

## Alternatives considered

- **Keep push and pull_request triggers** — rejected on cost: two matrix runs per PR, most of them against code about to be replaced by the next PR in the stack.
- **Keep only one of the two triggers** — halves the cost, but still runs the full matrix once per merged PR.
- **Concurrency cancellation or path filters** — do not help here: each merge is a distinct commit that touches code, so there is nothing to cancel or skip.

## Consequences

- No check gates a merge automatically and PRs show no status checks. A red run is found after landing and fixed forward; keeping the dispatched run green remains part of finishing a block of work.
- Integration tests (which need PostgreSQL) run only on a dispatch or locally via `just test-all`; `just check` does not run them.
- Benchmark artifacts and coverage uploads exist only for dispatched runs. The delta table appears only for runs on a ref other than main, and a baseline can be missing or old if main has not been dispatched recently; the comparison step then reports that no baseline is available.

## Addendum (2026-12-12), dependency groups and baseline lookup

Two tooling changes landed with the grind (#74). The `dev` and `bench` dependency sets moved from `[project.optional-dependencies]` extras to PEP 735 `[dependency-groups]`, so they no longer appear in the published wheel metadata or as `Provides-Extra` on PyPI; only `psycopg` and `asyncpg` remain extras. CI and the justfile install them with `uv sync --locked --group dev` (plus `--group bench` for the benchmark job), and the pip equivalent is `pip install --group bench -e .` (pip 25.1 or later).

The benchmark baseline is now found by querying the Actions artifacts API for the newest unexpired `bench-results` artifact whose workflow run was on the main branch, instead of taking the newest successful main run. That run is, after each Monday, the audit-only weekly schedule run, which succeeds without producing a bench artifact and would have shadowed the real baseline. The bench job uploads with `if: always()`, so a baseline can also come from a non-success run. The benchmark job stays advisory (ADR 0030).
