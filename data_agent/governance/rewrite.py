"""RLS/CLS rewrite for restricted principals — fail-closed, total by construction.

Every reference to a governed logical table, through any access method,
becomes `(SELECT * EXCLUDE (...) FROM <table> WHERE <pred>) AS <alias>`.
"""

from __future__ import annotations

from collections import Counter

from sqlglot import exp, parse_one

from data_agent.storage import registry

from . import hardening, policies

# Raw file access must be rejected for restricted principals, otherwise a path
# read bypasses every table-level policy. This is an ALLOWLIST on purpose.
#
# The previous denylist matched sqlglot's Python CLASS name against
# ("readparquet", "readcsv", "readjson"). sqlglot only models a handful of
# functions as dedicated classes; everything else parses to `exp.Anonymous`,
# whose class name is always "anonymous". Measured against DuckDB's function
# catalogue, 7 of 10 file-reading functions slipped through — including
# `parquet_scan` (a direct alias of read_parquet) and `read_csv_auto` — and
# "readjson" could never match at all because sqlglot has no ReadJSON class.
# Enumerating names is not a fix either: DuckDB adds table functions every
# release, so a denylist is permanently behind.
#
# The shape of the AST gives a stable test instead: every FROM/JOIN source is an
# `exp.Table`, and a plain table reference — bare, catalog-qualified, CTE name
# or temp table — always has an `exp.Identifier` as its `this`. A table-valued
# function never does. So: only Identifier sources are allowed.
#
# Exception list, by AST class, for table functions that provably cannot reach
# external storage (pure generators). Keep it minimal and justify additions:
#   GenerateSeries — range() / generate_series(), arithmetic only
# (`FROM unnest([...])` needs no entry: it produces no exp.Table node at all.)
_TABLE_FUNC_ALLOWED = ("GenerateSeries",)
# the same functions by the names the engine's own parser reports
_ENGINE_FUNC_ALLOWED = frozenset({"range", "generate_series", "unnest"})

# Statement shapes the rewrite can reason about. Same posture as the table
# function check — an allowlist on the AST, because the failure mode of a
# denylist is silent: sqlglot parses anything it does not model (EXPLAIN,
# `SHOW <table>`, future syntax) into an opaque `exp.Command` that contains
# NO exp.Table nodes, so a rewrite loop finds nothing to guard and returns the
# statement untouched. `EXPLAIN ANALYZE SELECT ... FROM cex_deposit_labels`
# would execute the ungoverned query and return real cardinalities of denied
# rows in the plan. Anything outside this tuple is rejected for restricted
# principals; the unrestricted role never reaches this check.
_GOVERNABLE_ROOTS = (
    exp.Select,
    exp.SetOperation,  # UNION / INTERSECT / EXCEPT
    exp.Subquery,  # a parenthesised query
    exp.Create,  # CREATE TEMP TABLE|VIEW ... AS <query> (the gate enforces TEMP)
    exp.Describe,
    exp.Summarize,
    exp.Show,  # SHOW TABLES etc.; `SHOW <table>` parses as Command and is rejected
)

# CLS must be schema-aware: the same logical table exposes different schemas
# per access method (the raw full-history view's glob binds the FIRST file's
# schema, which lacks recent columns like `fee`). EXCLUDE-ing a column the
# relation doesn't expose is a binder error, so the pipeline registers the
# engine's schema prober (DESCRIBE, cached per reference) and we exclude the
# intersection. A column absent from the schema is unreachable anyway —
# skipping it cannot widen access. Without a prober we keep the full EXCLUDE
# list (worst case: the engine rejects the query — fail closed, never open).
_schema_prober = None
_schema_cache: dict[str, frozenset] = {}


def set_schema_prober(fn) -> None:
    """Register `fn(ref_sql) -> set[str]` returning a relation's columns."""
    global _schema_prober
    _schema_prober = fn
    _schema_cache.clear()


# Table-level deny-by-default: a restricted principal may reference a
# table only if its policy names it, it is a CTE of the statement (named bare),
# or it is a session temp object the principal created. The
# session-object lister is registered by the pipeline (compute.engine), so
# this module still imports nothing from compute. No lister → fail closed:
# the empty set means a bare temp read is refused rather than allowed.
_session_lister = None


def set_session_lister(fn) -> None:
    """Register `fn() -> set[str]` returning the session's temp object names."""
    global _session_lister
    _session_lister = fn


def _session_objects() -> frozenset[str]:
    if _session_lister is None:
        return frozenset()
    try:
        return frozenset(n.lower() for n in _session_lister())
    except Exception:  # noqa: BLE001 — listing failed → no exemptions (fail closed)
        return frozenset()


