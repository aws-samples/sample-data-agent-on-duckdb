"""The read-only gate (invariant 1): which statement shapes may reach the engine.

Read statements and `CREATE TEMP TABLE|VIEW ... AS SELECT` only, one
statement per call. Session-local temp objects are the ONLY allowed writes:
they live in the in-memory db and die with the process, so they carry no
persistence risk. No persistent writes, no ATTACH from SQL, no COPY TO.

EXPLAIN is not a statement of its own here: `EXPLAIN ANALYZE <s>` executes <s>,
so every check is made on <s> (`explained`), by this gate and by each layer
after it.
"""

from __future__ import annotations

import json
import re
import threading
import unicodedata

import duckdb

TEMP_DDL = re.compile(
    r"^create\s+(?:or\s+replace\s+)?temp(?:orary)?\s+(?:table|view)\s", re.IGNORECASE
)
READ_PREFIXES = ("select", "describe", "summarize", "with", "show")

# The two places where one statement holds another as text. What is matched here
# is exactly what DuckDB's lexer would read the same way - plain words, ASCII
# blanks, comments without a comment inside - so what follows IS the inner
# statement. Anything looser is not matched, and then refused.
#
# That holds only for text DuckDB hands to its lexer as it is. Before the lexer it
# turns non-ASCII blanks into spaces, with a scan of its own that starts at the
# first character and does not know comments: whether a blank further on is
# replaced depends on what stands in front of it. So a statement with such a
# character is never taken apart (`_splittable`).
_EXPLAIN = re.compile(r"explain\b", re.IGNORECASE | re.ASCII)
_EXPLAIN_HOW = re.compile(
    r"analy[sz]e\b|\(\s*(?:analy[sz]e|format)\b(?:[\w\s,]|'\w*')*\)", re.IGNORECASE | re.ASCII
)
_GAP = r"(?:[ \t\r\n\f]|--[^\r\n]*[\r\n]|/\*(?:(?!/\*|\*/).)*\*/)"
_NAME = r"""(?:"(?:[^"]|"")++"|[^\W\d][\w$]*+)"""
_TEMP_AS = re.compile(
    rf"create{_GAP}+(?:or{_GAP}+replace{_GAP}+)?temp(?:orary)?{_GAP}+(?:table|view){_GAP}+"
    rf"(?:if{_GAP}+not{_GAP}+exists{_GAP}+)?{_NAME}(?:\.{_NAME}){{0,2}}{_GAP}*"
    rf"(?:\([ \t\r\n]*{_NAME}(?:[ \t\r\n]*,[ \t\r\n]*{_NAME})*[ \t\r\n]*\){_GAP}*)?as\b",
    re.IGNORECASE | re.DOTALL,
)


def _splittable(sql: str) -> bool:
    """No non-ASCII blank or invisible character: every one DuckDB replaces is of
    these two kinds (a test asks the engine)."""
    return sql.isascii() or not any(
        c > "\x7f" and unicodedata.category(c) in ("Zs", "Zl", "Zp", "Cf", "Cc") for c in sql
    )


def single_statement(sql: str) -> bool:
    """True if `sql` is exactly one statement.

    The gate matches on the leading keyword, so without this check a write
    rides in behind a read: `SELECT 1; DROP TABLE t` starts with "select",
    passes, and DuckDB's execute() runs BOTH statements. Verified: the table
    was dropped, and `SELECT 1; COPY t TO '/tmp/f.csv'` wrote the file — the
    exfiltration primitive the gate exists to block.

    Splitting is delegated to DuckDB's own parser rather than a hand-rolled
    scan for ';'. A textual scan has to know about single/double quotes, line
    and block comments and dollar-quoting to avoid both false positives
    (`WHERE txid = 'a;b'`) and false negatives, and any divergence from the
    engine's lexer is exactly the gap an attacker aims at. extract_statements
    uses the same parser that will execute the SQL, so there is nothing to
    diverge. Unparseable SQL is left to the engine, which is where the model's
    self-repair loop expects the error to come from.
    """
    try:
        return len(duckdb.extract_statements(sql)) <= 1
    except Exception:  # noqa: BLE001 — unparseable: DuckDB will reject it too
        return True


