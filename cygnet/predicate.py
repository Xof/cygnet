# predicate.py — Recursive SQL expression trees and supporting sentinels.
#
# A Predicate is a binary tree where leaves are either ColumnProxy references
# (which render as "table.column") or plain Python values (which become $N
# parameters).  Interior nodes carry a SQL operator (=, >, AND, OR, etc.).
#
# The tree is built implicitly via Python operator overloads on ColumnProxy
# (proxy.py) and composed with & (AND) and | (OR).  render_sql() walks the
# tree depth-first, appending parameter values to a shared list and emitting
# positional $N placeholders.  The shared list is what makes parameter
# numbering work correctly across multiple predicates in the same query.
#
# Note: chained .WHERE() calls on a builder are stored as a list and ANDed
# together externally by executor._render_where, NOT by composing a giant
# AND tree inside this module.  So a Predicate's & operator is only invoked
# when the user explicitly writes `(a == 1) & (b == 2)`.  Two semantically
# equivalent forms (one chained .WHERE() per term vs. one .WHERE() with
# & between terms) render to subtly different — but functionally identical —
# SQL.

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

# TYPE_CHECKING gate avoids the runtime cycle (expression.py imports
# Predicate from this module).  ``from __future__ import annotations``
# turns every annotation into a string, so the only consumers of
# PrefixOp here are type checkers, which see the import via the gate.
if TYPE_CHECKING:
    from .expression import PrefixOp


class _InfixOps:
    """Shared comparison + arithmetic operator menu for the SQL-expression
    types (``ColumnProxy``, ``Predicate``, ``FunctionCall``,
    ``WindowExpression``).  Each operator builds a ``Predicate`` AST node
    instead of evaluating to a Python value — the trick that lets
    ``T.col == val`` read like SQL.

    Consequences every inheritor shares:
      - an expression is never usable in a boolean context: ``if T.col == v``
        is always truthy (a Predicate is a non-empty object);
      - chained comparisons ``0 < T.col < 10`` do NOT work — Python ``and``-joins
        them and short-circuits.  Use ``(T.col > 0) & (T.col < 10)``.
    The reflected arithmetic ops (``__radd__`` …) swap operand order so
    ``1 + c.n`` renders ``$1 + c.n``, preserving source order for the
    non-commutative ``-`` / ``/``.

    ``__hash__`` is None: since ``__eq__`` returns a Predicate (not a bool), an
    auto-hash would be inconsistent with equality, so every inheritor is
    explicitly unhashable — a proxy in a set / dict fails loud instead of
    comparing nonsensically.  The frozen dataclasses that inherit this set
    ``eq=False`` so this ``__eq__`` is used (not a generated field-eq), which in
    turn leaves this ``__hash__`` in force.

    ``Predicate`` is referenced by name (resolved at call time from this
    module's globals); it is defined just below.
    """

    # __eq__/__ne__ need the override-ignore: object.__eq__/__ne__ return bool.
    def __eq__(self, other: object) -> Predicate:  # type: ignore[override]
        return Predicate(self, "=", other)

    def __ne__(self, other: object) -> Predicate:  # type: ignore[override]
        return Predicate(self, "!=", other)

    def __lt__(self, other: object) -> Predicate:
        return Predicate(self, "<", other)

    def __gt__(self, other: object) -> Predicate:
        return Predicate(self, ">", other)

    def __le__(self, other: object) -> Predicate:
        return Predicate(self, "<=", other)

    def __ge__(self, other: object) -> Predicate:
        return Predicate(self, ">=", other)

    def __add__(self, other: object) -> Predicate:
        return Predicate(self, "+", other)

    def __radd__(self, other: object) -> Predicate:
        return Predicate(other, "+", self)

    def __sub__(self, other: object) -> Predicate:
        return Predicate(self, "-", other)

    def __rsub__(self, other: object) -> Predicate:
        return Predicate(other, "-", self)

    def __mul__(self, other: object) -> Predicate:
        return Predicate(self, "*", other)

    def __rmul__(self, other: object) -> Predicate:
        return Predicate(other, "*", self)

    def __truediv__(self, other: object) -> Predicate:
        return Predicate(self, "/", other)

    def __rtruediv__(self, other: object) -> Predicate:
        return Predicate(other, "/", self)

    def __mod__(self, other: object) -> Predicate:
        return Predicate(self, "%", other)

    def __rmod__(self, other: object) -> Predicate:
        return Predicate(other, "%", self)

    __hash__ = None  # type: ignore[assignment]


