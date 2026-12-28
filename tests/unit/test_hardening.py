"""Universal hardening — rules that apply to EVERY principal, the
unrestricted role included — and on what a local name may exempt. Each
parametrized case is an adversarial statement (see data_agent/governance/)."""

import duckdb
import pytest
from sqlglot import parse_one

from data_agent import governance
from data_agent.compute import engine, gate
from data_agent.context import datamap
from data_agent.pipeline import run_text as run_sql
from data_agent.storage import registry

JUNIOR = "exchange-a:junior"
INVESTIGATOR = "exchange-a:investigator"
FINOPS = "ops:finops"
SECOPS = "ops:secops"


# ------------------------------------------------ CTE-prefixed DML (any role)
@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT 1 AS a) INSERT INTO t SELECT a, 'z' FROM x",
        "WITH x AS (SELECT 1) DELETE FROM t WHERE id = 0",
        "WITH x AS (SELECT 1) UPDATE t SET name = 'p' WHERE id = 1",
    ],
)
def test_cte_prefixed_dml_is_rejected_for_the_unrestricted_role(sql, local_conn):
    """The read-only gate classifies on the leading keyword ('with') and lets these
    through; the hardening refuses them by statement type, for ops:admin too."""
    out = run_sql(sql)
    assert out.startswith("ERROR: governance: statement type")
    assert local_conn.execute("SELECT count(*) FROM t").fetchone()[0] == 500  # untouched


# ---------------------------------------------- banned functions (any role)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM duckdb_secrets()",
        "SELECT which_secret('s3://aws-public-blockchain/x', 's3')",
        "SELECT content FROM read_text('/etc/hosts')",
        "SELECT * FROM read_blob('/proc/self/environ')",
        "SELECT * FROM glob('/etc/*')",
        "SELECT getenv('AWS_SECRET_ACCESS_KEY')",
        "SELECT * FROM t WHERE name = (SELECT content FROM read_text('/etc/hosts'))",
    ],
)
@pytest.mark.parametrize("role", ["ops:admin", JUNIOR])
def test_host_reaching_functions_are_rejected_for_every_role(sql, role, local_conn):
    governance.set_active_role(role)
    out = run_sql(sql)
    assert out.startswith("ERROR: governance: function"), out
    assert "/etc" not in out.split("—")[0] or "not allowed" in out


def test_banned_function_ban_survives_unparseable_sql():
    """The keyword-level check runs before parsing, so DuckDB-only syntax
    sqlglot cannot model still cannot smuggle a banned function."""
    with pytest.raises(ValueError, match="function 'read_text' is not allowed"):
        governance.apply_governance("FROM read_text('/etc/hosts') SELECT content")


# ------------------------------------------------- path schemes (any role)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM '/etc/passwd'",  # replacement scan via a bare string
        "SELECT * FROM 'file:///etc/passwd'",
        "SELECT * FROM read_parquet('/tmp/x.parquet')",
        "SELECT * FROM read_csv('https://169.254.170.2/v2/credentials', header=false)",
        "SELECT * FROM read_json_auto('http://evil.example/x.json')",
        "SELECT * FROM read_parquet(['s3://ok/a.parquet', '/tmp/b.parquet'])",
    ],
)
def test_non_s3_paths_are_rejected_even_for_the_unrestricted_role(sql):
    with pytest.raises(ValueError, match="not under an allowed scheme"):
        governance.apply_governance(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_parquet('s3://aws-public-blockchain/v1.0/eth/traces/date=2025-02-21/*.parquet')",
        "SELECT * FROM 's3://aws-public-blockchain/v1.0/eth/traces/date=2025-02-21/part-0.parquet'",
        "SELECT * FROM read_parquet(['s3://a/x.parquet', 's3://a/y.parquet'], hive_partitioning=1)",
        "SELECT * FROM read_csv('s3://b/c.csv', delim=',', header=true)",  # non-path literals pass
    ],
)
def test_s3_paths_stay_allowed_for_the_unrestricted_role(sql):
    assert governance.apply_governance(sql) == sql


