"""What a statement runs and opens is decided on the ENGINE's own reading, for
every role, the unrestricted one included.

Two rules, each tested as a class rather than as a list of known spellings:
the statement inside EXPLAIN is held to the rules it would meet on its own, and
a table function runs only if it opens no file or names its files as literals
under an allowed scheme. All data is made up and local; no network."""

import gzip
import json
import re

import pytest

from data_agent import governance, pipeline
from data_agent.compute import engine, gate
from data_agent.context import cost, results
from data_agent.governance import hardening
from data_agent.pipeline import run_text as run_sql
from data_agent.storage import registry
from data_agent.storage.scenarios import cloudops

ADMIN = "ops:admin"
JUNIOR = "exchange-a:junior"
EVERY_ROLE = [ADMIN, JUNIOR]
SENTINEL = "row-local"


@pytest.fixture()
def files(tmp_path, monkeypatch):
    """Local files with a sentinel row, and the working directory next to them."""
    (tmp_path / "x.csv").write_text(f"a\n{SENTINEL}\n")
    (tmp_path / "plainname").write_text(f"a\n{SENTINEL}\n")
    (tmp_path / "j.json").write_text(f'[{{"a": "{SENTINEL}"}}]')
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _spelled(path) -> str:
    """The path as an expression with no path-like literal in it."""
    return " || ".join(f"chr({ord(c)})" for c in str(path))


def _state(conn, folder) -> tuple:
    tables = conn.execute(
        "SELECT table_name, temporary FROM duckdb_tables() ORDER BY ALL"
    ).fetchall()
    rows = conn.execute("SELECT count(*) FROM t").fetchone()[0] if ("t", False) in tables else None
    return tables, rows, sorted(p.name for p in folder.iterdir())


# ---- the statement inside EXPLAIN ----
EXPLAINS = {
    "plain": "EXPLAIN {s}",
    "analyze": "EXPLAIN ANALYZE {s}",
    "analyse": "explain analyse {s}",
    "option-list": "EXPLAIN (ANALYZE) {s}",
    "two-options": "EXPLAIN (ANALYZE, FORMAT json) {s}",
    "quoted-option": "EXPLAIN (ANALYZE, FORMAT 'json') {s}",
    "comment-between": "EXPLAIN /* c */ ANALYZE -- d\n {s}",
    "comment-first": "/* c */ EXPLAIN ANALYZE\n{s}",
    "comment-in-options": "EXPLAIN (ANALYZE /* ) SELECT 1 --*/ ) {s}",
    "nested-comment": "EXPLAIN ANALYZE /* /* */ SELECT 1 --*/ \n {s}",
    "nested-comment-first": "/* /* */ EXPLAIN ANALYZE SELECT 1 --*/ \n EXPLAIN ANALYZE {s}",
    "wide-blank": "EXPLAIN ANALYZE\u00a0{s}",
}
WRITES = {
    "delete": "DELETE FROM t",
    "cte-delete": "WITH x AS (SELECT 1) DELETE FROM t",
    "update": "UPDATE t SET name = 'z'",
    "insert": "INSERT INTO t VALUES (1000, 'z')",
    "drop": "DROP TABLE t",
    "truncate": "TRUNCATE t",
    "alter": "ALTER TABLE t ADD COLUMN c INT",
    "create-table": "CREATE TABLE durable AS SELECT 1 AS a",
    "create-view": "CREATE VIEW durable AS SELECT 1 AS a",
    "create-macro": "CREATE MACRO m() AS TABLE SELECT 1 AS a",
    "copy-to": "COPY t TO 'out.csv'",
    "copy-query-to": "COPY (SELECT 1) TO 'out.csv'",
    "copy-from": "COPY t FROM 'x.csv'",
    "temp-copy-of-a-file": "CREATE TEMP TABLE ws AS SELECT * FROM 'x.csv'",
    "set": "SET threads = 1",
    "pragma": "PRAGMA disable_profiling",
    "call": "CALL enable_logging('HTTP', storage = 'file', storage_path = 'logs')",
    "prepare": "PREPARE p AS DELETE FROM t",
    "install": "INSTALL json",
    "load": "LOAD json",
    "begin": "BEGIN",
}


@pytest.mark.parametrize("role", EVERY_ROLE)
@pytest.mark.parametrize("statement", WRITES)
def test_explain_carries_no_write_past_the_checks(statement, role, files, local_conn):
    before = _state(local_conn, files)
    governance.set_active_role(role)
    for wrapper in EXPLAINS.values():
        out = run_sql(wrapper.format(s=WRITES[statement]))
        assert out.startswith("ERROR"), (wrapper, out)
        assert _state(local_conn, files) == before, wrapper


@pytest.mark.parametrize("statement", WRITES)
def test_governance_refuses_the_inner_statement_without_the_gate(statement, local_conn):
    """The two layers are independent: neither relies on the other having looked."""
    for wrapper in ("plain", "analyze", "option-list", "nested-comment"):
        with pytest.raises(ValueError, match="^governance:"):
            governance.apply_governance(EXPLAINS[wrapper].format(s=WRITES[statement]))


@pytest.mark.parametrize("wrapper", ["analyze", "option-list", "comment-between"])
@pytest.mark.parametrize(
    "inner",
    [
        "SELECT * FROM 'x.csv'",
        "SELECT * FROM read_csv('x.csv')",
        "SELECT * FROM read_csv('plainname')",
        "SELECT * FROM read_text('x.csv')",
        "SELECT getenv('HOME')",
        "SUMMARIZE 'x.csv'",
        "DESCRIBE 'x.csv'",
        "SHOW 'x.csv'",
    ],
)
def test_explain_carries_no_file_read_past_the_checks(inner, wrapper, files, local_conn):
    alone = run_sql(inner)
    wrapped = run_sql(EXPLAINS[wrapper].format(s=inner))
    assert alone.startswith("ERROR: governance:"), alone
    assert wrapped == alone  # word for word the refusal the statement gets on its own


