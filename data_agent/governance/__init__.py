"""Governance layer — authorization only: who may see what.

Authentication is AgentCore's job (the inbound JWT authorizer validates
tokens before agent code runs). This package is the authorization half: it
maps a verified principal to a role policy and rewrites every statement so
the engine only ever sees permitted rows and columns — the query-rewrite
pattern production BI engines use to inject row-level security ahead of an
embedded execution engine. Anything about what the model sees or what the
engine is asked belongs to the context layer, not here.

Two-stage mapping keeps identity churn out of policy management:
  principal (IdP-verified claims)  →  role     (tenant:role key)
  role                             →  policy   (row filter + column denylist)

    policies   the policy table, validation, role resolution, active principal
    hardening  rules for EVERY principal (writes behind a CTE or EXPLAIN,
               host-reaching functions, file paths that are computed or not
               under s3://), decided on the engine's own reading
    rewrite    RLS/CLS rewrite for restricted principals, fail-closed

Fail-closed: for restricted principals, SQL that cannot be parsed is
rejected, statement shapes sqlglot cannot model are rejected, raw file access
is rejected, no local name may reuse the name of any durable relation a bare name
can reach (governed, unlisted or internal), and every reference to a governed logical
table — through ANY catalog access method — gets the policy applied. The
engine's own parser must read the same references as the rewrite did, or the
statement is refused. A principal without a policy is the deny-all role.

Tests that monkeypatch the policy table patch `governance.policies`, the
module the functions read from; the names below are re-exports.
"""

from .hardening import RAW_PATH_SCHEMES, EngineSyntaxError, set_statement_reader
from .lakeformation import bind as bind_lf_policy
from .policies import (
    DEFAULT_ROLE,
    DENY_ALL_ROLE,
    POLICIES,
    active_policy,
    active_role,
    denied_columns,
    is_denied_all,
    resolve_role,
    set_active_role,
    source_allowed,
    visible_sources,
    visible_tables,
)
from .rewrite import (
    apply_governance,
    describe_applied,
    set_reference_parser,
    set_relation_lister,
    set_schema_prober,
    set_session_lister,
    verify_expansion,
)

__all__ = [
    "DEFAULT_ROLE",
    "DENY_ALL_ROLE",
    "POLICIES",
    "EngineSyntaxError",
    "RAW_PATH_SCHEMES",
    "active_policy",
    "active_role",
    "apply_governance",
    "bind_lf_policy",
    "denied_columns",
    "describe_applied",
    "is_denied_all",
    "resolve_role",
    "set_active_role",
    "set_reference_parser",
    "set_relation_lister",
    "set_schema_prober",
    "set_session_lister",
    "set_statement_reader",
    "source_allowed",
    "verify_expansion",
    "visible_sources",
    "visible_tables",
]
