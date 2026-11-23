# Design: trustworthy cross-business-unit metrics

Status: proposed technical design, with a tested database slice. It does not
claim that source access, production capacity, or a managed connector has been
validated.

## 1. What we are proposing, and why

Keep operational systems authoritative. Bring their records into a separate
reporting path, preserve what was received, translate each provider's records
into typed business entities, then calculate metrics with reviewed SQL. The
reporting layer serves the resulting numbers with coverage, lineage, access
checks, and approval history.

The recommended reference path:

```text
Telemetry native batch export ──> dedicated object-storage landing
                                     │ completed manifest + files
                                     ▼
Issue tracker / code hosting ──> extraction ──> provider landing records
                    managed OR       │ versioned observations, no KPI logic
                    custom           ▼
                               typed canonical tables
                               usage / issue / project / PR / review
                                     │ reviewed SQL, version + input manifest
                                     ▼
                               metric run + result
                                     │ authorized read API
                                     ▼
                               provisional report → approved snapshot
```

For the issue tracker and code hosting, compare managed extractors (Airbyte
Cloud, Fivetran) against custom adapters before selecting. That is a bounded
choice inside the extraction box; it does not change the business model or the
metric definitions. Native batch export is the starting proposal for telemetry,
because its supported bulk path is more suitable than repeated analytics API
queries. Paid extraction is a serious option, not a fallback dismissed because
we could write API calls ourselves.

Start the typed reporting layer in PostgreSQL. Use separate `ingest`,
`canonical`, and `metric` schemas and separate loader/application roles. Reuse
an existing PostgreSQL instance only after a capacity and isolation check; a
separate database on that instance does not isolate CPU, memory, or I/O. Move
the reporting workload to a dedicated instance if it affects application
latency. A warehouse becomes a candidate when measured history, scans, or
concurrency justify it.

**What changed from an earlier draft:** a universal JSONB fact store and a new
recipe compiler are no longer the proposed first implementation. JSONB is
useful for provider payloads and small metadata; typed tables and versioned SQL
make the first calculations explicit and testable.

## 2. How records actually get here

### 2.1 Telemetry: managed export, then a small loader

1. An authorized operator configures a batch export to a dedicated
   object-storage container, with a restricted destination credential stored
   through the deployment's secret mechanism.
2. Proposed cadence: **hourly export**, JSON Lines initially, with the
   supported manifest output enabled. Backfill a separately agreed historical
   range before marking the feed complete.
3. A loader checks for completed export manifests every five minutes. It
   verifies that all referenced files exist, records object identity/ETag plus
   a content checksum, and creates an idempotent batch ledger entry.
   Incomplete exports stay pending; they are not published as complete input.
4. Stream the files into provider landing records, validate the relevant usage
   shape, and preserve event UUID, source properties, and export identity.
   Deduplicate by source identity and logical event identity; a repeated
   export or backfill is not new usage.
5. Normalize accepted records into typed token usage. Unknown issue links stay
   visible as unmatched; malformed rows enter quarantine with an error code
   and source reference. A run with rejected relevant rows is partial and
   cannot silently become complete.

Batch windows follow **ingestion time**, so do not advance a cursor using only
the event timestamp and lose late uploads. Hourly exports can start up to 15
minutes after their scheduled boundary.

**Alternative:** native export directly to a restricted PostgreSQL landing
schema. This removes the file loader but requires export-to-database
connectivity and landing-table privileges. It must never write canonical or
report tables. Prefer object storage when replayable files, isolation, or
independent retention matter more than one fewer component.

### 2.2 Issue tracker: initial inventory, incremental changes, reconciliation

**Custom path:** install an app on explicitly allowed repositories, with read
access for PRs, reviews, workflow runs, and deployment evidence. Mint
short-lived tokens; keep the private key in the existing secret system.

Initial load enumerates selected repositories and the agreed historical PRs,
reviews, workflow runs, and releases. Use endpoint pagination, typically up to
100 records per page. Persist each page before advancing its cursor. PR reviews
are a separate stream; a PR record alone is insufficient for first-review
metrics.