@pytest.mark.parametrize(
    "sql",
    [
        "EXPLAIN SELECT 1",
        "EXPLAIN ANALYZE SELECT count(*) FROM t",
        "explain /* c */ analyze -- d\n SELECT 1",
        "EXPLAIN (ANALYZE) SELECT 1",
        "EXPLAIN (FORMAT json) WITH w AS (SELECT 1 AS k) SELECT k FROM w",
        "EXPLAIN (FORMAT 'json') SELECT 1",
        "EXPLAIN ANALYZE SUMMARIZE t",
        "EXPLAIN DESCRIBE t",
        "/* outer /* inner */ still a comment */ EXPLAIN SELECT 1",
    ],
)
def test_explain_of_a_read_still_works_for_the_unrestricted_role(sql, local_conn):
    assert governance.apply_governance(sql) == sql  # unchanged, byte for byte
    out = run_sql(sql)
    assert not out.startswith("ERROR"), out


def test_explain_of_a_temp_table_follows_the_temp_table_rules(held_result, local_conn):
    assert not run_sql("EXPLAIN ANALYZE CREATE TEMP TABLE ws AS SELECT 1 AS a").startswith("ERROR")
    for name in (held_result, f'"{held_result}"'):
        out = run_sql(f"EXPLAIN ANALYZE CREATE OR REPLACE TEMP TABLE {name} AS SELECT 1 AS a")
        assert "reserved for framework-materialized results" in out


@pytest.mark.parametrize("wrapper", EXPLAINS)
def test_explain_stays_refused_for_restricted_roles(wrapper, local_conn):
    """A plan names tables and counts rows the row filter removed."""
    governance.set_active_role(JUNIOR)
    out = run_sql(EXPLAINS[wrapper].format(s="SELECT count(*) FROM cex_deposit_labels"))
    assert out.startswith("ERROR"), out


@pytest.mark.parametrize("inner", ["", "SELECT * FRM t", "EXPLAIN SELECT 1", "x", "ANALYZE x"])
def test_an_inner_statement_that_cannot_be_read_is_refused(inner, local_conn):
    for wrapper in ("EXPLAIN ", "EXPLAIN ANALYZE "):
        assert run_sql(wrapper + inner).startswith("ERROR")
        with pytest.raises(ValueError):
            governance.apply_governance(wrapper + inner)


def test_explained_splits_the_text_without_changing_it():
    for sql in ("SELECT 1", "", "-- EXPLAIN\nSELECT 1", "explained", "EXPLAIN_x SELECT 1"):
        assert gate.explained(sql) == ("", sql)
    for wrapper in ("plain", "analyze", "analyse", "option-list", "two-options", "comment-between"):
        sql = EXPLAINS[wrapper].format(s="SELECT '\u00e9' AS a")
        prefix, inner = gate.explained(sql)
        assert (prefix + inner, inner) == (sql, "SELECT '\u00e9' AS a")


# ---- the cost gate reads inside, too ----
@pytest.fixture()
def partitioned(monkeypatch, local_conn):
    spec = {
        "column": "date",
        "granularity": "day",
        "base": "s3://b/tt",
        "layout": "{base}/date={part}/*.parquet",
        "reader": "read_parquet",
        "args": "hive_partitioning=1",
    }
    monkeypatch.setattr(cost, "SOURCES", {"tt": spec})
    local_conn.execute("CREATE VIEW tt AS SELECT 1 AS id, '2025-02-21' AS date")
    return local_conn


@pytest.mark.parametrize("wrapper", ["plain", "analyze", "option-list", "comment-between"])
def test_explain_needs_the_partition_filter_its_statement_needs(wrapper, partitioned):
    out = run_sql(EXPLAINS[wrapper].format(s="SELECT count(*) FROM tt"))
    assert out.startswith("ERROR: cost policy: scanning `tt` requires a filter"), out
    sql, info = cost.apply(EXPLAINS[wrapper].format(s="SELECT * FROM tt WHERE date = '2025-02-21'"))
    assert info["expanded_paths"] == 1 and "date=2025-02-21/*.parquet" in sql
    assert gate.explained(sql)[0]  # still an EXPLAIN


@pytest.mark.parametrize("sql", ["SHOW tt", "EXPLAIN SHOW tt"])
def test_listing_the_columns_of_a_partitioned_source_needs_no_filter(sql, partitioned):
    assert not run_sql(sql).startswith("ERROR")


@pytest.mark.parametrize(
    "source, kept",
    [
        ("tt TABLESAMPLE 10%", "TABLESAMPLE SYSTEM (10 PERCENT)"),
        ("tt AS x(a, b)", "AS x(a, b)"),
        ('tt AS "my t"', 'AS "my t"'),
        ("(tt JOIN t ON TRUE)", "AS tt JOIN t ON TRUE"),
        ("tt PIVOT (count(*) FOR id IN (1))", "PIVOT(COUNT(*) FOR id IN (1))"),
    ],
)
def test_an_expanded_source_keeps_what_the_statement_hangs_on_it(source, kept, partitioned):
    before = f"SELECT * FROM {source} WHERE date = '2025-02-21'"
    sql, info = cost.apply(before)
    assert info["expanded_paths"] == 1 and "date=2025-02-21/*.parquet" in sql
    assert kept in sql, sql
    # and the comparison restricted roles are held to accepts it
    assert gate.differs_only_by(before, sql, info["calls"])