# Local names against everything mounted: which relations exist is the
# engine's knowledge, wired like the two above. No lister, or a listing that
# failed → the statement that introduces a name is refused (fail closed).
_relation_lister = None


def set_relation_lister(fn) -> None:
    """Register `fn() -> set[str]` returning every durable relation name a bare
    reference can reach (mounted views and the engine's own catalog views)."""
    global _relation_lister
    _relation_lister = fn


def _relation_names() -> frozenset[str]:
    """Every name a local name must not reuse: the tables of every scenario
    (mounted or not) and of every role's policy — known without the engine, and
    independent of what the active session policy dropped — plus what the
    engine holds. Raises ValueError when the engine cannot say."""
    known = {*registry.cards(), *registry.view_defs(), *registry.partitioned_sources()}
    for policy in (*policies.POLICIES.values(), policies.active_policy()):
        known.update(policy.get("tables") or {})
    try:
        known.update(_relation_lister())
    except Exception as e:  # noqa: BLE001 — unknown relations → no local names (fail closed)
        raise ValueError(
            "governance: the statement's local names cannot be verified against the engine's "
            "tables — the statement is refused"
        ) from e
    return frozenset(n.lower() for n in known)


# The engine's own reading of a query, compute.gate: wired by the
# pipeline like the listers. No parser -> every rewritten statement is refused.
_reference_parser = None
_guard_finder = None
_expansion_checker = None


def set_reference_parser(references, references_inside, differs_only_by) -> None:
    """Register `references(query) -> (relation references, table function names)`,
    `references_inside(query, selects) -> relation references` and
    `differs_only_by(before, after, calls) -> bool`."""
    global _reference_parser, _guard_finder, _expansion_checker
    _reference_parser = references
    _guard_finder, _expansion_checker = references_inside, differs_only_by


def _verify_engine_reading(
    tree: exp.Expression, ruled: frozenset[str] = frozenset(), guards: list[str] | None = None
) -> None:
    """The engine must read exactly the relations the rewrite decided on, and every
    one with a row or column rule (`ruled`) as the FROM of its guard (`guards`).

    Every rule above reasons on sqlglot's tree, and DuckDB executes its own
    reading of the re-printed text. Wherever the two differ, a reference exists
    that no decision was made about (`LATERAL query_table('t')`, blanks only
    DuckDB knows). So the last step compares the two readings of the rewritten
    statement, reference by reference, instead of trusting a list of known
    differences.

    Counted, not compared as sets: a second, unguarded read of a table that is
    also read guarded must not hide behind the first. The price is a few forms
    DuckDB's parser duplicates (`CASE (subquery) WHEN .. WHEN ..`). The guards are
    looked up in the engine's tree as well: what is compared is the printed text,
    and a literal printed wrongly can carry a guard off into a string or a comment
    and leave as many references as before. Scalar
    functions are not compared: a catalog macro such as pg_get_viewdef() is a
    plain call in both trees (metadata, docs/design.md "Out of scope")."""
    query = tree.expression if isinstance(tree, exp.Create) else tree
    if query is None:
        return  # CREATE TEMP TABLE x (a INT): no query, nothing is read
    decided = sorted(
        (t.catalog.lower(), t.db.lower(), t.name.lower())
        for t in query.find_all(exp.Table)
        if isinstance(t.this, exp.Identifier)
    )
    try:
        text = query.sql(dialect="duckdb")
        tables, functions = _reference_parser(text)
        ruled_reads = Counter(t for t in tables if t[2] in ruled)
        if ruled_reads:
            ruled_reads -= Counter(_guard_finder(text, guards or []))
    except Exception as e:  # noqa: BLE001 — no second reading → no statement (fail closed)
        raise ValueError(
            f"governance: what the statement reads cannot be verified, the engine says: {e}"
        ) from e
    if sorted(tables) != decided or functions - _ENGINE_FUNC_ALLOWED or ruled_reads:
        raise ValueError(
            "governance: the engine reads this statement differently from the policy rewrite — "
            "refused. Write tables as plain FROM / JOIN items; put a subquery used as a CASE "
            "operand, a function argument or in a named WINDOW into a CTE (the engine repeats it)"
        )


