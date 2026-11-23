-- Data architecture REVIEW CANDIDATE, 2026-11-23; not an app migration.
-- PostgreSQL 16. Typed tables for the first token/issue slice, not a universal
-- JSONB fact table. Human permission and source-authority checks precede writes.
-- Knowledge-time reproduction is demonstrated here; full business-effective
-- project/client membership is an explicit later schema slice, not implied.
CREATE SCHEMA ingest;
CREATE SCHEMA canonical;
CREATE SCHEMA metric;

CREATE TABLE ingest.source_instance (
  id text PRIMARY KEY,
  provider text NOT NULL,
  workspace_native_id text NOT NULL,
  connector_version text NOT NULL,
  enabled boolean NOT NULL DEFAULT true,
  UNIQUE (provider, workspace_native_id)
);

CREATE TABLE ingest.batch (
  id text PRIMARY KEY,
  source_instance_id text NOT NULL REFERENCES ingest.source_instance,
  stream text NOT NULL,
  idempotency_key text NOT NULL,
  received_at timestamptz NOT NULL,
  status text NOT NULL CHECK (status IN ('landed','normalized','quarantined')),
  cursor_before jsonb,
  cursor_after jsonb,
  raw_uri text NOT NULL,
  raw_sha256 text NOT NULL,
  UNIQUE (source_instance_id, stream, idempotency_key)
);

CREATE TABLE ingest.record_version (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  batch_id text NOT NULL REFERENCES ingest.batch,
  source_instance_id text NOT NULL REFERENCES ingest.source_instance,
  stream text NOT NULL,
  native_id text NOT NULL,
  native_revision text NOT NULL,
  source_updated_at timestamptz,
  observed_at timestamptz NOT NULL,
  deleted boolean NOT NULL DEFAULT false,
  payload jsonb NOT NULL,
  UNIQUE (source_instance_id, stream, native_id, native_revision)
);

CREATE TABLE canonical.project (
  id text PRIMARY KEY,
  owner_unit text NOT NULL,
  name text NOT NULL
);
CREATE TABLE canonical.issue (
  id text PRIMARY KEY
);
CREATE TABLE canonical.issue_alias (
  source_instance_id text NOT NULL REFERENCES ingest.source_instance,
  issue_key text NOT NULL,
  issue_id text NOT NULL REFERENCES canonical.issue,
  PRIMARY KEY (source_instance_id, issue_key)
);
CREATE TABLE canonical.issue_version (
  issue_id text NOT NULL REFERENCES canonical.issue,
  revision integer NOT NULL CHECK (revision > 0),
  project_id text NOT NULL REFERENCES canonical.project,
  completed_at timestamptz,
  recorded_at timestamptz NOT NULL,
  is_deleted boolean NOT NULL DEFAULT false,
  raw_record_id bigint NOT NULL REFERENCES ingest.record_version,
  PRIMARY KEY (issue_id, revision)
);
CREATE INDEX issue_knowledge_idx ON canonical.issue_version (issue_id, recorded_at DESC);

CREATE TABLE canonical.token_usage_version (
  usage_id text NOT NULL, -- producer bucket ID, not the analytics vendor's ID
  revision integer NOT NULL CHECK (revision > 0),
  occurred_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL,
  issue_id text REFERENCES canonical.issue,
  cost_micros bigint CHECK (cost_micros >= 0), -- USD * 1,000,000, exact arithmetic
  currency text NOT NULL CHECK (currency = 'USD'),
  cost_basis text NOT NULL CHECK (cost_basis = 'api_equivalent'),
  unpriced_calls integer NOT NULL DEFAULT 0 CHECK (unpriced_calls >= 0),
  normalizer_version text NOT NULL,
  raw_record_id bigint NOT NULL REFERENCES ingest.record_version,
  PRIMARY KEY (usage_id, revision)
);
CREATE INDEX token_knowledge_idx ON canonical.token_usage_version (usage_id, recorded_at DESC);
CREATE INDEX token_period_idx ON canonical.token_usage_version (occurred_at);

CREATE TABLE canonical.token_evidence (
  usage_id text NOT NULL,
  revision integer NOT NULL,
  raw_record_id bigint NOT NULL REFERENCES ingest.record_version,
  recorded_at timestamptz NOT NULL,
  PRIMARY KEY (usage_id, revision, raw_record_id),
  FOREIGN KEY (usage_id, revision) REFERENCES canonical.token_usage_version
);

-- One-to-many provider data stays in its own typed table. It must not multiply
-- token cost when an issue has several PRs/reviews.
CREATE TABLE canonical.pull_request (
  id text PRIMARY KEY,
  issue_id text NOT NULL REFERENCES canonical.issue
);
CREATE TABLE canonical.review (
  id text PRIMARY KEY,
  pr_id text NOT NULL REFERENCES canonical.pull_request
);