_parser: duckdb.DuckDBPyConnection | None = None
_parser_lock = threading.Lock()


def _syntax_nodes(query: str):
    """Every node of the ENGINE's own syntax tree of a query, as dicts.

    Same reasoning as `single_statement`: a second parser can be wrong about
    what DuckDB will do, DuckDB's cannot. Runs on a private empty connection
    (no data, no network, no engine lock; ~0.3 ms). Raises ValueError with the
    engine's message when it cannot parse or serialize the query (it takes
    SELECT-shaped ones only: pass the query of a CREATE, not the CREATE)."""
    global _parser
    with _parser_lock:
        if _parser is None:
            _parser = duckdb.connect(config={"threads": 1})
        doc = json.loads(
            _parser.execute("SELECT json_serialize_sql(?::VARCHAR)", [query]).fetchone()[0]
        )
    if doc.get("error"):
        raise ValueError(doc.get("error_message") or "not a query")
    stack = list(doc["statements"])
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _table_parts(node: dict) -> tuple[str, str, str]:
    """(catalog, schema, name) as written, "" for an absent part."""
    return node["catalog_name"], node["schema_name"], node["table_name"]


def _table_name(node: dict) -> tuple[str, str, str]:
    """The same in lower case: equal for the same relation."""
    return tuple(part.lower() for part in _table_parts(node))


def _function_name(call: dict) -> str:
    """The bare name of a built-in; any other catalog or schema stays part of the
    name, so a catalog's own macro is never taken for the built-in it is named like."""
    catalog, schema, name = (call[k].lower() for k in ("catalog", "schema", "function_name"))
    if catalog in ("", "system") and schema in ("", "main"):
        return name
    return ".".join(p for p in (catalog, schema, name) if p)


def references(sql: str) -> tuple[list[tuple[str, str, str]], set[str]]:
    """What the engine's parser says a query reads: every relation reference as
    written, (catalog, schema, name) in lower case with "" for an absent part,
    and the names of the table functions it calls. CTE references are included -
    this is the syntax tree, nothing is resolved. Raises like `_syntax_nodes`."""
    tables: list[tuple[str, str, str]] = []
    functions: set[str] = set()
    for node in _syntax_nodes(sql):
        if node.get("type") == "BASE_TABLE":
            tables.append(_table_name(node))
        elif node.get("type") == "TABLE_FUNCTION":
            functions.add(_function_name(node["function"]))
    return tables, functions


# what a `*` leaves out, replaces or renames: sets to the engine, listed in any order
_UNORDERED = ("exclude_list", "qualified_exclude_list", "replace_list", "rename_list")


def _shape(node):
    """A syntax tree node without its positions in the text: equal for equal SQL."""
    if isinstance(node, dict):
        out = {k: _shape(v) for k, v in node.items() if k != "query_location"}
        for key in _UNORDERED:
            if isinstance(out.get(key), list):
                out[key].sort(key=lambda v: json.dumps(v, sort_keys=True))
        return out
    return [_shape(v) for v in node] if isinstance(node, list) else node


def references_inside(query: str, selects: list[str]) -> list[tuple[str, str, str]]:
    """The relation references of `query` that the engine reads as the FROM of one
    of `selects`, each `SELECT ... FROM <relation> WHERE ...`, node for node."""
    allowed = [_shape(next(_select_nodes(s))) for s in selects]
    return [
        _table_name(node["from_table"])
        for node in _select_nodes(query)
        if node["from_table"]["type"] == "BASE_TABLE" and _shape(node) in allowed
    ]


