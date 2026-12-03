# Multi-Unit Metrics Aggregator

Trustworthy cross-business-unit reporting: one place where leadership can read a
number and trace it back to the source records that produced it — with coverage,
lineage, access checks, and approval history attached.

This is a personal demo project. It rebuilds, from scratch and with synthetic
data, the data-architecture pattern behind a leadership reporting system:
operational systems stay authoritative, their records flow into a separate
reporting path, typed canonical tables replace a universal JSONB fact store, and
metrics are calculated by reviewed SQL with versioned definitions and an
explicit input manifest.

## The problem

Every business unit reports its own numbers, in its own shape, from its own
system. Leadership wants one combined view — but a number without provenance is
just a claim. The questions this design answers:

- Where did this number come from, exactly?
- Which records went into it, and which were left out?
- Can we reproduce it at a past cutoff, after a correction?
- What happens when a source system is replaced?

## How it works

```
Source systems (telemetry, issues, code, docs)
  -> extraction (batch export, webhooks, reconciliation)
  -> provider landing records (versioned observations, no KPI logic)
  -> typed canonical tables (usage / issue / project / PR / review)
  -> reviewed SQL, version + input manifest
  -> metric run + result
  -> authorized read API
  -> provisional report -> approved snapshot
```

Three boundaries keep the system honest:

1. **Extraction** — source instance + stream + cursor → native records with
   provenance and observed time. A vendor connector or a custom adapter can
   implement it; neither claims coverage just because an HTTP request succeeded.
2. **Normalization** — native records + versioned mapping rules → typed
   business changes, unresolved references, or quarantine reasons. No report
   wording and no KPI arithmetic here.
3. **Calculation** — canonical tables + definition version + period + cutoff +
   authorized unit scope → numeric result, coverage, and input manifest. No
   source-system field names here.

## What this proves

- **Typed facts, not a JSONB swamp.** Provider payloads stay in landing
  records as JSONB; the reporting layer is typed tables with foreign keys, so
  SQL queries columns and relationships, not provider property paths.
- **Provider swaps don't rewrite reporting.** Two differently shaped providers
  produce the same metric result, because both map to the same canonical grain
  (a producer bucket ID) and the metric SQL never sees provider fields.
- **Replay is harmless.** Idempotency keys and stable identities mean a
  re-delivered page or a repeated export is not new usage.
- **Knowledge time, not just event time.** Every fact carries when it was
  recorded, so a metric can be reproduced as known at a past cutoff — and an
  approved snapshot never changes when a correction arrives later. Corrections
  are new revisions; restatements are new approved versions.
- **Missing evidence is not zero.** An issue with no observed usage is
  `unknown`, and the metric reports partial coverage and withholds the average
  instead of inventing one.
- **Join grain is a correctness issue.** A naive usage → PR → review join
  multiplies cost by the fan-out. Pre-aggregate at the intended grain before
  joining — the experiment demonstrates the wrong answer ($110) against the
  right one ($35).

## The experiment

`experiment/` runs the whole mechanism against a disposable PostgreSQL 16
container with synthetic fixtures — no source credentials, no production data.
Thirteen checks pass, including replay, typed totals, provider-swap identity,
conflict rejection, knowledge-time cutoff, snapshot immutability, and
missing-cost-is-not-zero. See `experiment/README.md`.

Recorded run (PostgreSQL 16.14): baseline **$35** per completed issue, naive
join **$110**, **$36** after an explicit recorded correction — with the approved
snapshot staying at $35.

## Trust score: worked example

A metric result already carries `quality` (`complete` / `partial` / `unavailable`) and a `coverage` record in `metric.result`. A trust score turns those into one number a reader can compare across runs — it never replaces them. The rule below is a definition candidate, in the same sense as Example B in `docs/design.md`: the weights are a proposal, the inputs are all fields the schema already records.

**Score = freshness (40) + input integrity (40) + sign-off (20), out of 100.**

| Component | What it measures | Points |
|---|---|---|
| Freshness | Age of the last successful processing at run time, against the hourly export cadence (design §7: hourly export, loader checks every 5 minutes; all usage visible within one hour is not promised) | ≤ 60 min: 40; 61–120 min: 25; 121–240 min: 10; over 240 min: 0 |
| Input integrity | Share of landed rows accepted into canonical tables; quarantined rows are disclosed, not hidden | Accepted share × 40 |
| Sign-off | Where the result sits on the provisional → approved path (`metric.report_snapshot`) | Approved snapshot: 20; reviewed but not yet approved: 10; unreviewed provisional: 0 |

**Worked example — the recorded $35 run.** Two completed issues, $70 linked cohort cost, $5 unlinked usage disclosed in the total.

- **Freshness:** the run started at 09:05; the last successful telemetry processing finished at 08:40, 25 minutes earlier — inside the hourly cadence. **40 / 40.**
- **Input integrity:** the run's input manifest lists 1,240 landed rows, of which 18 were quarantined as malformed (each with an error code and source reference) and 1,222 accepted. Accepted share is 1,222 / 1,240 = 98.5%, so 0.985 × 40 = 39.4 → **39 / 40.** The 18 quarantined rows stay listed in the coverage record; the score quantifies them instead of hiding them.
- **Sign-off:** the result is provisional — reviewed by the metric owner but not yet approved as a snapshot. **10 / 20.**

**Total: 40 + 39 + 10 = 89 / 100 — High.** Publishable with the disclosed caveats: provisional status and 18 quarantined rows. Once the snapshot is approved, the same run scores 99 / 100 — and because approved snapshots are immutable, that score is frozen with the run, never recomputed later.

**Bands:** 85–100 High (publish with the disclosed caveats); 60–84 Medium (use with the caveats attached, fix the weakest component before the next run); below 60 Low (do not publish; fix the inputs first).

**Two guardrails.** First, the score never overrides `quality`: if a completed issue has no observed usage, the metric is `unavailable` and no number — and no score — is published at all (experiment check 12). Second, a high score does not excuse a stale definition: the definition and transform versions are pinned in the run record, and a score computed under an old definition version is not comparable to one under a new one.

## Layout

- `sql/data-contracts.sql` — the typed schema: `ingest`, `canonical`, and
  `metric` schemas, append-only triggers, and the metric function.
- `docs/design.md` — the full design: ingestion per source, storage layers,
  provider replacement, metric definitions, alternatives and selection gates,
  delivery plan.
- `experiment/` — the runnable slice and its recorded receipt.

## What production adds

Real source access and entitlements, a scheduler plus durable worker, secret
rotation, capacity and isolation checks on the reporting database, row-level
access enforcement with negative tests, and effective-dated membership history
for historical cross-unit reporting. None of those are claimed here.
