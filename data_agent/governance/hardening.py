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

The rules above look for forms on sqlglot's tree. The last word is a rule about
what is left, decided on the ENGINE's own reading of the statement:

  * the engine must read it as one query or one CREATE TEMP TABLE|VIEW AS;
  * a table function runs only if it is listed: NO_FILE_FUNCTIONS take any
    argument, FILE_READERS take their files as literal strings and every one of
    them passes `check_path`. An unlisted function is refused, so a function a
    later DuckDB release or an extension adds is refused until someone looks;
  * a relation name DuckDB would resolve to a file passes `check_path` too;
  * the statement inside EXPLAIN meets every rule here as if it stood alone.
Paths must carry an allowed scheme (RAW_PATH_SCHEMES, default s3://).
"""

from __future__ import annotations

import os
import re

from sqlglot import exp, parse_one

from data_agent.storage import registry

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
# Table functions that open no file a statement can choose: generators, the
# engine's catalog and settings, and DuckLake's functions, which take the name of
# an attached catalog and read only that catalog's metadata and data files. A test
# calls every one a plain engine ships with a file's path; ducklake_* are not in it.
NO_FILE_FUNCTIONS = frozenset(
    """
    range generate_series unnest repeat repeat_row summary json_each json_tree
    duckdb_approx_database_count duckdb_columns duckdb_connection_count duckdb_constraints
    duckdb_coordinate_systems duckdb_databases duckdb_dependencies duckdb_extensions
    duckdb_external_file_cache duckdb_functions duckdb_indexes duckdb_keywords
    duckdb_log_contexts duckdb_logs duckdb_logs_parsed duckdb_memory duckdb_optimizers
    duckdb_prepared_statements duckdb_profiling_settings duckdb_schemas duckdb_secret_types
    duckdb_sequences duckdb_settings duckdb_table_sample duckdb_tables duckdb_temporary_files
    duckdb_types duckdb_variables duckdb_views icu_calendar_names pg_timezone_names
    pragma_collations pragma_database_size pragma_metadata_info pragma_platform pragma_show
    pragma_storage_info pragma_table_info pragma_user_agent pragma_version
    ducklake_current_snapshot ducklake_last_committed_snapshot ducklake_list_files
    ducklake_options ducklake_settings ducklake_snapshots ducklake_table_changes
    ducklake_table_deletions ducklake_table_info ducklake_table_insertions
    """.split()
)
# Table functions whose first argument names the files they open, and that open
# nothing else. Left out on purpose: iceberg_scan and its relatives, which open
# whatever files the table's metadata names (Iceberg is read through a catalog
# leg), and query / query_table / histogram / json_execute_serialized_sql, which
# take a statement or a table name as text no rule here would see.
FILE_READERS = frozenset(
    """
    read_parquet parquet_scan parquet_schema parquet_metadata parquet_file_metadata
    parquet_kv_metadata parquet_full_metadata parquet_bloom_probe
    read_csv read_csv_auto sniff_csv
    read_json read_json_auto read_json_objects read_json_objects_auto
    read_ndjson read_ndjson_auto read_ndjson_objects
    read_avro read_duckdb
    """.split()
)
# options of a CSV reader that make it create tables, under names it is given
_TABLE_MAKING_OPTIONS = frozenset({"store_rejects", "rejects_table", "rejects_scan"})
# a table name / string argument that DuckDB would treat as a file path
_PATH_LIKE_RE = re.compile(
    r"[/\\]|://|\.(parquet|csv|tsv|json|ndjson|jsonl|gz|zst|txt|db|duckdb|ddb|xlsx|shp)$|[*?\[]",
    re.IGNORECASE,
)
# An S3 URL is a bucket and a key. DuckDB also takes request options after a "?"
# (s3_endpoint, s3_use_ssl, keys), and a "#" or "@" in the bucket ends the host
# part - both send the request to a host of the statement's choosing.
_S3_URL = re.compile(r"(?:s3|s3a|s3n|gs|gcs|r2)://", re.IGNORECASE)
_S3_BUCKET_AND_KEY = re.compile(r"[a-z0-9]+://[A-Za-z0-9][A-Za-z0-9._-]*/[^?]*", re.DOTALL)
# The code points DuckDB treats as blanks between tokens and sqlglot does not:
# measured over every code point below U+30000 (DuckDB 1.5.5, sqlglot 30.17). The
# reverse kind (U+2028, U+0085, ...) is harmless: the engine takes the character as
# part of a name, and for a restricted role the re-printed statement runs.
# U+0000 ends the statement for the engine and for nobody else.
_ENGINE_ONLY_BLANKS = re.compile("[\0\u200b\u2060\ufeff]")


class EngineSyntaxError(ValueError):
    """The engine cannot parse the statement. The message is the engine's own and
    goes back as it is: the model repairs its SQL from it (invariant 5)."""


# The engine's reading of a statement, compute.gate.statement_reads and
# compute.gate.explained: wired by the pipeline, so governance imports nothing
# from compute. No reader -> every statement is refused.
_statement_reader = None
_explain_splitter = None


def set_statement_reader(reads, explained) -> None:
    """Register `reads(sql) -> (relation references, function calls)`, which raises
    SyntaxError when the engine cannot parse the text and ValueError when it is no
    query, and `explained(sql) -> (EXPLAIN wrapper or "", statement)`."""
    global _statement_reader, _explain_splitter
    _statement_reader, _explain_splitter = reads, explained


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
    # as written, case included: DuckDB reads `S3://...` as a local path
    if not path.startswith(RAW_PATH_SCHEMES):
        raise ValueError(
            f"governance: file path {path!r} is not under an allowed scheme "
            f"{list(RAW_PATH_SCHEMES)} — local filesystem and http(s) sources are refused"
        )
    if ".." in re.split(r"[/\\]", path):  # folded away before the request is sent
        raise ValueError(
            f"governance: file path {path!r} contains '..' - write the path it stands for"
        )
    if _S3_URL.match(path) and not _S3_BUCKET_AND_KEY.fullmatch(path):
        raise ValueError(
            f"governance: file path {path!r} is not a plain bucket and key - an S3 path may not "
            "carry request options ('?...') or other characters in the bucket name"
        )


def _check_engine_reading(sql: str) -> None:
    """The rules decided on what the engine itself reads (see above)."""
    try:
        tables, calls = _statement_reader(sql)
    except SyntaxError as e:
        raise EngineSyntaxError(str(e)) from e
    except Exception as e:  # noqa: BLE001 - no reading -> no statement (fail closed)
        raise ValueError(
            f"governance: what the statement does cannot be verified - refused ({e})"
        ) from e
    for parts in tables:
        # DuckDB looks for a file under the whole name: `x.csv` is schema x, table csv.
        # Which extensions it knows changes, so a quoted name with a dot counts as well
        name = ".".join(p for p in parts if p)
        if _PATH_LIKE_RE.search(name) or "." in parts[-1]:
            check_path(name)
    for function, files, options in calls:
        if function in NO_FILE_FUNCTIONS or function in registry.macro_names():
            continue
        if function not in FILE_READERS:
            raise ValueError(
                f"governance: table function {function!r} is not allowed - only file readers with "
                "literal paths, generators and catalog functions are"
            )
        if files is None:
            raise ValueError(
                f"governance: {function}() needs its file path(s) written out as string literals "
                "- a computed path cannot be checked"
            )
        for path in files:
            check_path(path)
        if options & _TABLE_MAKING_OPTIONS:
            raise ValueError(
                f"governance: {function}() may not store rejected rows - a query creates no "
                "table; use ignore_errors = true"
            )


def check_final_text(sql: str) -> None:
    """The rules on the engine's reading, for a statement printed anew after it was
    checked. A syntax error is a refusal here: the text is no longer the caller's."""
    try:
        _check_engine_reading(_explain_splitter(sql)[1])
    except EngineSyntaxError as e:
        raise ValueError(
            f"governance: the rewritten statement cannot be read, the engine says: {e}"
        ) from e


def universal_checks(sql: str):
    """Rules for every principal. Returns the parsed tree, or None when sqlglot
    cannot parse (the keyword-level function ban and the rules on the engine's
    reading still applied). For an EXPLAIN every rule is applied to the statement
    inside it and the tree returned is opaque: restricted roles stop at it.
    Raises ValueError to refuse, EngineSyntaxError when the engine cannot parse."""
    blank = _ENGINE_ONLY_BLANKS.search(sql)
    if blank:
        raise ValueError(
            f"governance: the statement contains the invisible character U+{ord(blank[0]):04X}, "
            "which the engine reads as a blank and a parser as part of a name — remove it"
        )
    if _explain_splitter is None:
        raise ValueError("governance: what the statement does cannot be verified - refused")
    wrapper, statement = _explain_splitter(sql)
    tree = _statement_checks(statement)
    return exp.Command(this="EXPLAIN") if wrapper else tree


def _statement_checks(sql: str):
    m = _BANNED_FUNC_RE.search(sql)
    if m:
        raise ValueError(
            f"governance: function {m.group(1)!r} is not allowed — it reaches the "
            "engine host's filesystem, environment or secret store"
        )
    try:
        tree = parse_one(sql, read="duckdb")
    except Exception:  # noqa: BLE001 — caller decides (restricted: fail closed)
        _check_engine_reading(sql)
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
    _check_engine_reading(sql)
    return tree
