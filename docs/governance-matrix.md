# Governance coverage matrix · 2026-12-24 04:29Z

6 personas × 6 access paths (raw, s3t, glue, dl, mcp, tool) × 5 statement shapes (plain, cte, setop, derived_alias, create_temp_as) = 180 cells, plus 5 table-level deny cells (one unlisted table per restricted persona), plus 6 foreign-handle cells (a `_r_<n>` minted by another principal, one per persona), plus 5 source-denied cells (a gateway source outside the persona's `sources` allowlist, one per restricted persona), plus 138 decoy-name cells (decoy_cte, decoy_alias, decoy_nested_cte: a local name equal to an unlisted table's, for every table a restricted persona may not read). Every cell is one statement through the real gate → govern → cost → execute pipeline on a local engine shaped like the deployed catalog (built from the table cards); the expected outcome is derived from the persona's policy, never hand-written. Zero network, zero tokens — the same cells run as `tests/unit/test_gov_matrix.py` in CI.

| Persona | raw | s3t | glue | dl | mcp | tool | deny (raw) | deny (tool) | decoy names |
|---|---|---|---|---|---|---|---|---|---|
| admin | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | — | 1/1 ((foreign handle)) | — |
| finops | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 (cw_logs) | 2/2 ((foreign handle), (source labels-api)) | 36/36 |
| investigator | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 (cw_logs) | 2/2 ((foreign handle), (source redshift)) | 12/12 |
| junior | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 (cw_logs) | 2/2 ((foreign handle), (source redshift)) | 12/12 |
| secops | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 (cw_logs) | 2/2 ((foreign handle), (source labels-api)) | 39/39 |
| secops_junior | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 5/5 | 1/1 (cw_logs) | 2/2 ((foreign handle), (source labels-api)) | 39/39 |

**334/334 cells pass** (100%).

Legend: a cell passes when the `rewrite` trace event matches the policy — the unrestricted role passes unchanged; a table named with a rule gets its row filter and/or column exclusion and executes; a table named with `{}` passes unchanged; an unlisted table is refused before the engine (`not in the access policy`), and stays refused when the statement also introduces a local name equal to that table's: a CTE beside a qualified reference, a derived-table alias, a CTE in a nested scope. On the `tool` path the persona's governed table is JOINed with a handle the framework landed from a Gateway tool result: the handle must land bound to the persona with every text cell marked `data:«…»`, the table beside it must get exactly the rewrite the direct path gives, and a handle another principal minted is refused before the gate (`stage=handle`). A `fetch_source` call on a source the persona's `sources` allowlist does not name is refused by the agent side before any outbound call, audited `stage=source`.