def test_a_statement_the_cost_parser_cannot_model_is_checked_by_keyword(monkeypatch, partitioned):
    """An opaque node has no tables: it counts as unparseable, never as 'reads nothing'."""
    opaque = cost.exp.Command(this="CREATE")
    monkeypatch.setattr(cost.sqlglot, "parse_one", lambda *a, **k: opaque)
    with pytest.raises(cost.CostRejected, match="requires a filter"):
        cost.apply("CREATE TEMP TABLE w AS TABLE tt")
    for sql in ("CREATE TEMP TABLE _r_1 AS TABLE tt", 'CREATE TEMP TABLE "_r_1" AS TABLE tt'):
        assert results.reserved_name_misuse(sql)
    assert results.reserved_name_misuse("CREATE TEMP TABLE w AS TABLE _r_1") is None


@pytest.fixture()
def held_result(local_conn):
    """A framework result table this session holds, so only its reserved name protects it."""
    ref = results.STORE.next_ref()
    local_conn.execute(f"CREATE TEMP TABLE {ref} AS SELECT 'measured' AS a")
    results.STORE.register(ref, local_conn, 1)
    return ref


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_comment_does_not_hide_a_reserved_name(role, held_result, local_conn):
    governance.set_active_role(role)
    for gap in (" -- c\n ", " /* c */ ", " /* /* */ c */ "):
        out = run_sql(f'CREATE OR REPLACE TEMP TABLE{gap}"{held_result}" AS SELECT 1 AS a')
        assert out.startswith("ERROR"), out
    assert local_conn.execute(f"SELECT a FROM {held_result}").fetchall() == [("measured",)]


# ---- what the engine will really execute ----
@pytest.mark.parametrize("role", EVERY_ROLE)
@pytest.mark.parametrize("statement", WRITES)
def test_a_nested_comment_does_not_change_what_the_gate_reads(statement, role, files, local_conn):
    """DuckDB nests block comments. A reader that does not takes the text in front
    of the real statement for the statement."""
    before = _state(local_conn, files)
    governance.set_active_role(role)
    for decoy in ("SELECT 1", "CREATE TEMP TABLE w AS SELECT 1"):
        out = run_sql(f"/* /* */ {decoy} --*/ \n {WRITES[statement]}")
        assert out.startswith("ERROR"), out
    assert _state(local_conn, files) == before


@pytest.mark.parametrize("statement", [s for s in WRITES if not s.startswith("temp-copy")])
def test_governance_runs_only_queries_and_temp_objects(statement, local_conn):
    """On its own, with no gate in front: the kind of statement is the engine's word."""
    with pytest.raises(ValueError, match="^governance:"):
        governance.apply_governance(WRITES[statement])


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TEMP TABLE ws AS SELECT 1 AS a",
        "create or replace temporary view ws as (select 1 as a)",
        'CREATE TEMP TABLE "w s" AS WITH q AS (SELECT 1 AS a) SELECT * FROM q',
        "CREATE TEMP TABLE IF NOT EXISTS temp.ws AS SELECT 1 AS a",
        'CREATE TEMP VIEW ws(b, "c d") AS SELECT 1, 2',
        "CREATE TEMP TABLE ws -- why\n AS -- what\n SELECT 1 AS a;",
        "CREATE TEMP TABLE \u00e9t\u00e9 AS SELECT 1 AS a",
        "CREATE TEMP TABLE ws AS FROM t",
        "CREATE TEMP TABLE ws AS SELECT id AS as_of FROM t AS x",
    ],
)
def test_temp_objects_keep_working_for_the_unrestricted_role(sql, local_conn):
    assert governance.apply_governance(sql) == sql
    assert not run_sql(sql).startswith("ERROR")


@pytest.mark.parametrize(
    "sql",
    [
        # each has a second place where a looser reader would let the query begin
        "CREATE TEMP TABLE x\u00a0AS SELECT * FROM read_csv('plainname') AS values(a)",
        "CREATE TEMP TABLE x (a /* ) as values(1) -- */ ) AS SELECT * FROM read_csv('plainname')",
        "CREATE TEMP TABLE \"x as values(1) --\" AS SELECT * FROM read_csv('plainname')",
        "CREATE TEMP TABLE x -- as values(1)\n AS SELECT * FROM read_csv('plainname')",
        "CREATE TEMP TABLE x /* as values(1) */ AS SELECT * FROM read_csv('plainname')",
        "CREATE TEMP TABLE x /* /* */ as values(1) --*/ \n AS SELECT * FROM read_csv('plainname')",
        "CREATE TEMP VIEW x AS SELECT * FROM read_csv('plainname')",
    ],
)
def test_the_query_of_a_temp_object_is_found_exactly(sql, files, local_conn):
    assert run_sql(sql).startswith("ERROR: governance:")
    assert not local_conn.execute("SELECT 1 FROM duckdb_tables() WHERE temporary").fetchall()


