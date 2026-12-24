"""Universal hardening — rules for EVERY principal, the
unrestricted role included. What each covers, and why the read-only gate or
the parsed tree alone does not:

  * `WITH x AS (...) INSERT INTO t ...` / `... DELETE ...`: the read-only gate
    classifies on the leading keyword ("with"), the DML root would execute.
  * `read_text('/etc/hosts')`, `glob('/etc/*')`, `duckdb_secrets()`: table
    functions that reach the container filesystem / secret store — plain
    "reads" the raw-path allowance never meant to include.
  * `FROM '/etc/passwd'` / `FROM 'https://…'`: DuckDB's replacement scan
    turns a string literal into a file read; sqlglot parses it as an
    ordinary Identifier, so an Identifier-only allowlist sees a table name.
  * `FROM LATERAL read_csv('/etc/passwd')`: sqlglot puts the function under a
    Lateral node, with no Table node for the path check to visit.
  * U+200B, U+2060, U+FEFF: DuckDB reads them as blanks, sqlglot as part of a
    name — `duckdb_secrets<U+200B>()` would not match the function ban and
    `SELECT a<U+200B>FROM<U+200B>t` has no table in its tree. Refused anywhere
    in the statement: telling quoted text apart would take a third lexer.
Paths must carry an allowed scheme (RAW_PATH_SCHEMES, default s3://).
"""

from __future__ import annotations

import os
import re

from sqlglot import exp, parse_one

_DENIED_ROOTS = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Copy,
    exp.Pragma,
    exp.Set,
    exp.Attach,
)
_BANNED_FUNCS = frozenset(
    {"duckdb_secrets", "which_secret", "read_text", "read_blob", "glob", "getenv"}
)
_BANNED_FUNC_RE = re.compile(r"\b(" + "|".join(sorted(_BANNED_FUNCS)) + r")\s*\(", re.IGNORECASE)
RAW_PATH_SCHEMES = tuple(
    s.strip() for s in os.environ.get("RAW_PATH_SCHEMES", "s3://").split(",") if s.strip()
)
# a table name / string argument that DuckDB would treat as a file path
_PATH_LIKE_RE = re.compile(
    r"[/\\]|://|\.(parquet|csv|tsv|json|ndjson|jsonl|gz|zst|txt|db|duckdb)$|[*?\[]",
    re.IGNORECASE,
)
# The code points DuckDB treats as blanks between tokens and sqlglot does not:
# measured over every code point below U+30000 (DuckDB 1.5.5, sqlglot 30.17). The
# reverse kind (U+2028, U+0085, …) is harmless: the re-printed statement runs.
_ENGINE_ONLY_BLANKS = re.compile("[\u200b\u2060\ufeff]")


def from_items(tree: exp.Expression):
    """Every FROM item that names or computes a relation: Table nodes, and
    `LATERAL f(...)`, which sqlglot models as a Lateral around the function. A
    lateral subquery or unnest() is not one — its own tables are Table nodes."""
    for node in tree.find_all(exp.Table, exp.Lateral):
        if isinstance(node, exp.Table) or not isinstance(node.this, exp.Subquery | exp.Unnest):
            yield node


def is_path_ref(tbl: exp.Table | exp.Lateral) -> bool:
    """`FROM 'some/path.parquet'` — an Identifier that is really a file path."""
    return (
        isinstance(tbl, exp.Table)
        and isinstance(tbl.this, exp.Identifier)
        and not tbl.db
        and not tbl.catalog
        and bool(_PATH_LIKE_RE.search(tbl.name))
    )


def check_path(path: str) -> None:
    if not path.lower().startswith(tuple(s.lower() for s in RAW_PATH_SCHEMES)):
        raise ValueError(
            f"governance: file path {path!r} is not under an allowed scheme "
            f"{list(RAW_PATH_SCHEMES)} — local filesystem and http(s) sources are refused"
        )


def universal_checks(sql: str):
    """Rules for every principal. Returns the parsed tree, or None when sqlglot
    cannot parse (the keyword-level function ban still applied)."""
    blank = _ENGINE_ONLY_BLANKS.search(sql)
    if blank:
        raise ValueError(
            f"governance: the statement contains the invisible character U+{ord(blank[0]):04X}, "
            "which the engine reads as a blank and a parser as part of a name — remove it"
        )
    m = _BANNED_FUNC_RE.search(sql)
    if m:
        raise ValueError(
            f"governance: function {m.group(1)!r} is not allowed — it reaches the "
            "engine host's filesystem, environment or secret store"
        )
    try:
        tree = parse_one(sql, read="duckdb")
    except Exception:  # noqa: BLE001 — caller decides (restricted: fail closed)
        return None
    if isinstance(tree, _DENIED_ROOTS):
        raise ValueError(
            f"governance: statement type {type(tree).__name__.upper()!r} is not allowed "
            "(read statements and CREATE TEMP TABLE|VIEW only, with or without a CTE prefix)"
        )
    for fn in tree.find_all(exp.Anonymous):
        if fn.name.lower() in _BANNED_FUNCS:
            raise ValueError(
                f"governance: function {fn.name!r} is not allowed — it reaches the "
                "engine host's filesystem, environment or secret store"
            )
    for tbl in from_items(tree):
        if is_path_ref(tbl):
            check_path(tbl.name)
        elif not isinstance(tbl.this, exp.Identifier):
            for lit in tbl.this.find_all(exp.Literal):
                if lit.is_string and _PATH_LIKE_RE.search(lit.this):
                    check_path(lit.this)
    return tree
