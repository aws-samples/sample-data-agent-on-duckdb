"""The Storage-layer registry: every scenario's contribution, merged.

One place answers "what can the engine mount, what must the cost gate guard,
what does the prompt say, what policies ship by default". A new scenario is
one module under `scenarios/` plus one entry in SCENARIOS.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from . import legs
from .scenarios import cloudops, onchain
from .scenarios.base import Scenario, TableCard

SCENARIOS: tuple[Scenario, ...] = (onchain.SCENARIO, cloudops.SCENARIO)


def enabled(scenarios: Iterable[Scenario] | None = None) -> list[Scenario]:
    return [s for s in (SCENARIOS if scenarios is None else scenarios) if s.enabled]


def view_defs(scenarios: Iterable[Scenario] | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    for s in enabled(scenarios):
        out.update(s.views)
    return out


def partitioned_sources(scenarios: Iterable[Scenario] | None = None) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for s in enabled(scenarios):
        out.update(s.sources)
    return out


def default_policies(scenarios: Iterable[Scenario] | None = None) -> dict:
    """Every scenario's personas, mounted or not (a policy for an absent table
    is harmless and fails closed)."""
    out: dict = {}
    for s in SCENARIOS if scenarios is None else scenarios:
        out.update(s.policies)
    return out


def cards(scenarios: Iterable[Scenario] | None = None) -> dict[str, TableCard]:
    """Every scenario's table cards, mounted or not (a card is looked up by
    bare table name, so the same card serves the raw view and its catalog-leg
    copies `s3t.*` / `glue.*` / `dl.*`)."""
    out: dict[str, TableCard] = {}
    for s in SCENARIOS if scenarios is None else scenarios:
        out.update({k.lower(): v for k, v in s.cards.items()})
    return out


def macro_names() -> frozenset[str]:
    """Table macros of every enabled scenario, by the name a statement calls."""
    ddl = (m for s in enabled(SCENARIOS) for m in s.macros)
    found = (re.search(r"\bMACRO\s+(\w+)\s*\(", m, re.IGNORECASE) for m in ddl)
    return frozenset(m[1].lower() for m in found if m)


def catalog_doc(active_legs: list[str], scenarios: Iterable[Scenario] | None = None) -> str:
    """The data section of the system prompt: each enabled scenario's doc,
    then the active catalog legs (raw views are always present)."""
    parts = [s.doc for s in enabled(scenarios) if s.doc]
    parts.append(legs.doc_section(active_legs))
    return "".join(parts)


# The cost gate (`context.cost`) and the data map (`context.datamap`) read this
# at import: raw partitioned sources of every enabled scenario.
PARTITIONED_SOURCES: dict[str, dict] = partitioned_sources()
# The data map reads this at import: table cards of every scenario.
CARDS: dict[str, TableCard] = cards()