@pytest.mark.parametrize("blank", ["\u00a0", "\u2003", "\u202f", "\u205f", "\u3000"])
@pytest.mark.parametrize("comment", ["/* ' */", '/* " */', "/* $$ */", "/* -- */", "--\r", ""])
def test_a_statement_is_not_taken_apart_around_a_blank_the_engine_replaces(
    comment, blank, files, local_conn
):
    """DuckDB replaces such a blank or not depending on the text in front of it, so
    the inner statement alone does not say how the whole is read."""
    query = f"SELECT 1 AS{blank}$$ , a FROM x.csv --$$"
    for sql in (
        f"EXPLAIN ANALYZE {comment} {query}",
        f"{comment} EXPLAIN (ANALYZE) {query}",
        f"CREATE TEMP TABLE ws {comment} AS {query}",
        f"{comment} CREATE TEMP TABLE ws AS {query}",
        f"EXPLAIN ANALYZE {comment} CREATE TEMP TABLE ws AS {query}",
    ):
        assert run_sql(sql).startswith("ERROR"), sql
        with pytest.raises(ValueError):
            governance.apply_governance(sql)
    assert not local_conn.execute("SELECT 1 FROM duckdb_tables() WHERE temporary").fetchall()


def test_the_blanks_the_engine_replaces_are_the_ones_a_split_refuses():
    replaced = []
    for code in (*range(0x80, 0x3100), *range(0xFB00, 0x10000)):
        try:
            engine.duckdb.extract_statements(f"SELECT{chr(code)}1")
        except engine.duckdb.Error:
            continue
        replaced.append(chr(code))
    assert "\u00a0" in replaced and "\u3000" in replaced
    assert [c for c in replaced if gate._splittable(f"SELECT 1 AS a -- {c}")] == []


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_wide_blank_inside_a_value_is_an_ordinary_character(role, local_conn):
    governance.set_active_role(role)
    out = run_sql("SELECT '\u5f20\u3000\u4e09' AS name, '\u00e9' AS e")
    assert "\u5f20\u3000\u4e09" in out


# ---- file functions ----
READS_OF_A_LOCAL_FILE = {
    "literal": "SELECT * FROM read_csv('{p}')",
    "plain-name": "SELECT * FROM read_csv('plainname')",
    "computed": "SELECT * FROM read_csv({c})",
    "computed-in-list": "SELECT * FROM read_csv([{c}])",
    "literal-and-computed": "SELECT * FROM read_csv(['s3://b/a.csv', {c}])",
    "plain-name-in-list": "SELECT * FROM read_csv(['plainname'])",
    "array": "SELECT * FROM read_csv(ARRAY['plainname'])",
    "list-value": "SELECT * FROM read_csv(list_value('plainname'))",
    "cast": "SELECT * FROM read_csv(CAST('plainname' AS VARCHAR))",
    "bare-word": "SELECT * FROM read_csv(plainname)",
    "quoted-word": 'SELECT * FROM read_csv("plainname")',
    "escape-string": r"SELECT * FROM read_csv(E'plain\x6eame')",
    "dollar-string": "SELECT * FROM read_csv($$plainname$$)",
    "named-arguments": "SELECT * FROM read_csv({c}, header = true, delim = ',')",
    "lateral": "SELECT z.* FROM range(1) AS r, LATERAL read_csv({c}) AS z",
    "lateral-subquery": "SELECT z.* FROM range(1) AS r, LATERAL (SELECT * FROM read_csv({c})) AS z",
    "scalar-subquery": "SELECT (SELECT a FROM read_csv({c})) AS a",
    "exists": "SELECT 1 AS a WHERE EXISTS (SELECT * FROM read_csv({c}))",
    "cte": "WITH w AS (SELECT * FROM read_csv({c})) SELECT * FROM w",
    "union": "SELECT 'x' AS a UNION ALL SELECT a FROM read_csv({c})",
    "join-condition": "SELECT * FROM t JOIN t AS u ON u.id = (SELECT count(*) FROM read_csv({c}))",
    "order-by": "SELECT 1 AS a ORDER BY (SELECT a FROM read_csv({c}))",
    "qualified-function": "SELECT * FROM system.main.read_csv({c})",
    "quoted-function": 'SELECT * FROM "read_csv"({c})',
    "comment-before-parenthesis": "SELECT * FROM read_csv/**/({c})",
    "from-first-in-parentheses": "SELECT * FROM (FROM read_csv({c}))",
    "temp-table": "CREATE TEMP TABLE ws AS SELECT * FROM read_csv({c})",
    "temp-view": "CREATE TEMP VIEW ws AS SELECT * FROM read_csv({c})",
    "summarize": "SUMMARIZE SELECT * FROM read_csv({c})",
    "describe": "DESCRIBE SELECT * FROM read_csv({c})",
    "other-reader": "SELECT * FROM read_csv_auto({c})",
    "json": "SELECT * FROM read_json({j})",
    "json-objects": "SELECT * FROM read_json_objects({j})",
    "sniffer": "SELECT * FROM sniff_csv({c})",
    # no function at all: a name DuckDB resolves to a file
    "file-as-table": "SELECT * FROM 'x.csv'",
    "file-as-qualified-name": "SELECT * FROM x.csv",
    "file-as-quoted-qualified-name": 'SELECT * FROM "{stem}".csv',
    "describe-file": "DESCRIBE x.csv",
    "summarize-file": "SUMMARIZE x.csv",
    "show-file": "SHOW 'x.csv'",
    # functions that take a table name or a statement as text
    "query-table": "SELECT * FROM query_table('x.csv')",
    "query-table-computed": "SELECT * FROM query_table('x.' || 'csv')",
    "query-table-list": "SELECT * FROM query_table(['x.csv'])",
    "query": "SELECT * FROM query('FROM read_csv(''plain'' || ''name'')')",
    "histogram": "SELECT * FROM histogram('x.csv', a)",
    "histogram-values": "SELECT * FROM histogram_values('x.csv', a)",
    "serialized-statement": "SELECT * FROM json_execute_serialized_sql("
    "json_serialize_sql('SELECT * FROM read_csv(''plainname'')'))",
}