def verify_expansion(governed: str, final: str, calls: list) -> None:
    """The last text before the engine, when the cost layer printed the statement
    anew: `calls` are the (reader, paths) it put in place of partitioned sources.
    For every role it opens nothing the rules refuse; for a restricted role it is
    the governed statement and those calls, nothing else. Raises ValueError."""
    hardening.check_final_text(final)
    if policies.active_policy().get("allow_raw_paths", False):
        return
    try:
        same = _expansion_checker(governed, final, calls)
    except Exception as e:  # noqa: BLE001 - no comparison -> no statement (fail closed)
        raise ValueError(f"governance: the final statement cannot be verified ({e})") from e
    if not same:
        raise ValueError(
            "governance: the engine reads the final statement differently from the governed one - "
            "refused. Write string literals without escapes (no E'...')"
        )


def _columns_of(ref_sql: str) -> frozenset | None:
    if _schema_prober is None:
        return None
    if ref_sql not in _schema_cache:
        try:
            _schema_cache[ref_sql] = frozenset(c.lower() for c in _schema_prober(ref_sql))
        except Exception:  # noqa: BLE001 — probe failure → keep full denylist
            return None
    return _schema_cache[ref_sql]


def describe_applied(sql: str) -> dict:
    """Summarize what the active policy applies to the governed tables named in
    `sql` — for the UI trace, so a reader sees WHICH rows/columns were governed,
    not just that governance ran. Best-effort: parse failures return empty."""
    policy = policies.active_policy()
    tables = policy.get("tables", {})
    if policy.get("allow_raw_paths", False) and not tables:
        return {"rls": [], "cls": []}
    try:
        tree = parse_one(sql, read="duckdb")
    except Exception:  # noqa: BLE001 — trace is best-effort; rewrite path owns fail-closed
        return {"rls": [], "cls": []}
    referenced = {t.name.lower() for t in tree.find_all(exp.Table)}
    rls, cls = [], []
    for name, rule in tables.items():
        if name not in referenced:
            continue
        if rule.get("row_filter"):
            rls.append({"table": name, "predicate": rule["row_filter"]})
        for col in rule.get("deny_columns") or []:
            cls.append({"table": name, "column": col})
    return {"rls": rls, "cls": cls}


def _guard_subquery(tbl: exp.Table, rule: dict) -> exp.Subquery:
    """Build (SELECT * EXCLUDE(...) FROM <table> WHERE <pred>) AS <alias>.

    Query modifiers hanging off the table node (PIVOT, and the joins of a
    FROM-first or parenthesised join) are moved OUT of the guard onto the
    returned subquery, so the policy is applied to the base relation and the
    modifier operates on governed rows — never the reverse. The nodes are
    moved, not copied: a table joined here is guarded when the caller's loop
    reaches it, in place.
    """
    deny = rule.get("deny_columns") or []
    pred = rule.get("row_filter") or "TRUE"
    alias = tbl.alias or tbl.name
    modifiers = {k: tbl.args.pop(k) for k in ("joins", "laterals", "pivots") if tbl.args.get(k)}
    # regenerate the original (possibly catalog-qualified) table reference
    ref = tbl.copy()
    ref.set("alias", None)
    if len(list(ref.find_all(exp.Table))) != 1:  # a guard holds one relation, whatever hangs off it
        raise ValueError(f"governance: table reference {tbl.name!r} cannot be governed as written")
    ref_sql = ref.sql(dialect="duckdb")
    if deny:
        cols = _columns_of(ref_sql)
        if cols is not None:
            deny = [c for c in deny if c.lower() in cols]
    exclude = f" EXCLUDE ({', '.join(deny)})" if deny else ""
    # `ref_sql` (sqlglot re-serialization) and `pred`/`deny` (validated policy)
    # are safe to interpolate; `alias` is the one part that arrives from the
    # model as a raw string (Table.alias). It is NOT interpolated into the
    # parsed text — the guard body is parsed with a fixed placeholder alias and
    # the real alias is attached through the AST, quoted when it is not a bare
    # identifier. A hostile alias therefore cannot (a) break the parse — an
    # alias of `a)` used to raise a sqlglot ParseError that escaped the Govern
    # stage's ValueError handler and left the attempt unaudited (T006) — nor
    # (b) append a statement, since it never becomes free SQL text at all.
    wrapped = parse_one(
        f"SELECT * FROM (SELECT *{exclude} FROM {ref_sql} WHERE {pred}) AS _guard",  # nosec B608 - ref_sql/pred are sqlglot/policy-derived; alias attached via AST below
        read="duckdb",
    )
    guard = wrapped.find(exp.Subquery)
    guard.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
    for key, nodes in modifiers.items():
        guard.set(key, nodes)
    return guard


