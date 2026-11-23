"""Disposable PostgreSQL 16 experiment; synthetic fixtures, no source credentials.

Exercises typed canonical storage, two provider mappings, replay, numeric fanout,
knowledge-time correction and immutable approved values. It does not implement
production ingestion, business-effective membership or connector performance.
"""
from pathlib import Path
import json
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent


def command(args, **kwargs):
    result = subprocess.run(args, capture_output=True, **kwargs)
    if result.returncode:
        error = result.stderr.decode() if isinstance(result.stderr, bytes) else result.stderr
        raise RuntimeError(f"Command failed ({result.returncode}): {error}")
    return result


fixture = r'''
SET TIME ZONE 'UTC';
INSERT INTO ingest.source_instance VALUES
 ('ph','posthog','fixture','fixture-v1',true),
 ('other','other_telemetry','fixture','fixture-v1',true),
 ('linear','linear','fixture','fixture-v1',true),
 ('manual','approved_correction','fixture','fixture-v1',true);
INSERT INTO ingest.batch (id,source_instance_id,stream,idempotency_key,received_at,status,raw_uri,raw_sha256) VALUES
 ('b1','ph','events','slot-10','2026-11-23 10:00Z','landed','fixture://posthog','synthetic'),
 ('b2','other','events','slot-10','2026-11-23 10:15Z','landed','fixture://other','synthetic'),
 ('b3','linear','issues','slot-10','2026-11-23 09:00Z','landed','fixture://linear','synthetic'),
 ('b4','manual','corrections','correction-1','2026-11-23 11:00Z','landed','fixture://correction','synthetic');
INSERT INTO canonical.project VALUES ('p1','engineering','Synthetic project');
INSERT INTO canonical.issue VALUES ('i1'),('i2'),('i3');
INSERT INTO canonical.issue_alias VALUES ('linear','CUS-1','i1'),('linear','CUS-2','i2');
INSERT INTO ingest.record_version (batch_id,source_instance_id,stream,native_id,native_revision,observed_at,payload)
VALUES ('b3','linear','issues','linear-uuid-1','v1','2026-11-23 09:00Z','{}'),
       ('b3','linear','issues','linear-uuid-2','v1','2026-11-23 09:00Z','{}'),
       ('b3','linear','issues','linear-uuid-3','v1','2026-11-23 09:00Z','{}');
INSERT INTO canonical.issue_version VALUES
 ('i1',1,'p1','2026-11-22 12:00Z','2026-11-23 09:00Z',false,1),
 ('i2',1,'p1','2026-11-22 12:00Z','2026-11-23 09:00Z',false,2);

CREATE FUNCTION canonical.put_usage(
 u_id text, rev integer, happened timestamptz, learned timestamptz,
 issue text, micros bigint, raw_id bigint
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE existing canonical.token_usage_version;
BEGIN
 SELECT * INTO existing FROM canonical.token_usage_version WHERE usage_id=u_id AND revision=rev;
 IF FOUND THEN
   IF ROW(existing.occurred_at,existing.issue_id,existing.cost_micros)
      IS DISTINCT FROM ROW(happened,issue,micros) THEN
     RAISE EXCEPTION 'same logical revision with contradictory values';
   END IF;
 ELSE
   INSERT INTO canonical.token_usage_version VALUES
   (u_id,rev,happened,learned,issue,micros,'USD','api_equivalent',0,'fixture-v1',raw_id);
 END IF;
 INSERT INTO canonical.token_evidence VALUES (u_id,rev,raw_id,learned) ON CONFLICT DO NOTHING;
END $$;

-- Two physical representations, one published business grain.
INSERT INTO ingest.record_version (batch_id,source_instance_id,stream,native_id,native_revision,observed_at,payload)
SELECT 'b1','ph','events',x->>'uuid','v1','2026-11-23 10:00Z',x
FROM jsonb_array_elements('[
 {"uuid":"u1","timestamp":"2026-11-21T10:00Z","properties":{"issue":"CUS-1","cost_usd":10}},
 {"uuid":"u2","timestamp":"2026-11-21T11:00Z","properties":{"issue":"CUS-1","cost_usd":20}},
 {"uuid":"u3","timestamp":"2026-11-21T12:00Z","properties":{"issue":"CUS-2","cost_usd":40}},
 {"uuid":"u4","timestamp":"2026-11-21T13:00Z","properties":{"issue":null,"cost_usd":5}}
]'::jsonb) x;
CREATE FUNCTION ingest.normalize_posthog() RETURNS void LANGUAGE sql AS $$
 SELECT canonical.put_usage(r.payload->>'uuid',1,(r.payload->>'timestamp')::timestamptz,r.observed_at,
   a.issue_id,((r.payload#>>'{properties,cost_usd}')::numeric*1000000)::bigint,r.id)
 FROM ingest.record_version r LEFT JOIN canonical.issue_alias a
   ON a.source_instance_id='linear' AND a.issue_key=r.payload#>>'{properties,issue}'
 WHERE r.source_instance_id='ph';
$$;
SELECT ingest.normalize_posthog();
SELECT ingest.normalize_posthog(); -- page replay, not new logical usage

DO $$ DECLARE r record; BEGIN
 IF (SELECT count(*) FROM canonical.token_usage_version)<>4 THEN RAISE EXCEPTION 'replay duplicate'; END IF;
 IF (SELECT sum(cost_micros) FROM canonical.token_usage_version)<>75000000 THEN RAISE EXCEPTION 'typed sum'; END IF;
 IF (SELECT sum(cost_micros) FROM canonical.token_usage_version WHERE issue_id IS NULL)<>5000000 THEN RAISE EXCEPTION 'unlinked lost'; END IF;
 SELECT * INTO r FROM metric.completed_issue_token_cost('2026-11-01','2026-12-01','2026-11-23 10:00Z');
 IF r.value_usd<>35 OR r.completed_issues<>2 OR r.quality<>'complete' THEN RAISE EXCEPTION 'baseline %',r; END IF;
END $$;

-- A replacement provider preserves the producer bucket ID even when its native
-- event ID and payload layout differ. Raw source claims are not discarded.
INSERT INTO ingest.record_version (batch_id,source_instance_id,stream,native_id,native_revision,observed_at,payload)
SELECT 'b2','other','events','other-'||(payload->>'uuid'),'v1','2026-11-23 10:15Z',
 jsonb_build_object('bucket_id',payload->>'uuid','at',payload->>'timestamp',
  'metrics',jsonb_build_object('usd_micros',((payload#>>'{properties,cost_usd}')::numeric*1000000)::bigint),
  'links',jsonb_build_object('issue_key',payload#>>'{properties,issue}'))
FROM ingest.record_version WHERE source_instance_id='ph';
CREATE FUNCTION ingest.normalize_other() RETURNS void LANGUAGE sql AS $$
 SELECT canonical.put_usage(r.payload->>'bucket_id',1,(r.payload->>'at')::timestamptz,r.observed_at,
   a.issue_id,(r.payload#>>'{metrics,usd_micros}')::bigint,r.id)
 FROM ingest.record_version r LEFT JOIN canonical.issue_alias a
   ON a.source_instance_id='linear' AND a.issue_key=r.payload#>>'{links,issue_key}'
 WHERE r.source_instance_id='other';
$$;
SELECT ingest.normalize_other();
DO $$ DECLARE r record; BEGIN
 IF (SELECT count(*) FROM canonical.token_usage_version)<>4 THEN RAISE EXCEPTION 'migration double count'; END IF;
 IF (SELECT count(*) FROM canonical.token_evidence)<>8 THEN RAISE EXCEPTION 'provenance missing'; END IF;
 SELECT * INTO r FROM metric.completed_issue_token_cost('2026-11-01','2026-12-01','2026-11-23 10:20Z');
 IF r.value_usd<>35 THEN RAISE EXCEPTION 'provider swap changed SQL result'; END IF;
 BEGIN
  PERFORM canonical.put_usage('u1',1,'2026-11-21 10:00Z','2026-11-23 10:20Z','i1',999,4);
  RAISE EXCEPTION 'conflict not rejected';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM<>'same logical revision with contradictory values' THEN RAISE; END IF;
 END;
END $$;

-- Deliberately wrong many-to-many join: DISTINCT denominator does not fix the sum.
INSERT INTO canonical.pull_request VALUES ('pr1','i1'),('pr2','i1'),('pr3','i1'),('pr4','i2');
INSERT INTO canonical.review VALUES ('r1','pr1'),('r2','pr1'),('r3','pr2'),('r4','pr2'),('r5','pr3'),('r6','pr3'),('r7','pr4');
DO $$ DECLARE naive numeric; BEGIN
 SELECT sum(u.cost_micros)/1000000.0/count(DISTINCT u.issue_id) INTO naive
 FROM canonical.token_usage_version u JOIN canonical.pull_request p ON p.issue_id=u.issue_id
 JOIN canonical.review r ON r.pr_id=p.id;
 IF naive<>110 THEN RAISE EXCEPTION 'fanout fixture invalid %',naive; END IF;
END $$;

INSERT INTO metric.run VALUES ('run1','eng.token_cost_per_completed_issue',1,'fixture-v1',
 '2026-11-01','2026-12-01','2026-11-23 10:00Z',ARRAY['engineering'],'fixture://manifest','synthetic');
INSERT INTO metric.result VALUES ('run1',35,70000000,2,'complete','{"covered":2,"population":2}',ARRAY['Synthetic API-equivalent USD']);
INSERT INTO metric.report_snapshot VALUES ('snapshot1','engineering','2026-11-01',1,'fixture-lead','2026-11-23 10:30Z',NULL);
INSERT INTO metric.snapshot_member VALUES ('snapshot1','run1');

-- Explicit corrected revision. This represents a recorded correction, not an
-- assumption that immutable exports are mutable.
INSERT INTO ingest.record_version (batch_id,source_instance_id,stream,native_id,native_revision,observed_at,payload)
VALUES ('b4','manual','corrections','correction-u1','v1','2026-11-23 11:00Z',
 '{"usage_id":"u1","cost_micros":12000000,"actor":"fixture-lead","reason":"Synthetic pricing correction","supersedes_revision":1}');
SELECT canonical.put_usage('u1',2,'2026-11-21 10:00Z','2026-11-23 11:00Z','i1',12000000,
 (SELECT id FROM ingest.record_version WHERE native_id='correction-u1'));
DO $$ DECLARE old numeric; live numeric; BEGIN
 SELECT value_usd INTO old FROM metric.completed_issue_token_cost('2026-11-01','2026-12-01','2026-11-23 10:00Z');
 SELECT value_usd INTO live FROM metric.completed_issue_token_cost('2026-11-01','2026-12-01','2026-11-23 11:00Z');
 IF old<>35 OR live<>36 THEN RAISE EXCEPTION 'cutoff failed old %, live %',old,live; END IF;
 IF (SELECT value FROM metric.result WHERE run_id='run1')<>35 THEN RAISE EXCEPTION 'approved value changed'; END IF;
 BEGIN
  UPDATE metric.result SET value=36 WHERE run_id='run1';
  RAISE EXCEPTION 'snapshot mutation accepted';
 EXCEPTION WHEN raise_exception THEN
  IF SQLERRM<>'Append-only reporting evidence: create a new version' THEN RAISE; END IF;
 END;
 BEGIN
  INSERT INTO canonical.token_usage_version VALUES ('wrong-unit',1,now(),now(),NULL,1,'EUR','api_equivalent',0,'fixture',4);
  RAISE EXCEPTION 'currency accepted';
 EXCEPTION WHEN check_violation THEN NULL;
 END;
END $$;

-- No observed cost for another completed issue is unknown, not zero.
INSERT INTO canonical.issue_version VALUES ('i3',1,'p1','2026-11-22 12:00Z','2026-11-23 12:00Z',false,3);
DO $$ DECLARE r record; BEGIN
 SELECT * INTO r FROM metric.completed_issue_token_cost('2026-11-01','2026-12-01','2026-11-23 12:00Z');
 IF r.completed_issues<>3 OR r.covered_issues<>2 OR r.value_usd IS NOT NULL OR r.quality<>'partial' THEN RAISE EXCEPTION 'false zero / coverage %',r; END IF;
 SELECT * INTO r FROM metric.completed_issue_token_cost('2026-12-01','2027-01-01','2026-11-23 12:00Z');
 IF r.value_usd IS NOT NULL OR r.quality<>'unavailable' THEN RAISE EXCEPTION 'empty denominator'; END IF;
END $$;
SELECT json_build_object('status','pass','postgres',version(),'baseline_usd',35,
 'naive_join_usd',110,'after_explicit_correction_usd',36,
 'checks',ARRAY['page replay','typed totals','unlinked retained','provider swap unchanged SQL',
 'dual-provider dedup','provenance','conflict rejected','join fanout detected',
 'knowledge cutoff','snapshot immutable','currency rejected','missing cost not zero','empty denominator']);
'''