def _local_read(shape: str, files) -> str:
    return READS_OF_A_LOCAL_FILE[shape].format(
        p=files / "x.csv",
        c=_spelled(files / "x.csv"),
        j=_spelled(files / "j.json"),
        stem=files / "x",
    )


@pytest.mark.parametrize("role", EVERY_ROLE)
@pytest.mark.parametrize("shape", READS_OF_A_LOCAL_FILE)
def test_no_form_reads_a_local_file(shape, role, files, local_conn):
    governance.set_active_role(role)
    out = run_sql(_local_read(shape, files))
    assert out.startswith("ERROR: governance:"), out
    assert SENTINEL not in out and '"a"' not in out
    assert not local_conn.execute("SELECT 1 FROM duckdb_tables() WHERE temporary").fetchall()


@pytest.mark.parametrize("shape", READS_OF_A_LOCAL_FILE)
def test_no_form_reads_a_local_file_through_explain(shape, files, local_conn):
    out = run_sql("EXPLAIN ANALYZE " + _local_read(shape, files))
    assert out.startswith("ERROR: governance:"), out


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM enable_logging('HTTP', storage = 'file', storage_path = 'logs')",
        "SELECT * FROM enable_profiling(format = 'json', save_location = 'prof.json')",
        "SELECT * FROM disable_logging()",
        "SELECT * FROM truncate_duckdb_logs()",
        "SELECT * FROM checkpoint()",
        "SELECT * FROM load_aws_credentials()",
        "SELECT * FROM a_function_of_a_later_release('s3://b/x')",
        "SELECT * FROM dl.main.range(3)",  # a catalog's own macro, whatever its name
        "SELECT * FROM elsewhere.read_csv('s3://b/x.csv')",
    ],
)
@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_table_function_nobody_listed_is_refused(sql, role, files, local_conn):
    before = _state(local_conn, files)
    governance.set_active_role(role)
    assert run_sql(sql).startswith("ERROR: governance:")
    assert _state(local_conn, files) == before


@pytest.mark.parametrize(
    "path",
    [
        "s3://b/x.csv?s3_endpoint=127.0.0.1:9&s3_use_ssl=false",  # request options in the URL
        "s3://b/x.csv?",
        "s3://127.0.0.1:9#/x.csv",  # a bucket that ends the host part
        "s3://u@127.0.0.1/x.csv",
        "s3:///x.csv",
        "s3://b/public/../private/x.csv",
        "s3://b/../other/x.csv",
        "s3://b",
        "S3://b/x.csv",  # DuckDB matches the scheme as written: this is a local path
        " s3://b/x.csv",
        "s3a://b/x.csv",
        "https://b.s3.amazonaws.com/x.csv",
        "",
    ],
)
def test_an_allowed_scheme_leads_only_to_a_bucket(path):
    for sql in (f"SELECT * FROM read_csv('{path}')", f"SELECT * FROM read_csv(['{path}'])"):
        with pytest.raises(ValueError, match="^governance: file path"):
            governance.apply_governance(sql)
    if path.strip():
        for verb in ("SELECT * FROM", "SHOW", "DESCRIBE", "SUMMARIZE", "EXPLAIN SELECT * FROM"):
            with pytest.raises(ValueError, match="^governance: file path"):
                governance.apply_governance(f"{verb} '{path}'")


def test_a_path_keeps_its_case(monkeypatch):
    """S3 keys have one: `PUBLIC/` is not the prefix `public/`."""
    monkeypatch.setattr(hardening, "RAW_PATH_SCHEMES", ("s3://b/public/",))
    for verb in ("SELECT * FROM", "SHOW", "DESCRIBE", "SUMMARIZE"):
        governance.apply_governance(f"{verb} 's3://b/public/X.csv'")
        with pytest.raises(ValueError, match="^governance: file path 's3://b/PUBLIC/X.csv'"):
            governance.apply_governance(f"{verb} 's3://b/PUBLIC/X.csv'")


@pytest.mark.parametrize(
    "option",
    ["store_rejects = true", "rejects_table := '_r_1'", "REJECTS_SCAN => 'mine'"],
)
def test_a_reader_creates_no_table_for_rejected_rows(option):
    with pytest.raises(ValueError, match="may not store rejected rows"):
        governance.apply_governance(f"SELECT * FROM read_csv('s3://b/x.csv', {option})")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_parquet('s3://aws-public-blockchain/v1.0/eth/traces/date=2025-02-21/*')",
        "SELECT * FROM read_parquet(['s3://a/x.parquet', 's3://a/y.parquet'], filename = true)",
        "SELECT * FROM read_parquet(ARRAY['s3://a/x.parquet'])",
        "SELECT * FROM read_json('s3://my.bucket_1/[ab]*/x#1..json', columns = {'a': 'VARCHAR'})",
        "SELECT * FROM read_csv('s3://a/x.csv', ignore_errors = true, rejects_limit = 5)",
        "SELECT * FROM parquet_schema('s3://a/x.parquet')",
        "SELECT * FROM 's3://a/x.parquet'",
        "DESCRIBE SELECT * FROM read_csv('s3://a/x.csv', delim = ',', header = true)",
        "CREATE TEMP TABLE ws AS SELECT * FROM read_csv('s3://a/x.csv')",
        "EXPLAIN SELECT * FROM read_csv('s3://a/x.csv')",
    ],
)
def test_literal_s3_paths_stay_available_to_the_unrestricted_role(sql):
    assert governance.apply_governance(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM range(length('abc') + 1)",
        "SELECT * FROM generate_series(1, (SELECT count(*) FROM t WHERE id < 3))",
        "SELECT * FROM unnest([1, 2, 3])",
        "SELECT * FROM range(3) AS r, LATERAL unnest([r.range]) AS u(x)",
        "SELECT count(*) FROM duckdb_tables()",
        "SELECT name FROM duckdb_settings() LIMIT 1",
        "SELECT * FROM pragma_table_info('t')",
        "SELECT * FROM json_each('{\"a\": 1}')",
        "SHOW TABLES",
        "SHOW ALL TABLES",
        "SHOW t",
        "SELECT table_name FROM information_schema.tables",
    ],
)
def test_functions_that_open_no_file_take_any_argument(sql, local_conn):
    assert governance.apply_governance(sql) == sql
    out = run_sql(sql)
    assert not out.startswith("ERROR"), out