def _local_names(tree: exp.Expression) -> set[str]:
    """Every name the statement introduces itself: CTE names, the CREATE
    target, derived-table aliases (subquery, VALUES, unnest, lateral), and
    table aliases that differ from the table's own name."""
    names = {d.alias.lower() for d in tree.find_all(exp.DerivedTable) if d.alias}  # CTEs too
    if isinstance(tree, exp.Create):
        target = tree.this.find(exp.Table)  # `x` or `x (col, ...)`
        names.add(target.name.lower() if target is not None else "")
    names.update(t.alias.lower() for t in tree.find_all(exp.Table) if t.alias and t.alias != t.name)
    return names


def _in_temp_catalog(tbl: exp.Table) -> bool:
    """`temp.x` / `temp.main.x` — the only qualified spelling of a session object."""
    return (tbl.catalog or tbl.db).lower() == "temp"


def _unlisted_references(tree: exp.Expression, governed_tables: dict) -> list[str]:
    """Base-table references the policy does not name, as written.

    What is NOT one, decided per reference and never by subtracting names:
      * a table the policy names (guarded below, or readable with `{}`);
      * the CREATE target itself — that node, not other nodes of the same name;
      * a BARE name of one of the statement's CTEs (or `recurring.<cte>`, the
        engine's spelling inside a USING KEY recursion). Any other qualified
        reference resolves in the catalog past any CTE, and an alias never
        names a FROM item, so neither is exempt. Which scope the CTE is visible
        in does not matter: the caller has already refused a CTE named like any
        relation, so out of scope the bare name resolves to nothing;
      * a session temp object, bare or through the `temp` catalog."""
    target = tree.this if isinstance(tree, exp.Create) else None
    ctes = {cte.alias.lower() for cte in tree.find_all(exp.CTE)}
    rest = []
    for tbl in tree.find_all(exp.Table):
        if tbl is target or not isinstance(tbl.this, exp.Identifier):
            continue  # table functions and paths were handled by the caller
        name = tbl.name.lower()
        qualified = tbl.args.get("db") is not None or tbl.args.get("catalog") is not None
        recurring = tbl.db.lower() == "recurring" and tbl.args.get("catalog") is None
        if name in governed_tables or (name in ctes and (recurring or not qualified)):
            continue
        rest.append((name, qualified and not _in_temp_catalog(tbl), tbl))
    session = _session_objects() if rest else frozenset()
    return sorted(
        {
            ".".join(p.name for p in tbl.parts).lower()
            for name, outside_temp, tbl in rest
            if outside_temp or name not in session
        }
    )


