# functions.py — Curated wrappers around common PostgreSQL functions.
#
# Built on top of cygnet.fn(name) (expression.py).  Each name here is a
# thin convenience around a fn() call; the only "logic" is COUNT's special
# empty-args form (COUNT(*) rather than COUNT()).  The set is hand-picked,
# not auto-generated from pg_proc — a maintained subset of the most common
# functions, accepting that a few names (sum, min, max) collide with
# Python builtins for downstream code that does
# `from cygnet.functions import min, max`.
#
# Usage:
#   import cygnet.functions as f
#   f.count()                # COUNT(*)
#   f.count(T.id)            # COUNT(accounts.id)
#   f.sum(T.amount)          # SUM(orders.amount)
#   f.coalesce(T.email, T.name)  # COALESCE(...)
#
# Anything not in this module is still reachable via cygnet.fn('name').

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .expression import FunctionCall, fn
from .predicate import Literal

# Reusable Literal('*') for COUNT(*).  Kept module-private — users who need
# `*` elsewhere should construct cygnet.lit('*') explicitly.
_STAR = Literal(sql="*")


def count(*args: Any) -> FunctionCall:
    """COUNT(...) — empty args produces COUNT(*).

    The empty-args special case matches the canonical SQL idiom and saves
    callers from spelling cygnet.lit('*') every time they want a row count.
    All other functions in this module use the generic fn(name) factory
    directly, so their behaviour follows fn's defaults (no args -> empty
    parens).
    """
    if not args:
        return fn("count")(_STAR)
    return fn("count")(*args)


# Single-argument aggregates.  These shadow Python builtins (sum, min, max)
# when star-imported; that's a deliberate trade-off documented in the
# original enhancement plan.  Use `import cygnet.functions as f` to avoid
# the clash.
#
# PG semantics worth remembering: sum/avg/min/max ignore NULL inputs.
# sum() over an all-NULL or empty set returns NULL (not 0) — wrap in
# coalesce(f.sum(...), 0) if you need a numeric default.  count() is
# the exception: it returns 0 for an empty set.
sum = fn("sum")
avg = fn("avg")
min = fn("min")
max = fn("max")

# Variadic / null-handling
coalesce = fn("coalesce")
nullif = fn("nullif")

# Time / now
now = fn("now")


@dataclass(frozen=True, eq=False)
class _SQLValueFunction(FunctionCall):
    # current_timestamp is an SQL value keyword, not a function: PostgreSQL
    # accepts it bare or with an integer-literal precision, and rejects
    # `current_timestamp()` (#70.2).  Subclassing FunctionCall keeps the
    # comparison / arithmetic / OVER surface of the fn() it replaced.
    def render_sql(self, params: list[Any]) -> str:
        if not self.args:
            return self.name
        # Inlined, not bound: the grammar needs an integer constant here, and
        # current_timestamp() validated it as a non-negative int.
        return f"{self.name}({self.args[0]})"


def current_timestamp(precision: int | None = None) -> FunctionCall:
    """`current_timestamp` / `current_timestamp(precision)`.

    Renders the bare SQL keyword (start of the current transaction, like
    `now()`, which is the function-call spelling of the same value).
    `precision` (fractional-second digits) is inlined as an integer literal.
    """
    if precision is None:
        return _SQLValueFunction(name="current_timestamp", args=())
    if not isinstance(precision, int) or isinstance(precision, bool):
        raise TypeError(
            f"current_timestamp() precision must be an int, "
            f"got {type(precision).__name__}"
        )
    if precision < 0:
        raise ValueError(
            f"current_timestamp() precision must be non-negative, got {precision}"
        )
    return _SQLValueFunction(name="current_timestamp", args=(precision,))


# Array / aggregation
array_agg = fn("array_agg")
string_agg = fn("string_agg")
json_agg = fn("json_agg")
jsonb_agg = fn("jsonb_agg")

# String
lower = fn("lower")
upper = fn("upper")
length = fn("length")
trim = fn("trim")

# Math
abs = fn("abs")
round = fn("round")
ceil = fn("ceil")
floor = fn("floor")

# Window functions.  These are ordinary FunctionCall factories — the OVER
# clause is added via FunctionCall.OVER(...).  Listed here for
# discoverability alongside the aggregates; pair any of them with .OVER()
# to get a real window expression:
#     row_number().OVER(partition_by=[T.dept], order_by=[T.salary])
row_number = fn("row_number")
rank = fn("rank")
dense_rank = fn("dense_rank")
percent_rank = fn("percent_rank")
cume_dist = fn("cume_dist")
ntile = fn("ntile")
lag = fn("lag")
lead = fn("lead")
first_value = fn("first_value")
last_value = fn("last_value")
nth_value = fn("nth_value")
