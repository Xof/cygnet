---
id: 0036
title: T6. CI coverage is combined in-repo; Codecov removed
date: 2026-12-12
status: Accepted
summary: Each unit and integration leg uploads its own coverage data file and a report-only job combines them into one figure in the job summary, replacing Codecov.
---

# 0036. T6. CI coverage is combined in-repo; Codecov removed

## Context

Coverage was uploaded to Codecov from each job. Every upload failed: there was no `CODECOV_TOKEN`, main is a protected branch, and tokenless uploads are refused. `fail_ci_if_error: false` hid the failures, so no coverage report existed at all. The per-job figures that were produced understated the adapters: `cygnet/psycopg_db.py` is exercised only by the integration legs and showed 0% in the unit job, so no single leg gave the real number.

## Decision

Each unit and integration leg sets `COVERAGE_FILE=.coverage.<leg>` and uploads that file as a `coverage-*` artifact (`include-hidden-files: true`, because every coverage data file is a dotfile). A `coverage` job, which `needs` unit and integration, downloads the artifacts, runs `coverage combine` (workable because `[tool.coverage.run] relative_files = true` stores paths relative to the checkout) and writes a markdown report to the step summary, listing the legs it included. The job runs on `!cancelled() && github.event_name != 'schedule'`, so a failing test leg still gets a report. It is report-only: there is no `fail_under`, and it is `continue-on-error` so a red coverage job never turns the run red, which would also stop the bench job's lookup of the last successful main run for its baseline. The first combined figure was 98%.

## Alternatives considered

- **Add a Codecov token** — adds an external service and a repository secret to maintain, for a report nobody was consulting; rejected.
- **Accept per-job figures and document the caveat** — the figures are misleading for the adapters (0% for `psycopg_db.py` in the unit job), and a documented caveat does not make the number usable; rejected.

## Consequences

- One combined figure per dispatched run, visible in the run's job summary and not on PRs (see 0035). There is no coverage history or PR annotation, which Codecov would have provided.
- Coverage data artifacts are kept for 7 days.
- Coverage is not gated: a drop is visible but does not fail anything. A threshold can be added later if wanted.
- A leg that fails before pytest (format, lint, mypy) uploads nothing, so the combined figure can miss it; the summary lists the legs included so this is visible.