def test_path_like_identifier_counts_as_raw_access_for_restricted_roles():
    governance.set_active_role(JUNIOR)
    with pytest.raises(ValueError, match="raw file access via path"):
        governance.apply_governance(
            "SELECT * FROM 's3://aws-public-blockchain/v1.0/eth/traces/date=2025-02-21/part-0.parquet'"
        )


def test_ordinary_names_are_not_mistaken_for_paths(local_conn):
    """Dots in qualified names and plain identifiers are not path references."""
    assert governance.apply_governance("SELECT * FROM t") == "SELECT * FROM t"
    assert not run_sql("SELECT count(*) FROM t").startswith("ERROR")
    assert governance.apply_governance("SELECT * FROM main.t") == "SELECT * FROM main.t"


def test_explain_still_available_to_the_unrestricted_role_after_hardening():
    assert governance.apply_governance("EXPLAIN SELECT 1") == "EXPLAIN SELECT 1"


# ═══════════════════════════════════════════════════════════════════════════
# A local name may not reuse ANY mounted relation's name, listed in the role's
# policy or not. Exemptions from the table-level check are decided per
# reference: a CTE or alias declared anywhere in the statement never makes a
# reference to a real table of the same name look local.
# ═══════════════════════════════════════════════════════════════════════════
MOUNTED = {
    # table → (columns, one row per tenant; every value starting with "row-" is a sentinel)
    "cex_deposit_labels": "exchange, subject_identity, address) AS (VALUES "
    "('exchange-a', 'row-id-a', 'row-addr-a'), ('exchange-b', 'row-id-b', 'row-addr-b')",
    "cw_logs": "date, message) AS (VALUES ('2026-09-02', 'row-log')",
    "cloudtrail_events": "date, recipient_account_id, source_ip_address) AS (VALUES "
    "('2026-09-02', '111122223333', 'row-ip')",
    "cur_line_items": "billing_period, line_item_resource_id) AS (VALUES ('2026-08', 'row-res')",
    "cur_raw": "billing_period, line_item_resource_id) AS (VALUES ('2026-08', 'row-raw')",
    "ofac_addresses": "address) AS (VALUES ('row-ofac')",
}


@pytest.fixture()
def mounted_conn(local_conn):
    """Both scenarios mounted as durable views plus one catalog leg — the
    default deployment shape. `btc_transactions` exists only on the leg."""
    for name, body in MOUNTED.items():
        local_conn.execute(f"CREATE VIEW {name} AS WITH v({body}) SELECT * FROM v")
    local_conn.execute("ATTACH ':memory:' AS s3t")
    local_conn.execute("CREATE SCHEMA s3t.blockchain")
    for name in ("eth_traces", "btc_transactions"):
        local_conn.execute(
            f"CREATE TABLE s3t.blockchain.{name} AS SELECT 'row-leg' AS transaction_hash"
        )
    return local_conn