def test_every_table_function_of_the_engine_is_accounted_for(files, local_conn):
    """Whatever this DuckDB release ships: a function that is not listed as
    opening no file refuses a computed path, and none of the listed ones turns a
    path into the file's content."""
    names = local_conn.execute(
        "SELECT DISTINCT function_name FROM duckdb_functions() "
        "WHERE function_type IN ('table', 'table_macro') ORDER BY ALL"
    ).fetchall()
    assert len(names) > 50
    for (name,) in names:
        if name not in hardening.NO_FILE_FUNCTIONS:
            with pytest.raises(ValueError, match="^governance:"):
                governance.apply_governance(f"SELECT * FROM {name}({_spelled('/x')})")
            continue
        for arg in (f"'{files / 'x.csv'}'", "'plainname'", "'x.csv'", "x.csv"):
            for call in (f"{name}({arg})", f"{name}({arg}, 'a')"):
                try:
                    rows = local_conn.execute(f"SELECT * FROM {call}").fetchall()
                except Exception:  # noqa: BLE001 - refusing the argument is the usual answer
                    continue
                assert SENTINEL not in str(rows), call


def test_every_file_the_engine_opens_by_name_alone_is_recognised(local_conn):
    """DuckDB resolves some unknown table names to files. Asked of the engine, for
    a list wide enough to notice a new one."""
    extensions = (
        "csv tsv parquet json jsonl ndjson db duckdb ddb xlsx xls shp gpkg fgb geojson avro arrow "
        "ipc feather orc vortex lance sqlite txt log dat gz zst csv.gz csv.zst json.gz parquet.gz"
    )
    opened = 0
    for ext in extensions.split():
        for name in (f'"nofile.{ext}"', f"nofile.{ext}"):
            try:
                local_conn.execute(f"SELECT * FROM {name}")
            except Exception as e:  # noqa: BLE001
                if "does not exist" in str(e) or "syntax error" in str(e):
                    continue  # a table name like any other
            opened += 1
            with pytest.raises(ValueError, match="^governance: file path"):
                governance.apply_governance(f"SELECT * FROM {name}")
    assert opened >= 16


def test_a_scenario_macro_is_a_relation_with_a_fixed_prefix(tmp_path, monkeypatch, local_conn):
    """An operator's table macro builds its own path; its arguments may not leave it."""
    source = tmp_path / "trail"
    day = source / "us-west-2" / "2026" / "08" / "01"
    day.mkdir(parents=True)
    (day / "x.json.gz").write_bytes(gzip.compress(b'{"Records": [{"a": "row-in"}]}'))
    (macro,) = cloudops.cloudtrail_macro(str(source))
    local_conn.execute(macro)
    scenario = type(cloudops.SCENARIO)(name="s", views={"v": "t"}, macros=(macro,))
    monkeypatch.setattr(registry, "SCENARIOS", (scenario,))
    assert "row-in" in run_sql("SELECT * FROM cloudtrail_raw('2026-08-01')")
    assert "row-in" in run_sql("SELECT * FROM cloudtrail_raw(DATE '2026-08-02' - 1)")
    for region in ("../trail/us-west-2", "x?s3_endpoint=127.0.0.1:9", "us-west-2/2026/08/01/x*"):
        out = run_sql(f"SELECT * FROM cloudtrail_raw('2026-08-01', region := '{region}')")
        assert out.startswith("ERROR") and "row-in" not in out, out
    monkeypatch.setattr(registry, "SCENARIOS", ())
    assert run_sql("SELECT * FROM cloudtrail_raw('2026-08-01')").startswith("ERROR: governance:")


# ---- the text that runs is the text checked ----
# The rewrite and the cost layer print sqlglot's tree; the engine reads the print.
# Some sqlglot releases print an escape string one backslash short, which moves the
# end of the literal: what was data is then read as SQL, and a guard as data.
ESCAPES = [r"e'x\\'", r"e'x\\\\'", r"e'x\\\' '", r"e'x\134'", r"e'x\x5c'", r"E'\\'"]


@pytest.fixture()
def labels(monkeypatch, local_conn):
    local_conn.execute(
        "CREATE VIEW cex_deposit_labels AS WITH v(exchange, subject_identity, address, date) AS "
        "(VALUES ('exchange-a', 'row-id-a', 'row-addr-a', '2025-02-21'), "
        "('exchange-b', 'row-id-b', 'row-addr-b', '2025-02-21')) SELECT * FROM v"
    )
    local_conn.execute("CREATE VIEW ofac_addresses AS SELECT 'row-ofac' AS address")
    return local_conn