@dataclass(eq=False)
class Predicate(_InfixOps):
    # `left` and `right` are deliberately typed as Any because they are
    # heterogeneous: either SQLRenderable objects (ColumnProxy, Literal,
    # nested Predicate, PrefixOp, SuffixOp) that render themselves, or
    # plain Python values that become $N bind parameters in
    # _render_operand.  `op` is inlined into the SQL verbatim — no
    # validation, no escaping — so callers constructing Predicates
    # directly (cygnet.op(...)) are trusted to supply a safe operator
    # string.
    #
    # eq=False suppresses the dataclass-generated __eq__, because we
    # override __eq__ below to build a SQL comparison rather than test
    # value equality.  Tests that need to compare Predicate values can
    # use dataclasses.astuple() or compare render_sql() output instead.
    left: Any
    op: str
    right: Any

    # Overloading & and | (not `and`/`or`, which can't be overloaded in Python).
    # Users must parenthesise: (T.a == 1) & (T.b == 2), because & binds
    # tighter than == in Python's operator precedence.  Forgetting the
    # parens — `T.a == 1 & T.b == 2` — parses as `T.a == (1 & T.b) == 2`,
    # which is a chained comparison Python evaluates as boolean `and`,
    # NOT the SQL AND we want.  See the file header for the corresponding
    # `0 < T.col < 10` trap on the ColumnProxy side.
    def __and__(self, other: Predicate) -> Predicate:
        return Predicate(self, "AND", other)

    def __or__(self, other: Predicate) -> Predicate:
        return Predicate(self, "OR", other)

    def __invert__(self) -> PrefixOp:
        # ~ is Python's bitwise NOT — overloaded here for SQL negation, the
        # same way & / | stand in for AND / OR.  Returns a PrefixOp which
        # already participates in & / |, so ~(T.x == 1) & (T.y == 2) works.
        # Imported lazily to avoid a circular import (expression.py imports
        # Predicate from this module).  ``-> PrefixOp`` is a forward
        # reference here — ``from __future__ import annotations`` at the
        # top of the file makes all annotations strings, so the import
        # only has to exist at type-check time (not at definition time).
        # S22: matches the explicit ``PrefixOp`` annotation on the
        # sibling ``__invert__`` methods in ``expression.py``.
        from .expression import PrefixOp

        return PrefixOp(op="NOT", operand=self)

    # Comparison + arithmetic operators (and __hash__ = None) come from the
    # shared _InfixOps mixin above.  The logical connectives (__and__/__or__/
    # __invert__) stay here: they're specific to predicate composition and
    # __invert__ needs the lazy PrefixOp import (expression.py imports this
    # module).

    def render_sql(self, params: list[Any]) -> str:
        # Depth-first, left-before-right walk: the left subtree is fully
        # rendered (and its parameters appended) before the right subtree
        # begins.  Callers that render multiple top-level expressions into
        # the same params list must call them in the order the fragments
        # appear in the final SQL — otherwise $N indexes won't align with
        # the values in params.  executor.py relies on this when stitching
        # SELECT list + WHERE + GROUP BY + ORDER BY together.
        # AND/OR always group their children. Other operators group
        # compound operands in _render_operand to preserve the Python tree.
        if self.op in ("AND", "OR"):
            left_sql = f"({self.left.render_sql(params)})"
            right_sql = f"({self.right.render_sql(params)})"
        else:
            # NULL-safety for the (in)equality operators (B6 / OQ7, 2026-06-21).
            # SQL has no value-equality with NULL: `x = NULL` / `x != NULL` are
            # always UNKNOWN (never TRUE), so `T.col == None` silently matched
            # zero rows and `!= None` matched none — a silent wrong-result trap,
            # invisible to a linter when the operand is a runtime variable that
            # happens to be None.  Rewrite to IS [NOT] NULL (the same surface
            # cygnet.is_null / is_not_null produce).
            #
            # Fire ONLY for the idiom: a renderable expression on the left and
            # None on the right.  That is exactly what the comparison overloads
            # build — `col == None` directly, and the reflected `None == col`,
            # which Python turns into `col.__eq__(None)` (column on the left).
            # We deliberately do NOT rewrite a literal None on the *left* (only
            # reachable via an explicit op(None, "=", x)): picking the
            # right-hand operand as "the column" there would misattribute a
            # value as the thing being null-tested, so it stays a literal
            # compare and the value is parameterised normally.
            if (
                self.right is None
                and self.op in ("=", "!=", "<>")
                and hasattr(self.left, "render_sql")
            ):
                keyword = "IS NULL" if self.op == "=" else "IS NOT NULL"
                return f"{self._render_operand(self.left, params)} {keyword}"
            left_sql = self._render_operand(self.left, params)
            right_sql = self._render_operand(self.right, params)

        return f"{left_sql} {self.op} {right_sql}"

    @staticmethod
    def _render_operand(value: Any, params: list[Any]) -> str:
        # Duck-typing: anything with render_sql() (ColumnProxy, Literal,
        # PrefixOp, SuffixOp, nested Predicate) renders itself.  Plain
        # Python values become positional parameters.  This is what makes
        # T.id == T2.fk render as "t.id = t2.fk" (no params) while
        # T.id == 42 renders as "t.id = $1" (42 appended to params).
        # Side-effect ordering: params.append() runs AFTER any nested
        # render_sql() calls (which may themselves append).  The returned
        # placeholder index therefore always matches the position of THIS
        # value in the final list, even when sibling subtrees contribute
        # parameters in between.
        if hasattr(value, "render_sql"):
            # Lazy import: expression imports Predicate.
            from .expression import PrefixOp, SuffixOp, _Exists

            result: str = value.render_sql(params)
            if isinstance(value, (Predicate, PrefixOp, SuffixOp, _Exists)):
                return f"({result})"
            return result
        params.append(value)
        return f"${len(params)}"


class _All:
    """Sentinel: pass to WHERE() to explicitly allow unrestricted DELETE/UPDATE.

    executor.py checks for this in _check_predicates().  If present alone,
    the WHERE clause is omitted entirely.  If mixed with real predicates,
    a ValueError is raised — combining "all rows" with a filter is
    contradictory and almost certainly a bug.
    """

    pass


# Lowercase `all` to read naturally: WHERE(cygnet.all).
all = _All()


@dataclass(frozen=True)
class Literal:
    """Raw SQL fragment for any expression position. No parameter substitution.

    Intentionally does not touch the params list — the SQL string is emitted
    verbatim.  This is the escape hatch for SQL that Cygnet's expression API
    doesn't cover (e.g., function calls, casts, sub-selects).
    """

    sql: str

    # ORDER_BY opt-out: a Literal's SQL string may already contain ASC/DESC
    # (e.g., cygnet.lit("created_at DESC")), so the executor must not append
    # another direction.  Other renderables — ColumnProxy, op(...) results,
    # SuffixOp — get the direction appended.
    _renders_own_direction = True

    def render_sql(self, params: list[Any]) -> str:
        return self.sql