# {t} = an unlisted mounted table. Every shape reads the REAL table: DuckDB
# resolves a qualified name past any CTE, a CTE is visible only in its own
# scope, and an alias never names a FROM item (all verified on the engine).
SAME_NAME_SHAPES = {
    "cte-qualified": "WITH {t} AS (SELECT 1) SELECT * FROM main.{t}",
    "cte-catalog-qualified": "WITH {t} AS (SELECT 1) SELECT * FROM memory.main.{t}",
    "cte-catalog-only": "WITH {t} AS (SELECT 1) SELECT * FROM memory.{t}",
    "cte-quoted-mixed-case": 'WITH "{T}" AS (SELECT 1) SELECT * FROM main."{t}"',
    "derived-alias": "SELECT d.* FROM {t} AS d, (SELECT 1) AS {t}",
    "table-function-alias": "SELECT d.* FROM {t} AS d, range(1) AS {t}",
    "values-alias": "SELECT d.* FROM {t} AS d, (VALUES (1)) AS {t}(x)",
    "lateral": "SELECT s.* FROM (SELECT 1 AS k) AS {t}, LATERAL (SELECT * FROM {t} AS b) AS s",
    "exists": "SELECT * FROM {t} WHERE EXISTS (WITH {t} AS (SELECT 1) SELECT 1)",
    "correlated": "SELECT * FROM {t} AS o WHERE 1 = (WITH {t} AS (SELECT 1 AS k) "
    "SELECT max(k) FROM {t} WHERE o.* IS NOT NULL OR TRUE)",
    "scalar-in-select-list": "SELECT (WITH {t} AS (SELECT 1) SELECT 1) AS one, d.* FROM {t} AS d",
    "order-by": "SELECT * FROM {t} ORDER BY (WITH {t} AS (SELECT 1) SELECT 1)",
    "union-branch": "SELECT CAST(d AS VARCHAR) AS j FROM {t} AS d UNION ALL "
    "SELECT j FROM (WITH {t} AS (SELECT 'x' AS j) SELECT j FROM {t}) AS q",
    "cte-inside-cte": "WITH o AS (WITH {t} AS (SELECT 1 AS k) SELECT k FROM {t}) "
    "SELECT d.* FROM {t} AS d, o",
    "forward-reference": "WITH a AS (SELECT * FROM {t}), {t} AS (SELECT 1) SELECT * FROM a",
    "self-reference": "WITH {t} AS (SELECT * FROM {t}) SELECT * FROM {t}",
    "recursive-keyword": "WITH RECURSIVE {t} AS (SELECT * FROM {t}) SELECT * FROM {t}",
    "summarize": "SUMMARIZE WITH {t} AS (SELECT 1) SELECT * FROM main.{t}",
    "temp-table": "CREATE TEMP TABLE ws AS WITH {t} AS (SELECT 1) SELECT * FROM main.{t}",
    "temp-view": "CREATE TEMP VIEW ws AS WITH {t} AS (SELECT 1) SELECT * FROM main.{t}",
    "temp-target": "CREATE TEMP TABLE {t} AS SELECT * FROM {t}",
    "temp-view-target": "CREATE TEMP VIEW {t} AS SELECT * FROM memory.main.{t}",
}


def _refused_without_rows(out: str) -> None:
    assert out.startswith("ERROR: governance:"), out
    assert "row-" not in out  # no value of any mounted table surfaces


@pytest.mark.parametrize("shape", SAME_NAME_SHAPES)
@pytest.mark.parametrize(
    "role, table",
    [(FINOPS, "cex_deposit_labels"), (JUNIOR, "cw_logs"), (INVESTIGATOR, "cloudtrail_events")],
)
def test_local_name_equal_to_an_unlisted_table_is_refused(role, table, shape, mounted_conn):
    governance.set_active_role(role)
    sql = SAME_NAME_SHAPES[shape].format(t=table, T=table.upper())
    _refused_without_rows(run_sql(sql))
    # nothing was materialised for a later plain read either
    assert (
        mounted_conn.execute("SELECT count(*) FROM duckdb_tables() WHERE temporary").fetchone()[0]
        == 0
    )


# ---------------------------------------------------- what the engine reads
# The rewrite reasons on sqlglot's tree; DuckDB executes its own. Wherever the
# two read a statement differently, a reference exists that no policy decision
# was made about. `{z}` is U+200B: DuckDB reads it as a blank, sqlglot as part
# of a name.
READ_DIFFERENTLY = {
    "invisible-in-cte-name": 'WITH "{t}{z}" AS (SELECT 1 AS a) SELECT * FROM {t}{z}',
    "invisible-as-separator": "SELECT d.*{z}FROM{z}{t}{z}AS{z}d",
    "invisible-in-column-alias": "SELECT 1 AS k{z}UNION{z}ALL{z}SELECT{z}1{z}FROM{z}{t}",
    "invisible-in-table-alias": "SELECT * FROM range(1) AS x{z}CROSS{z}JOIN{z}{t}",
    "lateral-table-by-name": "SELECT z.* FROM range(1) AS r, LATERAL query_table('{t}') AS z",
    "lateral-query": "SELECT z.* FROM range(1) AS r JOIN LATERAL query('FROM {t}') AS z ON TRUE",
    "lateral-first": "SELECT * FROM LATERAL query_table('{t}') AS z",
    "lateral-in-temp-table": "CREATE TEMP TABLE ws AS SELECT * FROM LATERAL query_table('{t}')",
    "lateral-in-summarize": "SUMMARIZE SELECT * FROM LATERAL query_table('{t}') AS z",
}