Webhooks accelerate updates. Verify the signature over the raw body,
deduplicate the delivery ID, and persist the authenticated inbox record before
acknowledging. An hourly overlapping reconciliation catches missed deliveries;
a nightly inventory checks access and stream completeness. A repository that
becomes inaccessible is **unavailable**, not an instruction to delete its
history.

**Managed path:** configure the qualified connector for these exact streams
with initially hourly syncs. The vendor owns pagination, authentication
refresh, and ordinary retries. The reporting layer still captures
observations, history, and reconciliation evidence; a vendor's current-state
tables do not automatically preserve every prior value or deletion.

### 2.3 Scheduling, checkpoints, and failure semantics

A custom implementation needs a small scheduler plus a durable worker, not
unrelated cron scripts with local state. A timer inserts due jobs with a unique
`(job_name, source_instance, scheduled_slot)` key. A worker claims a lease,
performs bounded work, and persists progress. Missed routine slots collapse
into a latest catch-up job; historical backfills are explicit range jobs. Apply
rate-limit retry headers and bounded exponential backoff with jitter;
exhausted or non-retryable failures go to an operator queue.

For an API page, the transaction inserts its batch and records and the next
committed cursor together. Do not advance the cursor before records are
durable. Replaying a page must be harmless. Use a stable ordering and overlap
window; a timestamp without a tie breaker can skip records sharing that
timestamp.

Normalization runs after landing, using a separate checkpoint. It commits
accepted canonical versions and a batch outcome together. A malformed row is
either quarantined with explicit partial coverage, or blocks an atomic batch
when its relationships cannot be resolved safely. It never advances a
completeness watermark over a known gap. Metric runs read a consistent database
snapshot and an explicit accepted-input manifest. They do not read half a
staged vendor sync.

## 3. Storage: JSONB at the boundary, typed facts inside

The runnable proposal is `sql/data-contracts.sql`. It is a database design
slice, not a production migration or full schema.

| Layer / grain | Stored fields and purpose | Write owner |
|---|---|---|
| Object-storage raw export, one object/version | Original files, manifest, checksum, connector/source version, retrieval time. Replay and source evidence. | Exporter; restricted landing loader reads. |
| `ingest.source_instance`, one configured account | Provider type, workspace/account ID, connector version; credentials are secret references in deployment configuration, never payloads. | Configuration owner. |
| `ingest.batch`, one durable page/export | Idempotency key, status, raw URI/hash, receive time, provider-specific cursor JSONB. | Loader. |
| `ingest.record_version`, one observed source record revision | Native ID/revision, observed/source-updated times, tombstone flag, original JSONB payload. Unique source/stream/ID/revision. | Loader, append observations. |
| `canonical.issue_version`, one issue version | Stable internal issue ID, typed project FK, completion timestamp, deletion state, recorded time, raw-record FK. | Normalizer. |
| `canonical.token_usage_version`, one producer usage bucket/revision | Producer bucket ID, event/recorded times, issue FK, integer USD micro-cost, cost basis, unpriced-call count, transform version, raw-record FK. | Normalizer. |
| PR and review tables, one PR / one review | Explicit one-to-many relationships, not arrays hidden in a universal facts column. | Normalizer. |
| `metric.run` / `metric.result`, one definition/window/cutoff | Definition and transform versions, input manifest, numerator, denominator, decimal value, quality, coverage. | Deterministic calculator. |
| Snapshot and membership, one approved report version | Approver/time, exact result IDs, superseded snapshot link. | Authorized approval action. |

Two raw records can have different vendor IDs and JSON shapes but refer to the
same usage bucket, revision, micro-cost, and issue. The canonical fact is
stored once; both source observations are evidence. SQL queries typed columns
and foreign keys, not provider property paths. Monetary calculations use
integer micro-USD or exact `numeric`, never binary floating point.

A provider revision should use a reliable source revision/update token where
available. Otherwise combine the native ID with a canonicalized payload hash
and retain the observation time. A missing record in a partial page is never a
tombstone. Only an explicit deletion or a completed, correctly scoped
reconciliation can establish removal.

**History limitation:** the slice demonstrates knowledge time — what was
recorded at a cutoff. Dated membership (which unit owned a project when) also
needs effective-from/to and recorded-at history before historical cross-unit
reporting. Do not mutate a project's current owner and claim old reports
remain reproducible.