def _select_nodes(query: str):
    return (n for n in _syntax_nodes(query) if n.get("type") == "SELECT_NODE")


def _literal_strings(arg: dict) -> tuple[str, ...] | None:
    """The string(s) a function argument spells out: a string literal, or a list
    of nothing but string literals. None when any of it is computed."""
    if arg.get("class") == "CONSTANT":
        value = arg["value"]
        is_text = value["type"]["id"] == "VARCHAR" and not value["is_null"] and not arg["alias"]
        return (value["value"],) if is_text else None
    if arg.get("type") == "ARRAY_CONSTRUCTOR" or arg.get("function_name") == "list_value":
        items = [_literal_strings(item) for item in arg["children"]]
        return None if not items or None in items else tuple(s for item in items for s in item)
    return None


def statement_reads(
    sql: str,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, tuple[str, ...] | None, frozenset[str]]]]:
    """What one statement would read when executed exactly as written: (relation
    references, table function calls), a reference being its parts as written - it
    may be a path, and those have a case - and a call being its name, the literal
    string(s) of its first argument (None when that argument is computed) and the
    names of its named arguments.

    Raises ValueError unless the engine reads the text as ONE query or ONE
    `CREATE TEMP TABLE|VIEW ... AS <query>`, whatever word it starts with, and
    SyntaxError with the engine's own message when it cannot parse the text.
    That has to stop the statement here: a later layer prints it anew or wraps
    it, and the new text may parse where this one does not."""
    try:
        statements = duckdb.extract_statements(sql)
    except Exception as e:  # noqa: BLE001 - whatever it is, the engine refuses the text
        raise SyntaxError(str(e)) from e
    if len(statements) != 1:
        raise ValueError("more than one statement")
    kind = statements[0].type
    if kind not in (duckdb.StatementType.SELECT, duckdb.StatementType.CREATE):
        raise ValueError(f"the engine reads a statement of type {kind.name}, not a query")
    query = _query_of(sql) if kind == duckdb.StatementType.CREATE else sql
    tables, calls = [], []
    for node in _syntax_nodes(query):
        if node.get("type") == "BASE_TABLE":
            tables.append(_table_parts(node))
        elif node.get("type") == "TABLE_FUNCTION":
            calls.append(_call(node["function"]))
    return tables, calls


def _call(function: dict) -> tuple[str, tuple[str, ...] | None, frozenset[str]]:
    args = function["children"]
    # `name = value` is a comparison in the tree, `name := value` a value with an alias
    named = {
        a.get("alias") or a["left"]["column_names"][-1]
        for a in args
        if a.get("alias") or _is_named(a)
    }
    first = _literal_strings(args[0]) if args else None
    return _function_name(function), first, frozenset(n.lower() for n in named)


def _is_named(arg: dict) -> bool:
    return arg.get("type") == "COMPARE_EQUAL" and arg["left"].get("class") == "COLUMN_REF"


def _query_of(create: str) -> str:
    """The query of a CREATE TEMP TABLE|VIEW ... AS <query>."""
    text = strip_leading_comments(create)
    head = _TEMP_AS.match(text)
    if not _splittable(create):
        raise ValueError(
            "a CREATE may not contain a non-ASCII blank or invisible character - use a plain "
            "space, or chr(<code point>) inside a value"
        )
    if head is None:
        raise ValueError("the only CREATE allowed is CREATE TEMP TABLE|VIEW <name> AS <query>")
    return text[head.end() :]