@pytest.mark.parametrize("shape", READ_DIFFERENTLY)
@pytest.mark.parametrize(
    "role, table",
    [
        (FINOPS, "cex_deposit_labels"),  # not listed: no row may surface
        (JUNIOR, "cw_logs"),
        (JUNIOR, "cex_deposit_labels"),  # listed: not without its row and column policy
    ],
)
def test_a_reference_the_rewrite_cannot_see_is_refused(role, table, shape, mounted_conn):
    governance.set_active_role(role)
    _refused_without_rows(run_sql(READ_DIFFERENTLY[shape].format(t=table, z="\u200b")))


@pytest.mark.parametrize("char", ["\u200b", "\u2060", "\ufeff"])
@pytest.mark.parametrize("role", ["ops:admin", JUNIOR])
def test_blanks_only_the_engine_sees_are_refused_for_every_role(char, role, local_conn):
    governance.set_active_role(role)
    for sql in (f"SELECT * FROM duckdb_secrets{char}()", f"SELECT 1 AS k{char}"):
        assert run_sql(sql).startswith("ERROR: governance: the statement contains the invisible")


@pytest.mark.parametrize("role", ["ops:admin", JUNIOR])
def test_lateral_does_not_hide_a_file_read(role, tmp_path, local_conn):
    path = tmp_path / "x.csv"
    path.write_text("a\nrow-file\n")
    governance.set_active_role(role)
    for sql in (
        f"SELECT * FROM LATERAL read_csv('{path}')",
        f"SELECT z.* FROM range(1) AS r, LATERAL read_csv('{path}') AS z",
    ):
        _refused_without_rows(run_sql(sql))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM (FROM ofac_addresses AS a JOIN cex_deposit_labels AS b ON TRUE)",
        "SELECT * FROM (FROM cex_deposit_labels AS b JOIN cex_deposit_labels AS c ON TRUE)",
        "WITH w AS (FROM cex_deposit_labels AS a, cex_deposit_labels AS b) SELECT * FROM w",
        "SELECT * FROM (cex_deposit_labels AS b JOIN cex_deposit_labels AS c ON TRUE)",
        "SELECT * FROM (cex_deposit_labels AS b JOIN ofac_addresses AS c ON TRUE) AS j",
        "SUMMARIZE FROM cex_deposit_labels AS a CROSS JOIN cex_deposit_labels AS b",
    ],
)
def test_every_joined_table_is_guarded_wherever_the_joins_hang(sql, mounted_conn):
    """FROM-first and parenthesised joins hang on the first table node; they move
    out of its guard as nodes, so the loop that guards the rest still reaches them."""
    governance.set_active_role(JUNIOR)
    governed = governance.apply_governance(sql)
    assert governed.count("exchange = 'exchange-a'") == sql.count("cex_deposit_labels")
    out = run_sql(sql)
    assert not out.startswith("ERROR"), out
    assert "row-id" not in out and "row-addr-b" not in out


def test_the_rewrite_and_the_engine_must_agree_on_what_is_read(monkeypatch, mounted_conn):
    """Structural, not a list of known shapes: whatever the engine's own parser
    reports beyond the references the rewrite decided on refuses the statement."""
    governance.set_active_role(JUNIOR)
    sql = "SELECT address FROM cex_deposit_labels"
    parse = gate.references
    for extra in (([("", "", "cw_logs")], set()), ([], {"query_table"})):
        monkeypatch.setattr(
            governance.rewrite,
            "_reference_parser",
            lambda s, extra=extra: (parse(s)[0] + extra[0], parse(s)[1] | extra[1]),
        )
        with pytest.raises(ValueError, match="reads this statement differently"):
            governance.apply_governance(sql)
    for broken in (None, lambda s: 1 / 0):
        monkeypatch.setattr(governance.rewrite, "_reference_parser", broken)
        with pytest.raises(ValueError, match="cannot be verified"):
            governance.apply_governance(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM LATERAL query_table('cw_logs')",
        "CREATE TEMP TABLE ws AS SELECT * FROM LATERAL query_table('cw_logs')",
        "CREATE TEMP VIEW ws AS SELECT * FROM LATERAL query_table('cw_logs')",
        "SUMMARIZE SELECT * FROM LATERAL query_table('cw_logs')",
        "DESCRIBE SELECT * FROM LATERAL query_table('cw_logs')",
        "SELECT a\u200bFROM\u200bcw_logs",
        "SUMMARIZE SELECT a\u200bFROM\u200bcw_logs",
    ],
)
def test_the_comparison_covers_every_statement_kind_on_its_own(sql):
    """Called directly, so no earlier rule can be what refuses the statement."""
    with pytest.raises(ValueError, match="reads this statement differently"):
        governance.rewrite._verify_engine_reading(parse_one(sql, read="duckdb"))


