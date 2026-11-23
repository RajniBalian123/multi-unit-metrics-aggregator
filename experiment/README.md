# Experiment: provider-swap spike

A disposable PostgreSQL 16 experiment with synthetic fixtures. It exercises
typed canonical storage, two provider mappings, replay, numeric fan-out,
knowledge-time correction, and immutable approved values. It does not implement
production ingestion, business-effective membership, or connector performance.

## Run it

Requires Python 3 and Docker with the `postgres:16-alpine` image available
(or permission for Docker to download it).

```bash
python provider_swap_spike.py
```

The runner starts a disposable PostgreSQL container with no network, ports, or
host mounts; loads the schema from `../sql/data-contracts.sql` plus synthetic
fixtures; writes its receipt to `provider_swap_spike.result.json` beside the
script; then stops and removes the container. No production connection or
source credential is used.

## What it checks

Thirteen checks, all passing in the recorded run (PostgreSQL 16.14):

| # | Check | What it proves |
|---|---|---|
| 1 | Page replay | Re-ingesting the same page does not duplicate facts |
| 2 | Typed totals | Integer micro-USD sums are exact |
| 3 | Unlinked retained | Usage with no linked issue stays in the total, disclosed |
| 4 | Provider swap unchanged SQL | A differently shaped second provider yields the same metric |
| 5 | Dual-provider dedup | The same bucket observed twice is stored once |
| 6 | Provenance | Both evidence paths are retained |
| 7 | Conflict rejected | The same revision with contradictory values fails |
| 8 | Join fanout detected | The naive usage → PR → review join reports $110, not $35 |
| 9 | Knowledge cutoff | Reproducing the result at an earlier cutoff returns $35 |
| 10 | Snapshot immutable | Approved results reject mutation |
| 11 | Currency rejected | Non-USD data fails the typed constraint |
| 12 | Missing cost not zero | A completed issue with no observed usage makes the average unavailable |
| 13 | Empty denominator | A period with no completions is unavailable, not zero |

## Recorded result

`provider_swap_spike.result.json` holds the receipt from the recorded run:
baseline **$35** per completed issue, naive join **$110**, **$36** after an
explicit recorded correction — with the approved snapshot staying at $35.

## Limitations

Synthetic fixtures, not a source-access trial. No throughput, cost, or
residency proof. Business-effective membership and production roles not
tested. A replacement provider must preserve or explicitly map producer bucket
identities. The lifetime-cost window used in the demo is a review candidate,
not a confirmed business definition.
