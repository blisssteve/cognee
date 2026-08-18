# Pass-2 cached near-match entity deduplication — findings

Date: 2026-08-17 UTC
Dataset: `main_dataset`
Dataset UUID: `c56b7913-dc61-5364-8efb-5a0298e47582`
Status: **Dry run completed; no apply approved or performed. Parked for later review.**

## Code change

Commit `5b3c7f85a` adds an upstream-close `reuse_cached_embeddings` option to `consolidate_entities` and a batched PGVector `retrieve_vectors()` method.

Behavior:

1. Read existing name vectors from `Entity_name` by entity UUID.
2. Embed only names missing from the vector collection.
3. Restore vectors in entity-order for the stock clustering implementation.
4. Keep `reuse_cached_embeddings=False` as the conservative default.

Verification: 33 focused unit tests passed.

## Dry-run invocation posture

- Official `consolidate_entities_pipeline`
- `dataset=UUID("c56b7913-dc61-5364-8efb-5a0298e47582")`; never pass a string UUID
- Acting principal: `MyAgent-002@cognee.agent`
- `similarity_threshold=0.95`
- `name_match=True`
- `allow_cross_type=False`
- `reuse_cached_embeddings=True`
- `dry_run=True`
- FalkorDB `GRAPH.CONFIG TIMEOUT` temporarily raised to `1800000`, then restored to `60000`
- Cognee memory cap temporarily raised from 16 GiB to 24 GiB after live memory approached the 16 GiB ceiling; restored to 16 GiB afterward
- Cognee API was not deliberately stopped

## Measured results

- Entities considered: 65,994
- Cached name vectors reused: 57,833
- Missing names embedded: 8,161
- Candidate duplicate clusters: 2,003
- Candidate duplicates: 2,558
- Candidate edges to repoint: 7,136
- Runtime: approximately 53 minutes
- Dry-run process peak RSS: approximately 12.1 GiB
- Mutations: zero, confirmed in logs

## Risk findings

A first-pass digit/identifier mismatch heuristic classified:

- 1,752 clusters / 2,112 duplicates as not containing differing digit sets
- 251 clusters / 446 duplicates as digit-sensitive or identifier-sensitive

The 1,752 group is **not an approved safe list**. It only passed the digit heuristic; semantically incorrect non-numeric matches can remain.

Representative unsafe candidates found at threshold 0.95:

- DDR4 vs DDR5
- invoice 188966 vs invoice 188969
- `/v1/prescription` vs `/v2/prescription`
- report revisions v10/v14/v18
- different dates and timestamps
- different model sizes
- different source-code line ranges
- `.json` vs `.md` artifacts

Conclusion: use embedding similarity at 0.95 for candidate discovery, not destructive merge authorization.

## Recommended future policy

Before any apply, classify every cluster fail-closed:

1. `AUTO_APPROVE`: meaning-preserving mechanical variants only (case, punctuation, separators, singular/plural, exact basename/path-prefix variants), with all identity-bearing numbers, versions, dates, extensions, ports, endpoints, IDs, negation/status words preserved.
2. `REVIEW`: plausible semantic aliases requiring compatible type and graph-neighborhood evidence, preferably at threshold 0.97–0.98.
3. `REJECT`: differing versions, dates, invoice/task/session/PR IDs, endpoints, hardware generations, model sizes, file revisions/extensions, ports/hosts, or contradictory state terms.

Run another zero-mutation filtered dry run, sample `AUTO_APPROVE`, create a fresh backup, and apply only that tier. Do not apply the existing 0.95 plan wholesale.

## Operational observation

During post-run FalkorDB background persistence, PING and Cognee recall temporarily queued and both containers appeared unhealthy. The RDB save completed successfully and FalkorDB recovered without restart. Final verification:

- FalkorDB PING: PONG
- FalkorDB health: healthy
- `GRAPH.CONFIG TIMEOUT`: 60000
- Cognee `/health`: HTTP 200
- UUID-scoped CHUNKS search: HTTP 200 in approximately 7 seconds
- Cognee memory cap: restored to 16 GiB

Treat this as a measured post-BGSAVE stall. Verify sustained unresponsiveness and successful persistence before deciding whether a restart is necessary.

## Artifacts

- Risk classification: `data/pass2_risk_analysis_20260817.json`
- This record: `data/pass2_cached_near_match_dedup_findings_20260817.md`
- Implementation commit: `5b3c7f85a`
- Exact-name pass implementation commit: `2914fd377`
- Pre-exact-apply backup: `backups/dedup_apply_20260817T121326Z/`