CREATE TABLE metric.run (
  id text PRIMARY KEY,
  definition_id text NOT NULL,
  definition_version integer NOT NULL,
  transform_version text NOT NULL,
  period_start timestamptz NOT NULL,
  period_end timestamptz NOT NULL,
  knowledge_cutoff timestamptz NOT NULL,
  unit_scope text[] NOT NULL,
  input_manifest_uri text NOT NULL,
  input_manifest_sha256 text NOT NULL,
  CHECK (period_end > period_start)
);
CREATE TABLE metric.result (
  run_id text PRIMARY KEY REFERENCES metric.run,
  value numeric,
  numerator numeric,
  denominator bigint,
  quality text NOT NULL CHECK (quality IN ('complete','partial','unavailable')),
  coverage jsonb NOT NULL, -- small metadata, not underlying business records
  caveats text[] NOT NULL
);
CREATE TABLE metric.report_snapshot (
  id text PRIMARY KEY,
  unit_id text NOT NULL,
  period_start timestamptz NOT NULL,
  version integer NOT NULL,
  approved_by text NOT NULL,
  approved_at timestamptz NOT NULL,
  supersedes_id text REFERENCES metric.report_snapshot,
  UNIQUE (unit_id, period_start, version)
);
CREATE TABLE metric.snapshot_member (
  snapshot_id text NOT NULL REFERENCES metric.report_snapshot,
  run_id text NOT NULL REFERENCES metric.result,
  PRIMARY KEY (snapshot_id, run_id)
);

CREATE FUNCTION metric.reject_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'Append-only reporting evidence: create a new version';
END $$;
CREATE TRIGGER immutable_token BEFORE UPDATE OR DELETE ON canonical.token_usage_version
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();
CREATE TRIGGER immutable_issue BEFORE UPDATE OR DELETE ON canonical.issue_version
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();
CREATE TRIGGER immutable_run BEFORE UPDATE OR DELETE ON metric.run
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();
CREATE TRIGGER immutable_result BEFORE UPDATE OR DELETE ON metric.result
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();
CREATE TRIGGER immutable_snapshot BEFORE UPDATE OR DELETE ON metric.report_snapshot
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();
CREATE TRIGGER immutable_member BEFORE UPDATE OR DELETE ON metric.snapshot_member
FOR EACH ROW EXECUTE FUNCTION metric.reject_mutation();

-- Provider-independent metric. Candidate E7 meaning for review:
-- all priced usage up to an issue's latest completion, for issues completed in
-- the requested period. Missing cost evidence makes the scalar unavailable.
-- A final definition also needs explicit reopened-issue and allocation policy.
CREATE FUNCTION metric.completed_issue_token_cost(
  p_start timestamptz, p_end timestamptz, p_cutoff timestamptz
) RETURNS TABLE (
  completed_issues bigint, covered_issues bigint,
  cost_micros numeric, value_usd numeric, quality text
) LANGUAGE sql STABLE AS $$
WITH latest_issues AS (
  SELECT DISTINCT ON (issue_id) * FROM canonical.issue_version
  WHERE recorded_at <= p_cutoff
  ORDER BY issue_id, recorded_at DESC, revision DESC
), completed AS (
  SELECT * FROM latest_issues
  WHERE completed_at >= p_start AND completed_at < p_end AND NOT is_deleted
), latest_usage AS (
  SELECT DISTINCT ON (usage_id) * FROM canonical.token_usage_version
  WHERE recorded_at <= p_cutoff
  ORDER BY usage_id, recorded_at DESC, revision DESC
), per_issue AS (
  SELECT c.issue_id,
    count(u.usage_id) AS usage_rows,
    count(u.usage_id) FILTER (WHERE u.cost_micros IS NULL OR u.unpriced_calls > 0) AS bad_rows,
    sum(u.cost_micros) AS cost
  FROM completed c LEFT JOIN latest_usage u
    ON u.issue_id = c.issue_id AND u.occurred_at <= c.completed_at
  GROUP BY c.issue_id
), totals AS (
  SELECT count(*) AS total,
    count(*) FILTER (WHERE usage_rows > 0 AND bad_rows = 0) AS covered,
    sum(cost) AS cost
  FROM per_issue
)
SELECT total, covered, cost,
  CASE WHEN total > 0 AND total = covered THEN cost / 1000000.0 / total ELSE NULL END,
  CASE WHEN total = 0 THEN 'unavailable'
       WHEN total <> covered THEN 'partial' ELSE 'complete' END
FROM totals;
$$;