def apply_governance(sql: str) -> str:
    """Rewrite one statement under the active policy. Raises ValueError to
    reject (EngineSyntaxError, with the engine's message, for text it cannot parse).
    Returns the (possibly unchanged) SQL string."""
    policy = policies.active_policy()
    if policy.get("deny_all", False):
        raise ValueError(
            f"governance: no access policy is assigned to principal '{policies.active_role()}' — "
            "access denied"
        )
    tree = hardening.universal_checks(sql)  # every principal, the unrestricted role included
    governed_tables = policy.get("tables", {})
    if policy.get("allow_raw_paths", False) and not governed_tables:
        return sql  # unrestricted role: engine sees the statement as-is

    if tree is None:  # fail closed for restricted principals
        try:
            parse_one(sql, read="duckdb")
        except Exception as e:
            raise ValueError(f"governance: statement could not be parsed ({e})") from e
        raise ValueError("governance: statement could not be parsed")

    # statement shape must be one the rewrite can see through (see the note
    # on _GOVERNABLE_ROOTS: an opaque Command carries no table nodes)
    if isinstance(tree, exp.Command) or not isinstance(tree, _GOVERNABLE_ROOTS):
        shown = tree.this if isinstance(tree, exp.Command) else type(tree).__name__
        raise ValueError(
            f"governance: statement type {str(shown).strip()!r} cannot be governed for this "
            "principal — use SELECT / WITH / DESCRIBE / SUMMARIZE or CREATE TEMP TABLE ... AS"
        )

    # raw file access bypasses table policies — reject unless allowed
    if not policy.get("allow_raw_paths", False):
        for tbl in hardening.from_items(tree):
            inner = tbl.this
            if hardening.is_path_ref(tbl):
                raise ValueError(
                    f"governance: raw file access via path {tbl.name!r} is not permitted "
                    "for this principal — use the governed tables"
                )
            if isinstance(tbl, exp.Table) and isinstance(inner, exp.Identifier):
                continue  # a real table/view/CTE reference
            kind = type(inner).__name__
            if kind in _TABLE_FUNC_ALLOWED:
                continue
            # Anonymous carries the real function name in `this`; modelled
            # functions (ReadParquet, ...) only have the class name.
            shown = inner.this if kind == "Anonymous" else kind
            raise ValueError(
                f"governance: raw file access via table function {shown!r} is not "
                "permitted for this principal — use the governed tables"
            )

    # No local name may reuse a governed table's name. Collecting CTE/CTAS names
    # and SKIPPING any table node that bears one is not enough:
    # `WITH cex_deposit_labels AS (SELECT * FROM cex_deposit_labels) SELECT
    # subject_identity FROM cex_deposit_labels` makes the governed name "local",
    # so the inner base-table reference gets no guard and the denied-column
    # check is skipped too (also via
    # `CREATE TEMP TABLE cex_deposit_labels AS SELECT * FROM cex_deposit_labels`,
    # where the CTAS target exempts the source on the right-hand side).
    # Scoping the exemption correctly is fragile (recursive CTEs, nested
    # scopes, DuckDB's temp-schema search order); refusing the collision is
    # not. With no collision, every exp.Table node that carries a governed
    # name IS a reference to the governed table, and every one gets guarded.
    #
    # The rule covers every durable relation a bare name can reach, not only the
    # tables this role's policy names: a CTE in some other scope that takes an UNLISTED
    # table's name must not make the real reference look local to the
    # deny-by-default check below.
    local = _local_names(tree)
    clash = sorted(local & _relation_names()) if local else []
    if clash:
        raise ValueError(
            f"governance: local name(s) {clash} shadow governed table(s) or another existing "
            "relation — a CTE, temp table/view or alias may not reuse the name of any table "
            "or view, whether or not your role may read it; choose another name"
        )

    # Table-level deny-by-default: the rewrite only guards tables the
    # policy NAMES, so a mounted-but-unlisted table (another scenario's, or
    # the runtime's own cw_logs export) would otherwise execute ungoverned,
    # its full contents one ordinary question away.
    # Refuse every base-table reference that the policy does not name, is not
    # a bare CTE name, and is not a session temp object the principal
    # created. A policy entry with an empty rule ({}) means "readable, no
    # row/column restriction"; it is allowed here and skipped by the guard
    # loop below. Path refs and table functions were already handled above.
    stray = _unlisted_references(tree, governed_tables)
    if stray:
        allowed = sorted(governed_tables) or ["(none)"]
        raise ValueError(
            f"governance: table(s) {stray} are not in the access policy for role "
            f"'{policies.active_role()}' — this role may query: {allowed} (name CTEs and session "
            "temp tables without a catalog or schema prefix)"
        )

    # A restricted principal that explicitly names a denied column is a clean
    # AuthZ denial — reject with a message the model can relay ("this column is
    # not visible to your role"), rather than silently EXCLUDE-ing it and
    # letting the engine raise an opaque binder error later. Data is never
    # exposed either way (fail-closed); this just makes the boundary legible.
    _reject_denied_columns(tree, governed_tables)

    guards = []
    for tbl in list(tree.find_all(exp.Table)):
        name = tbl.name.lower()
        rule = governed_tables.get(name)
        if not rule:  # unlisted (refused above) or listed with no restriction ({})
            continue
        guard = _guard_subquery(tbl, rule)
        guards.append(guard.this.sql(dialect="duckdb"))
        parent = tbl.parent
        if isinstance(parent, exp.Describe | exp.Summarize) and parent.this is tbl:
            # DESCRIBE <table> / SUMMARIZE <table> take a relation, not a
            # parenthesised subquery: emit DESCRIBE SELECT * FROM (guard)
            tbl.replace(exp.select("*").from_(guard))
        else:
            tbl.replace(guard)

    ruled = frozenset(name for name, rule in governed_tables.items() if rule)
    _verify_engine_reading(tree, ruled, guards)
    governed = tree.sql(dialect="duckdb")
    hardening.check_final_text(governed)  # a CREATE with its head, not only its query
    return governed


def _reject_denied_columns(tree, governed_tables: dict) -> None:
    """Raise ValueError if the statement explicitly references a column denied
    to the active role. Scans column references and matches denied names of any
    governed table present in the statement. Conservative on purpose: if a bare
    column name matches a denied column of a governed table in scope, reject —
    the alternative (silent EXCLUDE) hides the boundary behind a binder error."""
    # denied columns across all governed tables actually referenced here
    referenced = {t.name.lower() for t in tree.find_all(exp.Table)}
    denied: set[str] = set()
    for name, rule in governed_tables.items():
        if name in referenced:
            denied.update(c.lower() for c in (rule.get("deny_columns") or []))
    if not denied:
        return
    for col in tree.find_all(exp.Column):
        if col.name.lower() in denied:
            raise ValueError(
                f"governance: column '{col.name}' is not visible to role "
                f"'{policies.active_role()}' — your access policy hides it"
            )