**Retention proposal:** retain first-slice raw data through the qualification
and review period, then agree a source-specific policy before production.
Approved snapshots and their sufficient reconstruction evidence must outlive
the reporting retention requirement; retaining only the scalar is insufficient
for audit.

## 4. Replacing providers without rewriting reporting

Separate three interfaces:

1. **Extraction:** source instance + stream + cursor → native records,
   provenance, observed time, next cursor. A vendor connector or custom
   service can implement it.
2. **Normalization:** native records + versioned mapping rules → typed
   business changes, unresolved references, or quarantine reasons. No report
   wording and no KPI arithmetic here.
3. **Calculation:** canonical tables + definition version + period + cutoff +
   authorized unit scope → numeric result, coverage, input manifest. No
   source-system field names here.

For a telemetry-provider replacement, keep the producer bucket UUID in the new
transport. Shadow-ingest a representative overlap, compare bucket identities,
totals, missing records, and late arrivals, then switch the authoritative feed
at an explicit boundary. Duplicate observations do not duplicate the canonical
bucket. If the new provider omits that UUID, build and validate an explicit
identity mapping or use a non-overlapping cutover with a disclosed
discontinuity; fuzzy matching on cost/time is not safe deduplication.
Conflicting claims for the same bucket/revision are quarantined rather than
last-write-wins.

The same pattern applies to switching CRM providers: each maps accounts,
contacts, and opportunities into a stable canonical customer/opportunity model
with a source-ID bridge. A migration needs an approved crosswalk for IDs and
business meanings — stage, closed-won date, amount/currency, owner, deletion.
Mapping a stage field to a similarly named field does not establish semantic
equivalence.

This makes changes local and reviewable. It does not make arbitrary provider
swaps automatic: authentication, data availability, history, and semantic
equivalence still require engineering work.

## 5. What "calculate the numbers" actually means

Every metric needs a reviewed definition with its grain, population,
inclusion/exclusion rules, time basis, timezone, units, coverage requirements,
and owner. Then implement that definition as a deterministic SQL transform
with test fixtures.

### Example A: period token cost

Take the latest accepted revision of each unique producer bucket **as known at
the run cutoff**. Include occurrence timestamps in
`[period_start, period_end)`. Sum exact micro-USD values; divide by 1,000,000
for display. Keep unlinked usage in the unit's total but disclose the
unallocated amount. Flag unpriced calls and missing feed coverage. Never sum
every historical revision or both sides of a provider migration.

### Example B: token cost per completed issue — definition candidate

Select issues whose latest known completion falls in the period. For each
issue, collect all accepted linked usage through that completion, even when
usage began before the period. Sum per issue first, then divide the cohort
total by the completed-issue count. This is **cohort delivery cost**, not "this
month's token cost divided by this month's completions" — the latter mixes
unfinished work into the numerator. The SQL function in
`sql/data-contracts.sql` implements the candidate rule exactly.

Before adopting it, decide whether to use latest completion or completion
transitions for reopened issues, how to allocate usage linked to multiple
issues, and whether a verified no-AI-use issue is a true zero. An issue with
no observed usage is initially **unknown**, because absence of telemetry is not
proof of zero. The experiment returns coverage and withholds the average when
a completed issue lacks evidence.

### Why joins matter

Synthetic input has two completed issues. Issue 1 has $30 of usage, issue 2
has $40; another $5 is unlinked. Period cost is $75; linked cohort cost is
$70 and the average is **$35**. Issue 1 also has three PRs with two reviews
each. A naive usage → PR → review join multiplies its cost six times and
reports **$110** per issue even with `COUNT(DISTINCT issue_id)`.
Pre-aggregate at the intended grain before joining. This is a correctness
issue, not a formatting detail.

### Recalculation and approval

A late record or approved correction adds a new observation/fact revision.
Recalculate affected provisional periods. An approved monthly report keeps its
original run IDs and values; a restatement is a new approved version with a
reason and a link to the old report. Pin SQL/definition versions and input
membership, not only the latest formula.