container = None
try:
    result = command(['docker','run','--rm','--network','none','--name','leadership-data-spike-20261123',
                      '-e','POSTGRES_HOST_AUTH_METHOD=trust','-d','postgres:16-alpine'],text=True)
    container = result.stdout.strip()
    for attempt in range(30):
        ready = subprocess.run(['docker','exec',container,'pg_isready','-U','postgres'],capture_output=True)
        if ready.returncode == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError('Disposable Postgres did not become ready')
    ddl = (ROOT/'sql/data-contracts.sql').read_text(encoding='utf-8')
    result = command(['docker','exec','-i',container,'psql','-X','-q','-t','-A','-U','postgres','-v','ON_ERROR_STOP=1'],
                     input=(ddl+'\n'+fixture).encode())
    output = result.stdout.decode()
    (HERE/'provider_swap_spike.log').write_text(output,encoding='utf-8')
    receipt = json.loads([line for line in output.splitlines() if line.startswith('{"status"')][-1])
    receipt['limitations'] = ['synthetic fixtures, not a source-access trial',
       'no throughput/cost/residency proof','business-effective membership and production roles not tested',
       'replacement provider must preserve or explicitly map producer bucket identities',
       'the lifetime-cost window used in the demo is a review candidate, not a confirmed business definition']
    (HERE/'provider_swap_spike.result.json').write_text(json.dumps(receipt,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(receipt))
finally:
    if container:
        subprocess.run(['docker','stop',container],capture_output=True,check=True)