@pytest.mark.parametrize(
    "read",
    [
        [("", "", "w"), ("s3t", "blockchain", "w"), ("", "", "w")],  # one read more than decided on
        [("", "", "w"), ("", "", "w")],  # the same name through another qualifier
        [("", "", "w")],
    ],
)
def test_the_comparison_counts_references_and_their_qualifiers(read, monkeypatch):
    monkeypatch.setattr(governance.rewrite, "_reference_parser", lambda s: (read, set()))
    tree = parse_one("SELECT * FROM w, s3t.blockchain.w", read="duckdb")
    with pytest.raises(ValueError, match="reads this statement differently"):
        governance.rewrite._verify_engine_reading(tree)
    monkeypatch.undo()
    governance.rewrite._verify_engine_reading(tree)  # the engine's real reading agrees


def test_an_engine_syntax_error_still_reaches_the_model(mounted_conn):
    governance.set_active_role(JUNIOR)
    out = run_sql("SELECT * FROM (ofac_addresses)")  # sqlglot accepts it, DuckDB does not
    assert out.startswith('ERROR: Parser Error: syntax error at or near ")"')  # its own words


def test_the_search_index_is_not_a_session_table(mounted_conn):
    """The data map keeps its index in a temp table; it names every table and
    column, the ones the role may not see included."""
    mounted_conn.execute(
        f"CREATE TEMP TABLE {datamap.INDEX_TABLE} AS SELECT 'cw_logs' AS name, 'row-col' AS columns"
    )
    governance.set_active_role(JUNIOR)
    for sql in (
        f"SELECT * FROM {datamap.INDEX_TABLE}",
        f"SELECT * FROM temp.{datamap.INDEX_TABLE}",
        f"CREATE OR REPLACE TEMP TABLE {datamap.INDEX_TABLE} AS SELECT 1 AS a",
    ):
        _refused_without_rows(run_sql(sql))


@pytest.mark.parametrize(
    "sql",
    [
        SAME_NAME_SHAPES["derived-alias"],
        SAME_NAME_SHAPES["cte-qualified"],
        SAME_NAME_SHAPES["temp-target"],
    ],
)
def test_the_exemptions_hold_without_the_collision_rule(sql, monkeypatch, mounted_conn):
    """The two rules are independent: with the collision refusal out of the way,
    an alias, a qualified name and a CREATE target still exempt nothing."""
    monkeypatch.setattr(governance.rewrite, "_relation_names", frozenset)
    governance.set_active_role(JUNIOR)
    with pytest.raises(ValueError, match="not in the access policy"):
        governance.apply_governance(sql.format(t="cw_logs", T="CW_LOGS"))


def test_every_roles_policy_tables_are_reserved_names(monkeypatch, mounted_conn):
    """An operator's table no card, view or engine entry knows about."""
    pol = {**governance.POLICIES, "ops:x": {"allow_raw_paths": False, "tables": {"ledger": {}}}}
    monkeypatch.setattr(governance.policies, "POLICIES", pol)
    governance.set_active_role(JUNIOR)
    with pytest.raises(ValueError, match="shadow governed table"):
        governance.apply_governance("WITH ledger AS (SELECT 1) SELECT * FROM ledger")


def test_a_temp_object_never_exempts_a_qualified_reference(mounted_conn):
    """The two-statement form: a temp object named like an unlisted table is
    refused at creation, and even if one exists the exemption covers only the
    temp object — `memory.main.<name>` still names the mounted table."""
    governance.set_active_role(JUNIOR)
    _refused_without_rows(run_sql("CREATE TEMP TABLE cw_logs AS SELECT 1 AS a"))
    mounted_conn.execute("CREATE TEMP TABLE cw_logs AS SELECT 1 AS a")  # by other means
    for ref in ("memory.main.cw_logs", "main.cw_logs", "memory.cw_logs"):
        _refused_without_rows(run_sql(f"SELECT * FROM {ref}"))


