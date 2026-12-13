# ident.py — SQL identifier quoting for rendered column and table names.
#
# Every render site that emits a column name, a table name, or a recursive
# CTE column list routes it through this module (#56).  Names are stored raw
# everywhere else (FieldMeta.column_name, TableMeta.table_name, the
# column_defaults cache key) because several code paths compare them against
# raw strings: pg_attribute.attname from column_defaults, user-supplied
# INSERT ... SELECT column lists, the bulk-insert shape check.  Quoting
# therefore happens only at render time, never on the stored value.
#
# Policy: quote when needed, by the same rule as PostgreSQL's quote_ident().
# A name is emitted bare only when PostgreSQL reads it back unchanged as an
# identifier in every position Cygnet renders it: it matches
# [a-z_][a-z0-9_]* and is not a reserved, column-name or type/function-name
# keyword.  Anything else (uppercase letters, spaces, punctuation, a leading
# digit, a "$" anywhere, or one of those keywords) is wrapped in double quotes with
# embedded quotes doubled.  Unreserved keywords (name, value, label, version,
# ...) are accepted bare wherever the grammar expects an identifier, so they
# stay bare; quoting them would be correct too, but would change the SQL for
# common column names for no benefit.  Bare emission keeps the SQL readable
# and byte-identical for ordinary snake_case names.
#
# Scope of the approximation: _PG_KEYWORDS is a snapshot of the
# pg_get_keywords() entries with catcode R, C or T (reserved, col_name,
# type_func_name; 164 words) taken from PostgreSQL 18.  It is exact for
# PostgreSQL 18; for another major version it can under-quote a word that
# version adds as a keyword or moves out of the unreserved category, so
# regenerate it when the supported major version changes.  Quoting makes a
# name case-sensitive as written: Column("MixedCase") matches only a column
# created as "MixedCase", and a mixed-case Python attribute name used as the
# default column name no longer folds to lowercase.

from __future__ import annotations

import functools
import re

# PostgreSQL 18:
#   SELECT word FROM pg_get_keywords() WHERE catcode IN ('R', 'C', 'T')
#   ORDER BY 1;
# Unreserved keywords (catcode 'U') are deliberately absent; see the header.
_PG_KEYWORDS = frozenset(
    """
all analyse analyze and any array as asc asymmetric authorization between
bigint binary bit boolean both case cast char character check coalesce collate
collation column concurrently constraint create cross current_catalog
current_date current_role current_schema current_time current_timestamp
current_user dec decimal default deferrable desc distinct do else end except
exists extract false fetch float for foreign freeze from full grant greatest
group grouping having ilike in initially inner inout int integer intersect
interval into is isnull join json json_array json_arrayagg json_exists
json_object json_objectagg json_query json_scalar json_serialize json_table
json_value lateral leading least left like limit localtime localtimestamp
merge_action national natural nchar none normalize not notnull null nullif
numeric offset on only or order out outer overlaps overlay placing position
precision primary real references returning right row select session_user
setof similar smallint some substring symmetric system_user table tablesample
then time timestamp to trailing treat trim true union unique user using values
varchar variadic verbose when where window with xmlattributes xmlconcat
xmlelement xmlexists xmlforest xmlnamespaces xmlparse xmlpi xmlroot
xmlserialize xmltable
    """.split()
)

# What PostgreSQL's lexer accepts unquoted and leaves unchanged.  Uppercase is
# excluded because the lexer folds it; a leading digit is not an identifier
# start.  "$" is legal after the first character, but PostgreSQL's
# quote_ident() treats it as unsafe and quotes it; matching that keeps the
# "same rule as quote_ident()" claim exact and keeps "$N"-like text out of
# bare SQL that an adapter might scan for placeholders.
_BARE_IDENT = re.compile(r"[a-z_][a-z0-9_]*")


# Cached because ColumnProxy.render_sql calls this for every column reference
# in every statement; the set of distinct names is bounded by the schema.
@functools.lru_cache(maxsize=4096)
def quote_ident(name: str) -> str:
    """Render one SQL identifier, double-quoting it only when required.

    Same rule as PostgreSQL's quote_ident(): unreserved keywords such as
    "name" stay bare; reserved, col_name and type_func_name keywords do not.
    """
    if not name:
        raise ValueError("SQL identifier must not be empty")
    # libpq passes query text as a C string, so a NUL would cut the
    # statement short; no quoting can carry one through.
    if "\x00" in name:
        raise ValueError("SQL identifier must not contain a NUL character")
    if _BARE_IDENT.fullmatch(name) and name not in _PG_KEYWORDS:
        return name
    return '"' + name.replace('"', '""') + '"'


@functools.lru_cache(maxsize=1024)
def quote_table_name(name: str) -> str:
    """Render a possibly schema-qualified table name.

    The name is split on "." and each part is quoted on its own, so
    @table("public.users") keeps meaning schema public, table users.  A
    literal dot inside a single table name is therefore not expressible.
    Pre-quoted parts are rejected rather than quoted a second time: before
    #56, @table('"My Table"') was the only way to reach such a table, and
    silently doubling its quotes would turn a working model into an
    undefined-table error at query time.
    """
    if not name:
        raise ValueError("table name must not be empty")
    parts = name.split(".")
    for part in parts:
        if not part:
            raise ValueError(f"table name {name!r} has an empty dotted part")
        # Either end, not both: '"my.table"' splits into '"my' and 'table"'.
        if part.startswith('"') or part.endswith('"'):
            raise ValueError(
                f"table name {name!r} is already quoted; pass the bare name "
                f"(Cygnet quotes identifiers itself)"
            )
    return ".".join(quote_ident(p) for p in parts)


def check_identifier_input(name: object, what: str) -> None:
    """Validate an identifier at the public call that accepts it (#92).

    Shared by Column(), table(), TableProxy.AS(), the CTE / LATERAL /
    recursive-CTE constructors and ON_CONFLICT_CONSTRAINT(), so a wrong
    argument fails at the call with one consistent message instead of as an
    AttributeError deep in a str method, or as broken SQL for the names
    (aliases, CTE and constraint names) that are rendered verbatim.  Only
    the input's shape is checked; quoting policy is untouched.
    """
    if not isinstance(name, str):
        raise TypeError(f"{what} must be a str, not {type(name).__name__}")
    if not name:
        raise ValueError(f"{what} must not be empty")
    # See quote_ident: PostgreSQL cannot receive a NUL inside query text.
    if "\x00" in name:
        raise ValueError(f"{what} must not contain a NUL character")


def check_not_prequoted(name: str, what: str) -> None:
    """Reject a name wrapped in double quotes.

    Before #56 users had to pre-quote reserved-word or mixed-case names
    themselves (Column('"order"')).  Quoting such a name again would double
    its quotes and fail only at query time, so it is refused at definition.
    """
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        raise ValueError(
            f"{what} {name!r} is already quoted; pass the bare name "
            f"(Cygnet quotes identifiers itself)"
        )
