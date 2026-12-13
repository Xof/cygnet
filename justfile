set dotenv-load := true

# Pytest invocation flows through `uv run` so the runner picks up the
# lockfile-pinned pytest from .venv.  All test recipes share this
# variable for one-place updates.
pytest := "uv run python -m pytest"

# Cygnet uses uv as the canonical package + venv manager (OQ3 resolved
# 2026-05-22).  `uv sync` reads uv.lock for reproducible installs and
# creates `.venv` automatically.  `uv run` invokes a command inside the
# managed venv without needing explicit activation.  Direct `pytest` /
# `ruff` / `mypy` calls below all flow through `uv run` so they pick up
# the lockfile-pinned versions.

# ── Default ───────────────────────────────────────────────────────────────────

default:
    @just --list

# ── Environment ───────────────────────────────────────────────────────────────

# Create venv and install all dev dependencies (lockfile-pinned).
bootstrap:
    uv sync --group dev
    @echo "Run: source .venv/bin/activate"

# Re-sync dependencies into .venv from pyproject.toml + uv.lock.
install:
    uv sync --group dev

# ── Linting and types ─────────────────────────────────────────────────────────

lint:
    uv run ruff check cygnet tests bench

lint-fix:
    uv run ruff check --fix cygnet tests bench

fmt:
    uv run ruff format cygnet tests bench

fmt-check:
    uv run ruff format --check cygnet tests bench

typecheck:
    uv run mypy cygnet

# bench/ needs the bench dependency group to resolve its imports; `--group`
# installs it on demand so this works without `just bootstrap-bench`.
typecheck-bench:
    uv run --group bench mypy bench

# ── Tests ─────────────────────────────────────────────────────────────────────

# Unit + builder + mapping tests (no database required)
test:
    {{ pytest }} tests/ --ignore=tests/integration \
        -v --cov=cygnet --cov-report=term-missing

# Integration tests — expects CYGNET_TEST_DSN in environment or .env
test-integration:
    {{ pytest }} tests/integration -v -m integration

# Full suite — spins up Docker PostgreSQL, runs everything, tears it down
test-all: pg-up
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'just pg-down' EXIT
    export CYGNET_TEST_DSN="postgresql://cygnet:cygnet@localhost:5555/cygnet_test"
    {{ pytest }} tests/ -v --cov=cygnet --cov-report=term-missing

# Full pre-push check: fmt, lint, types (library + bench), unit tests
check: fmt-check lint typecheck typecheck-bench test

# ── Benchmarks ────────────────────────────────────────────────────────────────
# Bench dependencies live in the `bench` dependency group so regular dev installs
# stay light.  Run `just bootstrap-bench` once to install them.

# Add the bench dependency group to the existing venv.
bootstrap-bench:
    uv sync --group dev --group bench

# Render + overhead benchmarks (no DB needed).  Fast (~5s); good for
# regression-checking Cygnet's hot rendering paths during development.
bench:
    {{ pytest }} bench/test_render.py bench/test_overhead.py \
        --benchmark-only

# Function-level hotspot profile (cProfile self-time + timeit ns/op) over the
# render / full-path / hydration workloads, FakeDB-isolated.  Answers "which
# function owns the time?" where `bench` answers "did it get slower?".  Pass
# extra args through, e.g. `just profile 20000 --save`.
profile *ARGS:
    uv run python -m bench.profile_hotspots {{ ARGS }}

# E2E benchmarks against a Dockerised PG.  Spins up the container,
# runs against it, tears it down.  Slower (~30s) — these measure
# total wall time including PG round-trip.
bench-e2e: pg-up
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'just pg-down' EXIT
    export CYGNET_TEST_DSN="postgresql://cygnet:cygnet@localhost:5555/cygnet_test"
    {{ pytest }} bench/test_e2e.py --benchmark-only

# Full bench suite: render + overhead + e2e + cross-ORM comparison.
bench-all: pg-up
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'just pg-down' EXIT
    export CYGNET_TEST_DSN="postgresql://cygnet:cygnet@localhost:5555/cygnet_test"
    {{ pytest }} bench/ --benchmark-only \
        --benchmark-json=bench-result.json \
        --benchmark-columns=median,min,max,iqr,ops

# ── Docker PostgreSQL ─────────────────────────────────────────────────────────

pg-up:
    docker run --rm -d \
        --name cygnet-test-pg \
        -e POSTGRES_USER=cygnet \
        -e POSTGRES_PASSWORD=cygnet \
        -e POSTGRES_DB=cygnet_test \
        -p 5555:5432 \
        postgres:18-alpine \
        postgres -c fsync=off -c synchronous_commit=off -c full_page_writes=off
    @echo "Waiting for PostgreSQL..."
    @until docker exec cygnet-test-pg pg_isready -U cygnet -q; do sleep 0.2; done
    @echo "PostgreSQL ready."

pg-down:
    docker stop cygnet-test-pg 2>/dev/null || true

pg-psql:
    docker exec -it cygnet-test-pg psql -U cygnet -d cygnet_test

# ── Build and publish ─────────────────────────────────────────────────────────

build:
    uvx --from hatch hatch build

publish-test:
    uvx --from hatch hatch publish --repo test

publish:
    uvx --from hatch hatch publish