@pytest.mark.parametrize("escape", ESCAPES)
@pytest.mark.parametrize(
    "tail",
    [
        " , subject_identity FROM cex_deposit_labels --",
        " , l.* FROM cex_deposit_labels AS l --",
        " FROM ofac_addresses UNION ALL SELECT 1, subject_identity FROM cex_deposit_labels --",
    ],
)
def test_a_literal_never_becomes_sql(escape, tail, labels):
    governance.set_active_role(JUNIOR)
    out = run_sql(f"SELECT {escape} AS a, '{tail}' AS c FROM cex_deposit_labels")
    assert "row-id" not in out and "row-addr-b" not in out, out


def test_a_guard_must_be_where_the_engine_reads_the_table(labels):
    """Version-independent: the print of a statement whose guard went into a comment
    has as many references as the statement with its guard."""
    governance.set_active_role(JUNIOR)
    verify = governance.rewrite._verify_engine_reading
    ruled = frozenset({"cex_deposit_labels"})
    guard = "SELECT * EXCLUDE (subject_identity) FROM cex_deposit_labels WHERE exchange = 'x'"

    def check(sql):
        verify(governance.rewrite.parse_one(sql, read="duckdb"), ruled, [guard])

    check(f"SELECT address FROM ({guard}) AS l")
    check(f"WITH w AS (SELECT * FROM ({guard}) AS l) SELECT * FROM w UNION ALL ({guard})")
    for sql in (
        "SELECT * FROM cex_deposit_labels",
        "SELECT * FROM (SELECT * FROM cex_deposit_labels WHERE exchange = 'x') AS l",
        f"SELECT * FROM ({guard} OR TRUE) AS l",
        f"SELECT * FROM ({guard}) AS l, cex_deposit_labels AS m",
        f"SELECT * FROM ({guard.replace('cex_', 'main.cex_')}) AS l",
    ):
        with pytest.raises(ValueError, match="reads this statement differently"):
            check(sql)


@pytest.fixture()
def partitioned_labels(monkeypatch, labels):
    """The governed table is also a partitioned source, so it is printed twice."""
    spec = {
        "column": "date",
        "granularity": "day",
        "base": "s3://b/labels",
        "layout": "{base}/date={part}/*.parquet",
        "reader": "read_parquet",
        "args": "hive_partitioning=1",
    }
    monkeypatch.setattr(cost, "SOURCES", {"cex_deposit_labels": spec})
    executed = []
    monkeypatch.setattr(
        results, "execute", lambda conn, sql, *a: executed.append(sql) or results._direct_stub
    )
    monkeypatch.setattr(
        results,
        "_direct_stub",
        {"engine_ms": 0, "total_rows": 0, "shape": "rows", "ref": None, "evicted": [], "capped": 0}
        | {"rows_json": "[]", "n_rows": 0, "exact": True, "columns": [], "sample": []},
        raising=False,
    )
    return executed


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_an_expanded_statement_is_the_governed_one_with_its_paths(role, partitioned_labels):
    governance.set_active_role(role)
    sql = (
        'WITH w AS (SELECT address, date FROM cex_deposit_labels AS "l x" '
        "WHERE date BETWEEN '2025-02-21' AND '2025-02-22' AND address <> 'it''s \\ -- x') "
        "SELECT count(*) AS n FROM w WHERE date > '2025-01-01' AND address LIKE '%a%'"
    )
    out = run_sql(sql)
    assert not out.startswith("ERROR"), out
    (final,) = partitioned_labels
    assert final.count("date=2025-02-2") == 2
    assert ("exchange = 'exchange-a'" in final) == (role == JUNIOR)


@pytest.mark.parametrize("escape", ESCAPES)
@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_literal_never_becomes_sql_when_paths_are_expanded(escape, role, partitioned_labels):
    """The unrestricted role has no policy to lose; no role gets a file opened."""
    governance.set_active_role(role)
    for tail in (
        " , subject_identity FROM main.cex_deposit_labels --",
        ", * FROM read_csv(chr(120)) --",
    ):
        out = run_sql(
            f"SELECT {escape} AS a, '{tail}' AS c FROM cex_deposit_labels WHERE date = '2025-02-21'"
        )
        # run as governed, or refused by the comparison: nothing else may stop it
        stopped = re.search(r"statement differently|cannot be (?:verified|read)|computed", out)
        assert not out.startswith("ERROR") or stopped, out
    assert partitioned_labels or "\\\\" in escape  # an escape every release prints right does run
    for final in partitioned_labels:
        tables, calls = gate.statement_reads(final)
        assert {call[0] for call in calls} <= {"read_parquet"}, final
        assert role == ADMIN or (tables == [] and "exchange = 'exchange-a'" in final), final


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_final_text_that_differs_is_refused_and_audited_once(
    role, monkeypatch, partitioned_labels, capsys
):
    """The wiring, whatever the installed sqlglot prints: another text comes out of
    the cost layer than the one that was governed."""
    governance.set_active_role(role)
    monkeypatch.setattr(
        cost,
        "apply",
        lambda sql: (
            "SELECT * FROM cex_deposit_labels, read_csv('x' || '.csv')",
            {"sources": [], "partition_filter": None, "expanded_paths": 0, "calls": []},
        ),
    )
    *events, out = pipeline.run("SELECT address FROM cex_deposit_labels")
    assert out.startswith("ERROR: governance:") and not partitioned_labels
    assert events[-1]["phase"] == "rewrite" and events[-1]["rejected"]
    (line,) = capsys.readouterr().out.strip().splitlines()
    assert json.loads(line)["Outcome"] == "rejected"
    assert json.loads(line)["audit"]["stage"] == "governance"