def differs_only_by(before: str, after: str, calls: list[tuple[str, tuple[str, ...]]]) -> bool:
    """True when the engine reads `after` as `before` with some relations replaced
    by one of `calls` (function name, literal paths) under the same alias, column
    names and sampling. Both
    are statements that passed `statement_reads`, possibly inside EXPLAIN."""

    def same(a, b) -> bool:
        if isinstance(a, dict) and isinstance(b, dict):
            if a.get("type") != b.get("type") and b.get("type") == "TABLE_FUNCTION":
                return (
                    a.get("type") == "BASE_TABLE"
                    and a["at_clause"] is None  # a call has none: it would be lost
                    and b["alias"] == (a["alias"] or a["table_name"])
                    and all(same(a[k], b[k]) for k in ("sample", "column_name_alias"))
                    and _call(b["function"])[:2] in calls
                )
            return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(map(same, a, b))
        return a == b

    trees = []
    for sql in (before, after):
        text = strip_leading_comments(explained(sql)[1])
        query = _query_of(text) if text[:6].lower() == "create" else text
        trees.append(_shape(next(_syntax_nodes(query))))
    return same(*trees)


_COMMENT_EDGE = re.compile(r"/\*|\*/")


def _after_block_comment(s: str) -> str:
    """`s` starts with a block comment: what follows it. DuckDB nests them, and a
    comment that never closes leaves nothing."""
    depth = 0
    for edge in _COMMENT_EDGE.finditer(s):
        depth += 1 if edge[0] == "/*" else -1
        if depth == 0:
            return s[edge.end() :]
    return ""


def strip_leading_comments(sql: str) -> str:
    """Drop leading -- line and /* */ block comments so the gate classifies on
    the first real keyword. Models routinely prefix a query with a comment;
    stripping cannot weaken the gate (a commented-out DROP still starts with
    DROP once the comment is removed, and the single-statement check runs on
    the ORIGINAL text). Comments end where the engine's lexer ends them."""
    s = sql.lstrip()
    while True:
        if s.startswith("--"):
            end = re.search(r"[\r\n]", s)
            s = "" if end is None else s[end.end() :]
        elif s.startswith("/*"):
            s = _after_block_comment(s)
        else:
            return s
        s = s.lstrip()


def explained(sql: str) -> tuple[str, str]:
    """Split `EXPLAIN [ANALYZE] <statement>` or `EXPLAIN (<options>) <statement>`
    into (everything up to the statement, the statement); ("", sql) for anything
    else. The two parts always add up to `sql`, so a layer can check or rewrite
    the statement and put the wrapper back. An EXPLAIN this does not recognise,
    or cannot take apart for sure, keeps its first word and is refused as a
    statement that starts with it."""
    rest = strip_leading_comments(sql)
    word = _EXPLAIN.match(rest)
    if word is None or not _splittable(sql):
        return "", sql
    rest = strip_leading_comments(rest[word.end() :])
    how = _EXPLAIN_HOW.match(rest)
    if how is not None:
        rest = strip_leading_comments(rest[how.end() :])
    return sql[: len(sql) - len(rest)], rest


def normalize(sql: str) -> str:
    """Comment-stripped, lower-cased, whitespace-collapsed — the gate's view."""
    return " ".join(strip_leading_comments(sql).lower().split())


def check(sql: str) -> str | None:
    """Return an error string if the statement is not allowed, else None."""
    if not single_statement(sql):
        return (
            "ERROR: submit one statement per call — multi-statement SQL is not "
            "allowed (the read-only gate applies to the leading statement only)."
        )
    normalized = normalize(explained(sql)[1])  # EXPLAIN runs what it holds: same rules
    if normalized.startswith(READ_PREFIXES) or TEMP_DDL.match(normalized):
        return None
    return (
        "ERROR: only SELECT / DESCRIBE / SUMMARIZE / WITH / SHOW or CREATE TEMP TABLE|VIEW ... "
        "AS SELECT are allowed, alone or inside EXPLAIN [ANALYZE] (which takes plain ASCII "
        "blanks only)."
    )


def query_shaped(sql: str) -> bool:
    """SELECT/WITH statements are materialized-and-shaped; metadata statements
    (DESCRIBE/SHOW/SUMMARIZE/EXPLAIN) and user CTAS take the direct path."""
    return strip_leading_comments(sql).lstrip().lower().startswith(("select", "with"))