@pytest.mark.parametrize(
    "sql",
    [
        # exists only on a catalog leg: no scenario, card or policy names it
        "WITH btc_transactions AS (SELECT 1) SELECT * FROM s3t.blockchain.btc_transactions",
        "WITH eth_traces AS (SELECT 1) SELECT * FROM s3t.blockchain.eth_traces",
        # the engine's own catalog lists every table, column and view definition;
        # DuckDB flags those views temporary, but they are not session objects
        "SELECT view_name, sql FROM duckdb_views",
        "SELECT table_name, column_name FROM duckdb_columns",
        "SELECT table_name FROM information_schema.tables",
        "SELECT name FROM temp.sqlite_master",
        "WITH tables AS (SELECT 1) SELECT table_name FROM information_schema.tables",
        "WITH columns AS (SELECT 1) SELECT column_name FROM information_schema.columns",
        "SELECT * FROM duckdb_views WHERE EXISTS (WITH duckdb_views AS (SELECT 1) SELECT 1)",
        "SELECT * FROM sqlite_master WHERE EXISTS (WITH sqlite_master AS (SELECT 1) SELECT 1)",
        "SELECT d.* FROM pg_class AS d, (SELECT 1) AS pg_class",
        "SELECT * FROM duckdb_logs WHERE EXISTS (WITH duckdb_logs AS (SELECT 1) SELECT 1)",
    ],
)
def test_relations_no_policy_or_card_names_are_covered_too(sql, mounted_conn):
    governance.set_active_role(FINOPS)
    _refused_without_rows(run_sql(sql))


def test_a_table_denied_by_the_session_overlay_stays_denied(mounted_conn):
    """A failed Lake Formation fetch REMOVES the table from the session policy
    (table-level deny); a same-named local must not bring it back."""
    pol = {**governance.POLICIES[INVESTIGATOR]}
    pol["tables"] = {k: v for k, v in pol["tables"].items() if k != "cex_deposit_labels"}
    governance.set_active_role(INVESTIGATOR)
    governance.policies.set_session_policy(pol)
    for shape in ("cte-qualified", "derived-alias", "exists"):
        _refused_without_rows(
            run_sql(SAME_NAME_SHAPES[shape].format(t="cex_deposit_labels", T="X"))
        )


def test_every_scenario_table_is_a_refused_local_name_mounted_or_not():
    """No engine catalog needed: a scenario whose dataset has not landed yet
    must not become reachable the moment it does."""
    governance.set_active_role(SECOPS)
    for table in registry.CARDS:
        with pytest.raises(ValueError, match="shadow governed table"):
            governance.apply_governance(f"WITH {table} AS (SELECT 1) SELECT * FROM {table}")