Use reviewed SQL files first. dbt is a credible way to organize dependencies,
tests, and documentation once the deployment/model count warrants it; it does
not decide business semantics. A custom recipe language would need a type
system, join-grain checks, compiler versioning, and debugging tools — significant
product work without demonstrated first-release value.

## 6. Serious alternatives and selection gates

| Choice | Why consider it | Cost / disadvantage | Recommendation |
|---|---|---|---|
| Custom adapters + native export | Full control; fits existing queue patterns; no external managed-ELT processor. | Own pagination, API changes, retries, deletes, history, on-call. | Baseline to estimate against paid trials; choose only if retained ownership and missing vendor capabilities justify it. |
| Airbyte Cloud + native export | Managed extraction, PostgreSQL destination, later SaaS catalog. | Region acceptance; stream/history limitations; still own canonical logic. | Trial selected streams; reject if history/completeness or processing geography fails. |
| Fivetran + native export initially | Managed extraction/support; PostgreSQL destination; regional processing options. | Usage-based cost can scale with token events and updates; exact connector coverage/region exceptions need qualification. | Trial; test its newer batch-export path separately before replacing native export. |
| Azure Data Factory + Blob + Azure PostgreSQL | Azure orchestration, managed file copy, identity/monitoring integration. | API logic remains largely custom; orchestration purchase is not equivalent to SaaS connector maintenance. | Prefer when Azure orchestration/control is the priority and custom extractors have an owner. |
| Existing PG instance, separate schemas/roles | Least new infrastructure; SQL integration already familiar. | Shared resource contention; source/vendor network access; restore/retention coupling. | First capacity experiment, not an unconditional production commitment. |
| Dedicated analytics PG | Workload/credential isolation while keeping the same SQL model. | Another instance, backup/patching, serving connection path. | Preferred escape when shared-instance tests fail or network boundaries demand it. |
| Warehouse + transformations | Columnar scans, long history, concurrency, broader BI ecosystem. | New serving integration, compute/storage cost, operational surface. | Reconsider on measured scan/retention/concurrency requirements; do not adopt solely because extraction is paid. |

**Cost model:** measure exported events/month, source inserts/updates/deletes,
payload GB/day, retained raw GB, canonical/index size, transform runtime, API
calls, and operator hours. Compare `export + connector + Blob + database/compute
+ monitoring + retained engineering/on-call`, including backfills and re-syncs.
Different vendors meter differently; starting prices are not comparable total
costs. A one-week representative trial and source history sample are
prerequisites to an estimate.

## 7. Delivery plan: prove the data path before expanding reporting

| Phase | Work / effort | Depends on | Acceptance / decision |
|---|---|---|---|
| 0. Qualify source semantics and access | 2–3 engineer-days | Source administrators, metric owner | Sample usage/cost/issue fields; initial history window; production mapping; acceptable freshness and data-processing regions. Owner agrees the two example definitions. |
| 1. Compare extraction paths | 3–5 engineer-days plus 7 live calendar days | Trial authorization/accounts, read access, isolated landing destination | Native export reconciles late/replayed events and >1,000-event days. Selected vendor streams checked against source evidence, deletes/reopens/failures included; measured cost units. Choose an extractor with a written reason. |
| 2. Implement first typed path | 5–8 engineer-days | Chosen extractor; security/network review | Land telemetry + issues, typed usage/issues, checkpoints/quarantine, mappings, reviewed SQL, input manifest, provisional authorized API. Replay and failure injection preserve counts; missing evidence stays visible. |
| 3. Production gates and expansion | 3–5 engineer-days, then reassess | Roles, owners, representative workload | Shared-DB isolation/load check; secret rotation; denied-user tests; restore/replay drill; alerts/runbook; add PR/review streams with grain tests. Re-estimate the remaining release from measured work. |

The first useful data release is **two sources and two explained numbers**,
with a trace from each scalar to its source records. It does not claim two
business units are complete: the cross-unit walkthrough and full reporting
experience remain subsequent deliverables.

**Freshness needs a realistic decision.** Distinguish source delay, extraction
delay, and calculation delay. Telemetry sends completed hourly buckets after a
grace window, and an offline laptop may be much later. An hourly export adds
its own wait. A promise of all real usage visible within one hour is not
supported by that path. The UI should show the observed source coverage and
last successful processing time separately.
