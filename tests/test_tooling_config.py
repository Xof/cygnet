# test_tooling_config.py — Guards for repo-level tooling config that has no
# other test coverage: published-metadata hygiene, lint scope, ignore rules and
# the CI bench-baseline lookup.  These read files as text/TOML on purpose; the
# defects they pin (dev extras leaking into wheel metadata, bench/ drifting out
# of lint, the baseline lookup landing on a cron run) are invisible to the
# behavioural suite.

from __future__ import annotations

import pathlib
import tomllib

ROOT = pathlib.Path(__file__).resolve().parent.parent
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
JUSTFILE = (ROOT / "justfile").read_text()
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_dev_and_bench_are_dependency_groups_not_published_extras() -> None:
    # Extras end up in wheel METADATA (Provides-Extra) and advertise
    # test/benchmark tooling to every consumer; PEP 735 groups do not.
    extras = PYPROJECT["project"]["optional-dependencies"]
    assert set(extras) == {"psycopg", "asyncpg"}
    assert {"dev", "bench"} <= set(PYPROJECT["dependency-groups"])


def test_ci_and_justfile_do_not_use_removed_extras() -> None:
    # `uv sync --extra dev` errors once the extra is gone.
    assert "--extra" not in CI
    assert "--extra" not in JUSTFILE


def test_bench_is_in_ruff_targets() -> None:
    # bench/ already passes ruff; the targets must include it so it stays that way.
    for text in (CI, JUSTFILE):
        for line in text.splitlines():
            if "ruff" in line and "cygnet tests" in line:
                assert "bench" in line, line


def test_gitignore_covers_bench_outputs() -> None:
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    for entry in ("bench-result.json", ".benchmarks/", "baseline/"):
        assert entry in ignored


def test_bench_baseline_is_looked_up_by_artifact_not_latest_main_run() -> None:
    # The newest successful main run after each Monday is the weekly audit-only
    # cron run, which has no bench-results artifact.
    assert "actions/artifacts?name=bench-results" in CI
    step = CI.split("Download main baseline")[1].split("Compare against baseline")[0]
    assert "gh run list" not in step


def test_bench_compare_header_does_not_claim_pull_request_events() -> None:
    header = (ROOT / "bench" / "_compare.py").read_text().split("from __future__")[0]
    assert "pull_request" not in header


def test_bench_is_type_checked_in_ci_and_justfile() -> None:
    # bench/ drifted to ~200 mypy errors while nothing checked it.  CI must
    # install the bench group (its imports are unresolvable without it) and
    # run mypy over bench; the justfile mirrors it and `check` includes it.
    unit = CI.split("  unit:")[1].split("  integration:")[0]
    assert "uv sync --locked --group dev --group bench" in unit
    assert "uv run mypy bench" in unit
    assert "uv run --group bench mypy bench" in JUSTFILE
    check_line = next(
        line for line in JUSTFILE.splitlines() if line.startswith("check:")
    )
    assert "typecheck-bench" in check_line


def test_bench_mypy_relaxation_is_scoped_to_bench_only() -> None:
    # The library must stay fully strict: the relaxation lives in an override
    # for bench.* and must not become a blanket ignore_errors.
    mypy = PYPROJECT["tool"]["mypy"]
    assert mypy["strict"] is True
    assert "ignore_errors" not in mypy
    overrides = {
        tuple(o["module"]) if isinstance(o["module"], list) else (o["module"],): o
        for o in mypy["overrides"]
    }
    bench = overrides[("bench.*",)]
    assert not bench.get("ignore_errors", False)
    assert bench["disallow_untyped_defs"] is False
    # disable_error_code silences whole error classes, so it must stay limited
    # to the bench override: not top-level, not on any other override.
    assert set(bench["disable_error_code"]) == {"attr-defined", "arg-type"}
    assert "disable_error_code" not in mypy
    others = [o for key, o in overrides.items() if key != ("bench.*",)]
    assert all("disable_error_code" not in o for o in others)
    # Not needed by bench today; keeping it off stops untyped calls creeping in.
    assert "disallow_untyped_calls" not in bench