@pytest.mark.parametrize("lister", [None, lambda: 1 / 0])
def test_unverifiable_local_names_fail_closed(lister, monkeypatch):
    """When the engine cannot say which relations it holds, a statement that
    introduces a name is refused; one that introduces none is unaffected."""
    monkeypatch.setattr(governance.rewrite, "_relation_lister", lister)
    governance.set_active_role(JUNIOR)
    with pytest.raises(ValueError, match="cannot be verified"):
        governance.apply_governance("WITH w AS (SELECT 1 AS a) SELECT * FROM w")
    assert "exchange = 'exchange-a'" in governance.apply_governance(
        "SELECT * FROM cex_deposit_labels"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "WITH w AS (SELECT * FROM cex_deposit_labels) SELECT count(*) AS n FROM w",
        "WITH a AS (SELECT * FROM cex_deposit_labels), b AS (SELECT * FROM a) SELECT * FROM b",
        "SELECT * FROM (WITH w AS (SELECT 1 AS k) SELECT k FROM w) AS q",
        "WITH w AS (SELECT 1 AS k) SELECT (SELECT max(k) FROM w) AS m FROM ofac_addresses",
        "WITH RECURSIVE hops(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM hops WHERE n < 3) "
        "SELECT max(n) AS n FROM hops",
        "WITH columns AS (SELECT 1 AS k) SELECT k FROM columns",  # information_schema-only name
        # `recurring.` is the one qualifier that names a CTE (DuckDB's USING KEY recursion)
        "WITH RECURSIVE h(a, b) USING KEY (a) AS (SELECT 1, 1 UNION SELECT h.a, h.b + 1 "
        "FROM h, recurring.h AS r WHERE h.b < 3) SELECT * FROM h",
        "SELECT s.* FROM ofac_addresses AS o, LATERAL (SELECT o.address AS a) AS s",
        "SELECT u.x FROM ofac_addresses AS o, LATERAL unnest([1, 2]) AS u(x)",
        "SELECT * FROM cex_deposit_labels PIVOT (count(*) FOR exchange IN ('exchange-a'))",
        "SHOW TABLES",
        "DESCRIBE ofac_addresses",
        "SELECT l.address FROM cex_deposit_labels AS l JOIN ofac_addresses AS o ON TRUE",
        "SELECT x FROM (VALUES (1)) AS v(x)",
    ],
)
def test_ordinary_local_names_keep_working(sql, mounted_conn):
    governance.set_active_role(JUNIOR)
    out = run_sql(sql)
    assert not out.startswith("ERROR"), out
    assert "row-id" not in out and "row-addr-b" not in out  # still governed


def test_session_tables_stay_readable_bare_or_through_the_temp_catalog(mounted_conn):
    governance.set_active_role(JUNIOR)
    assert not run_sql("CREATE TEMP TABLE ws AS SELECT * FROM cex_deposit_labels").startswith("ERR")
    for ref in ("ws", "temp.ws", "temp.main.ws"):
        out = run_sql(f"SELECT address FROM {ref}")
        assert "row-addr-a" in out and "row-addr-b" not in out, out
    # rebuilding a working set from itself is the target AND a session read
    again = run_sql("CREATE OR REPLACE TEMP TABLE ws AS SELECT address FROM ws")
    assert not again.startswith("ERROR"), again


def test_the_unrestricted_role_is_untouched_by_the_local_name_rule(mounted_conn):
    sql = "WITH cw_logs AS (SELECT 1 AS k) SELECT * FROM main.cw_logs"
    assert governance.apply_governance(sql) == sql
    assert "row-log" in run_sql(sql)


def test_session_objects_and_mounted_relations_do_not_overlap(mounted_conn):
    mounted_conn.execute("CREATE TEMP TABLE mine AS SELECT 1 AS a")
    mounted_conn.execute("CREATE TEMP VIEW my_view AS SELECT 1 AS a")
    assert engine.session_objects() == {"mine", "my_view"}
    names = engine.mounted_relations()
    assert {*MOUNTED, "duckdb_views", "sqlite_master", "pg_class"} <= names
    assert not names & {"mine", "my_view"}
    assert "columns" not in names  # information_schema: only a qualified name reaches it


def test_an_unresolved_name_is_an_error_not_a_python_variable():
    conn = duckdb.connect()
    engine._configure(conn)
    with pytest.raises(duckdb.CatalogException, match="does not exist"):
        conn.execute("SELECT * FROM conn")  # a local variable of this very frame


def test_the_relation_list_is_taken_before_the_catalog_legs_attach(monkeypatch):
    """Zero network per statement: enumerating a REST catalog is a remote call,
    and a leg's tables are reachable only through a qualified name anyway."""
    order = []
    monkeypatch.setattr(engine, "_s3_secrets", lambda c: None)
    monkeypatch.setattr(
        engine, "_mount_scenarios", lambda c: c.execute("CREATE VIEW cw_logs AS SELECT 1 AS a")
    )
    listing = engine._durable_names
    monkeypatch.setattr(engine, "_durable_names", lambda c: order.append("list") or listing(c))
    monkeypatch.setattr(engine.legs, "attach", lambda c: order.append("attach"))
    engine.reset()
    assert "cw_logs" in engine.mounted_relations() and "cw_logs" in engine.mounted_relations()
    assert order == ["list", "attach"]  # listed once, not per statement
    engine.reset()