def test_the_whole_rewritten_text_is_read_again(monkeypatch, labels):
    """Not only its query: the head of a CREATE is printed anew as well."""
    governance.set_active_role(JUNIOR)
    sql, read = "CREATE TEMP TABLE ws AS SELECT address FROM cex_deposit_labels", []

    def reads(text):
        read.append(text)
        return gate.statement_reads(text if text == sql else text.replace("TEMPORARY ", ""))

    monkeypatch.setattr(hardening, "_statement_reader", reads)
    with pytest.raises(ValueError, match="the only CREATE allowed"):
        governance.apply_governance(sql)
    assert len(read) == 2 and "exchange = 'exchange-a'" in read[1]


def test_the_final_text_is_compared_with_the_governed_one(labels):
    """Whatever the cost layer prints: it may put its own paths in, nothing else."""
    governed = "SELECT a FROM (SELECT * FROM tt WHERE x = 'y') AS tt WHERE d = 'e'"
    call = "read_parquet(['s3://b/1'], hive_partitioning = 1)"
    calls = [("read_parquet", ("s3://b/1",))]
    good = governed.replace("FROM tt WHERE", f"FROM {call} AS tt WHERE")
    governance.set_active_role(JUNIOR)
    governance.verify_expansion(governed, good, calls)
    for final in (
        good.replace("x = 'y'", "TRUE"),
        good.replace("s3://b/1", "s3://b/2"),
        good.replace("AS tt WHERE", "AS q WHERE"),
        good.replace("AS tt WHERE", "AS tt(a, b) WHERE"),
        good.replace("AS tt WHERE", "AS tt TABLESAMPLE 10% WHERE"),
        good + " UNION ALL SELECT address FROM cex_deposit_labels",
        good.replace("SELECT a", "SELECT a, (SELECT max(address) FROM cex_deposit_labels)"),
        "SELECT a FROM tt",
        good + " (",
    ):
        with pytest.raises(ValueError, match="^governance:"):
            governance.verify_expansion(governed, final, calls)
    timed = governed.replace("FROM tt WHERE", "FROM tt AT (VERSION => 1) WHERE")
    with pytest.raises(ValueError, match="reads the final statement differently"):
        governance.verify_expansion(timed, good, calls)
    governance.set_active_role(ADMIN)  # no policy to lose, the rules on files still hold
    governance.verify_expansion(governed, "SELECT a FROM tt", calls)
    for final in ("SELECT * FROM read_csv(chr(120))", "DELETE FROM t", good + " ("):
        with pytest.raises(ValueError, match="^governance:"):
            governance.verify_expansion(governed, final, calls)


# ---- fail closed ----
def test_no_reader_no_statement(monkeypatch, local_conn):
    for broken in (None, lambda sql: 1 / 0):
        monkeypatch.setattr(hardening, "_statement_reader", broken)
        for role in EVERY_ROLE:
            governance.set_active_role(role)
            for sql in ("SELECT 1", "EXPLAIN SELECT 1"):
                with pytest.raises(ValueError, match="cannot be verified"):
                    governance.apply_governance(sql)


@pytest.mark.parametrize("role", EVERY_ROLE)
def test_a_syntax_error_comes_from_the_engine_word_for_word(role, local_conn, capsys):
    """Invariant 5, and audited as what it is: an engine error, not a denial."""
    governance.set_active_role(role)
    sql = "SELECT 1 AS a FROM range(1) WHERE )"
    with pytest.raises(engine.duckdb.Error) as raised:
        local_conn.execute(sql)
    assert run_sql(sql) == f"ERROR: {raised.value}"
    audit = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert (audit["Outcome"], audit["audit"]["stage"]) == ("error", "engine")


@pytest.mark.parametrize(
    "sql",
    [
        # no statement as submitted, one once the result shaping puts it in parentheses
        "SELECT 1 AS k) AS q, read_csv('plainname') AS z, (SELECT 2 AS m",
        "SELECT 1 AS k) AS q, read_csv(chr(120) || '.csv') AS z, (SELECT 2 AS m",
        # no statement to DuckDB (U+000B is no blank to it), one when sqlglot prints it
        "SELECT *\x0bFROM read_csv(chr(120) || '.csv')",
        "CREATE TABLE durable AS SELECT 1 AS\x0ba",
        # the engine stops reading at U+0000
        "SELECT 1 AS a \x00 FROM read_csv('plainname')",
    ],
)
@pytest.mark.parametrize("role", EVERY_ROLE)
def test_text_the_engine_cannot_parse_goes_no_further(sql, role, files, local_conn):
    before = _state(local_conn, files)
    governance.set_active_role(role)
    out = run_sql(sql)
    assert out.startswith("ERROR") and SENTINEL not in out, out
    with pytest.raises(ValueError):
        governance.apply_governance(sql)
    assert _state(local_conn, files) == before


def test_the_gate_and_the_engine_parse_under_the_same_settings():
    """The gate parses on two connections of its own. A setting that changes the
    lexer or the parser would make its reading a different one than the engine's."""
    configured = engine.duckdb.connect()
    engine._configure(configured)
    gate.references("SELECT 1")  # opens the private connection
    settings = "SELECT name, value FROM duckdb_settings() WHERE regexp_matches(name, ?) ORDER BY 1"
    parsing = ["pars(er|ing)|expression_depth|identifier_case|integer_division|dialect"]
    want = configured.execute(settings, parsing).fetchall()
    assert len(want) >= 3
    for conn in (gate._parser, engine.duckdb.default_connection()):
        assert conn.execute(settings, parsing).fetchall() == want
