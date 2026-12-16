"""Disposable PostgreSQL migration probe and synthetic read-path benchmark.

From repository root, run with GEO_SKIP_DOTENV=1 backend/.venv/bin/python -IB backend/benchmarks/postgres.py
No database URL is accepted. PostgreSQL is created under a random container id
and destroyed on exit. Report is written to runtime/benchmarks/postgres.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import psycopg

ROOT = Path.cwd().resolve()
BACK = ROOT / "backend"
OUT = ROOT / "runtime/benchmarks/postgres"
IMAGE = "pgvector/pgvector:pg17"
DBNAME = "isolated_query_audit_test"


def call(*argv, env=None, cwd=ROOT, check=True):
    return subprocess.run(
        argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=150, check=check
    )


def docker(*args, env=None):
    return call("docker", *args, env=env).stdout.strip()


def signature(c):
    # Compare user-visible columns, defaults, constraints and indexes, not object ids.
    results = []
    for sql in [
        """SELECT table_name,row_number() over(partition by table_name order by ordinal_position),column_name,udt_name,is_nullable,
             character_maximum_length,column_default FROM information_schema.columns
             WHERE table_schema='public' ORDER BY 1,2""",
        """SELECT conrelid::regclass::text,conname,pg_get_constraintdef(oid)
             FROM pg_constraint WHERE connamespace='public'::regnamespace ORDER BY 1,2""",
        """SELECT tablename,indexname,indexdef FROM pg_indexes
             WHERE schemaname='public' ORDER BY 1,2""",
    ]:
        results += c.execute(sql).fetchall()
    return hashlib.sha256(repr(results).encode()).hexdigest()


def version(c):
    return c.execute("SELECT version_num FROM alembic_version").fetchone()


def migrate(c, env, report):
    def alembic(*args, allow_error=False):
        run = call(sys.executable, "-IB", "-m", "alembic", *args, cwd=BACK, env=env, check=False)
        safe = (run.stdout + "\n" + run.stderr).replace(env["GEO_DATABASE_URL"], "[db]")
        safe = safe.replace(env["GEO_DATABASE_URL"].split(":")[2].split("@")[0], "[pw]")
        safe = safe.replace(str(ROOT), "<repository>")
        out = {
            "command": " ".join(args),
            "rc": run.returncode,
            "version": version(c),
            "output": safe.strip().splitlines()[-6:],
        }
        print(args, run.returncode, out["version"], out["output"][-1:], flush=True)
        report["migration"].append(out)
        if run.returncode and not allow_error:
            raise RuntimeError("migration failed")
        return run.returncode == 0

    alembic("upgrade", "head")
    head = version(c)
    report["head_version"] = head
    pristine = signature(c)
    report["head_schema"] = pristine
    report["metadata_ok"] = alembic("check", allow_error=True)
    c.execute(
        "INSERT INTO subject(id,name,kind,profile) VALUES (md5('sentinel')::uuid, 'fixture_sentinel','fixture','{}')"
    )
    if head != ("0022",):
        # Verify that rolling back only a new release preserves pre-existing data.
        alembic("downgrade", "0022")
        alembic("upgrade", "head")
        assert signature(c) == pristine
        assert (
            c.execute("SELECT count(*) FROM subject WHERE name='fixture_sentinel'").fetchone()[0]
            == 1
        )
    fk = c.execute("""SELECT conname FROM pg_constraint WHERE contype='f'
                    AND conrelid='subject'::regclass AND confrelid='subject'::regclass""").fetchall()
    report["subject_self_fk"] = fk
    print("subject parent constraint", fk, flush=True)
    report["downgrade_base_ok"] = alembic("downgrade", "base", allow_error=True)
    if not report["downgrade_base_ok"]:
        report["failed_downgrade_atomic"] = (
            version(c) == head
            and signature(c) == pristine
            and c.execute("SELECT count(*) FROM subject WHERE name='fixture_sentinel'").fetchone()[
                0
            ]
            == 1
        )
        assert report["failed_downgrade_atomic"]
        alembic("downgrade", "0012")
        assert not alembic("downgrade", "0011", allow_error=True)
        assert version(c) == ("0012",)
    else:
        assert version(c) is None
        assert (
            c.execute("""SELECT count(*) FROM pg_tables WHERE schemaname='public'
                             AND tablename <> 'alembic_version'""").fetchone()[0]
            == 0
        )
    alembic("upgrade", "head")
    report["reupgrade_matches"] = signature(c) == pristine
    assert report["reupgrade_matches"]
    if head != ("0022",):
        # Pin the SQL comparison independently of indexes in newer releases.
        alembic("downgrade", "0022")
    report["benchmark_schema"] = version(c)
    c.execute("DELETE FROM subject WHERE name='fixture_sentinel'")
    return alembic


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migration-only", action="store_true")
    parser.add_argument("--scale", type=int, choices=[100000, 200000], default=100000)
    args = parser.parse_args()
    if not (BACK / "migrations/versions/0022_entity_check.py").is_file():
        raise SystemExit("run from the GEO collaboration repository root")
    if os.environ.get("GEO_SKIP_DOTENV") != "1":
        raise SystemExit("set GEO_SKIP_DOTENV=1 before running")
    if not __debug__:
        raise SystemExit("Python assertions must stay enabled")
    for key in list(os.environ):
        if key.startswith("PG"):
            os.environ.pop(key)
    OUT.mkdir(parents=True, exist_ok=True)
    if not DBNAME.endswith("_test"):
        raise SystemExit("test database only")
    report = {
        "image": docker("image", "inspect", IMAGE, "--format", "{{.Id}}"),
        "git": call("git", "rev-parse", "HEAD").stdout.strip(),
        "migration": [],
        "scale": args.scale,
    }
    pw = secrets.token_hex(28)
    container = docker(
        "run",
        "--rm",
        "--pull=never",
        "-d",
        "--cpus=0.85",
        "--memory=1300m",
        "-e",
        "POSTGRES_PASSWORD",
        "-e",
        "POSTGRES_USER=geo",
        "-e",
        f"POSTGRES_DB={DBNAME}",
        "--tmpfs",
        "/var/lib/postgresql/data:size=950m",
        "-p",
        "127.0.0.1::5432",
        IMAGE,
        "postgres",
        "-c",
        "max_parallel_workers_per_gather=0",
        "-c",
        "shared_buffers=96MB",
        "-c",
        "max_wal_size=256MB",
        env={**os.environ, "POSTGRES_PASSWORD": pw},
    )
    try:
        for _ in range(80):
            if (
                call(
                    "docker",
                    "exec",
                    container,
                    "pg_isready",
                    "-q",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "geo",
                    "-d",
                    DBNAME,
                    check=False,
                ).returncode
                == 0
            ):
                break
            time.sleep(0.35)
        else:
            raise RuntimeError("isolated db failed to start")
        host, port = docker("port", container, "5432/tcp").split(":")
        if host != "127.0.0.1" or not port.isdigit():
            raise RuntimeError("bad ephemeral port")
        url = f"postgresql+psycopg://geo:{pw}@{host}:{port}/{DBNAME}"
        env = {
            "PATH": os.environ["PATH"],
            "GEO_SKIP_DOTENV": "1",
            "GEO_DATABASE_URL": url,
            "GEO_TEST_DATABASE_URL": url,
            "LANG": "en_US.UTF-8",
        }
        with psycopg.connect(
            host=host,
            port=port,
            dbname=DBNAME,
            user="geo",
            password=pw,
            connect_timeout=5,
            autocommit=True,
            prepare_threshold=None,
        ) as c:
            db, pgver = c.execute("SELECT current_database(),version()").fetchone()
            if db != DBNAME:
                raise RuntimeError("test database required")
            report["server"] = pgver
            c.execute("SET statement_timeout='90s'")
            alembic = migrate(c, env, report)
            if not args.migration_only:
                benchmark(c, args.scale, report)
                if report["benchmark_schema"] != report["head_version"]:
                    before = signature(c)
                    alembic("upgrade", "head")
                    assert signature(c) == report["head_schema"]
                    c.execute("SET plan_cache_mode='force_generic_plan'")
                    sample(c, report, "upgraded", list(QUERIES))
                    report["upgraded_consistency"] = consistency_probes(c)
                    alembic("downgrade", "0022")
                    assert signature(c) == before
                    report["after_rollback"] = {
                        tbl: c.execute("SELECT count(*) FROM " + tbl).fetchone()[0]
                        for tbl in report["table_rows"]
                    }
                    assert report["after_rollback"] == report["table_rows"]
    finally:
        docker("stop", "-t", "8", container)
        report_file = OUT / ("migration.json" if args.migration_only else f"plan-{args.scale}.json")
        report_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        print(f"removed disposable database, saved {report_file.name}", flush=True)
    if not report["metadata_ok"] or not report["downgrade_base_ok"]:
        raise SystemExit("SQL probe finished but migration checks failed")


# Key generation is deterministic. Do not route these rows to any application,
# worker, or network. 'live' below is a synthetic selector value for SQL only.
SEED = """
CREATE FUNCTION pg_temp.k(prefix text, v int) RETURNS uuid
  LANGUAGE sql IMMUTABLE AS $$SELECT md5(prefix||v::text)::uuid$$;
CREATE FUNCTION pg_temp.sid(i int) RETURNS uuid
  LANGUAGE sql IMMUTABLE AS $$SELECT pg_temp.k('s',CASE WHEN i%5=0 THEN 1 ELSE i%49+2 END)$$;

INSERT INTO subject(id,name,kind,profile)
  SELECT pg_temp.k('s',i),'fixture-'||i,'fixture','{}' FROM generate_series(1,50) i;
INSERT INTO model_usage(id,created_at,purpose,provider,model,prompt_tokens,completion_tokens,total_tokens,latency_ms,used_fallback,context)
  SELECT pg_temp.k('u',i),timestamp '2026-12-16'-(:n+1-i)*interval '90 seconds',
    CASE WHEN i%4=0 THEN 'retrieval' ELSE 'fixture' END,'offline','fixture',100,30,130,10,false,
    CASE WHEN i=1 THEN 'usage_inflight' WHEN i%4=0 THEN 'fixture:'||i ELSE NULL END
    FROM generate_series(1,:n) i;
INSERT INTO schedule(id,subject_id,kind,interval_minutes,params,enabled,next_at)
  SELECT pg_temp.k('scl',i),pg_temp.sid(i),CASE WHEN i%2=0 THEN 'audit' ELSE 'monitor' END,
      60,'{}',true,timestamp '2026-12-20'
    FROM generate_series(1,200) i;
INSERT INTO schedule_fire(id,schedule_id,scheduled_at,created_at,status,result)
  SELECT pg_temp.k('sf',i),pg_temp.k('scl',i%200+1),t,t,
    CASE WHEN i%100=97 THEN 'failed' ELSE 'done' END,
    CASE WHEN i=:n-3 THEN '{"attempts":1,"failed_at":10}'::jsonb
         WHEN i%100=97 THEN '{"attempts":2,"failed_at":10,"retry_exhausted":true}'::jsonb
         ELSE '{"attempts":1}'::jsonb END
    FROM (SELECT i, timestamp '2026-12-16'-(:n+1-i)*interval '18 seconds' t FROM generate_series(1,:n) i) f;

INSERT INTO action(id,subject_id,fingerprint,kind,target,cluster,title,observation,judgment,
              judgment_status,steps,done_criteria,evidence,factors,score,effort,status,seen_count)
  SELECT pg_temp.k('a',i),pg_temp.sid(i),md5('f'||i),'publish_content','channel-'||(i%7),
         'topic:'||(i%83),'fixture','fixture','fixture','hypothesis','[]','fixture','[]','{}',0,'{}','done',1
    FROM generate_series(1,:n/4) i;
INSERT INTO content_item(id,subject_id,action_id,kind,brief,current_version,status)
  SELECT pg_temp.k('c',i),pg_temp.sid(i),pg_temp.k('a',i),'fixture','{}',0,'published'
    FROM generate_series(1,:n/4) i;
INSERT INTO publication(id,item_id,target_key,slug,remote_state,verification,declaration)
  SELECT pg_temp.k('pub',i),pg_temp.k('c',i),'channel-'||(i%7),'test-'||i,'published','passed','{}'
    FROM generate_series(1,:n/4) i;
INSERT INTO retest(id,subject_id,action_id,publication_id,prompt_revision_ids,kind,due_at,status,comparison,created_at)
  SELECT pg_temp.k('rt',i),pg_temp.sid(g),pg_temp.k('a',g),pg_temp.k('pub',g),'[]',
      (ARRAY['immediate','scheduled','d14','d30'])[1+(i-1)%4],t + ((i-1)%4)*interval '1 day',
      CASE WHEN i%1000=1 THEN 'planned' ELSE 'done' END,
      CASE WHEN i%19=0 THEN '{"learning_eligible":false,"baseline_contaminated":true}'::jsonb
           ELSE '{"learning_eligible":true,"baseline_contaminated":false}'::jsonb END,t
    FROM (SELECT i,(i-1)/4+1 g,timestamp '2026-12-16'-(:n+1-i)*interval '90 seconds' t
          FROM generate_series(1,:n) i) rt;
INSERT INTO effect_record(id,retest_id,subject_id,business_type,action_kind,cluster,channel,
                        paired_known,room_to_improve,improved,worsened,unknown_pairs,horizon_days,created_at)
  SELECT pg_temp.k('e',i),pg_temp.k('rt',i),pg_temp.sid(g),'fixture','publish_content','topic:'||(g%83),
         'channel-'||(g%7),6,4,g%3,0,0,(ARRAY[0,7,14,30])[1+(i-1)%4],
         timestamp '2026-12-16'-(:n+1-i)*interval '90 seconds'
    FROM (SELECT i,(i-1)/4+1 g FROM generate_series(1,:n) i WHERE i%1000<>1) a;

INSERT INTO query_family(id,subject_id,label)
  SELECT id,id,'fixture' FROM subject;
INSERT INTO query(id,subject_id,family_id,keyword,intent,recommendation_eligible,active)
  SELECT id,id,id,'fixture','fixture',true,true FROM subject;
INSERT INTO prompt_revision(id,query_id,revision,prompt,factors)
  SELECT id,id,1,'fixture','{}' FROM subject;
INSERT INTO query_set(id,subject_id,version)
  SELECT id,id,1 FROM subject;
INSERT INTO surface(id,key,name,track,status,capabilities)
  SELECT pg_temp.k('surf',i),'fake-'||i,'fake-'||i,'fixture','fixture','{}' FROM generate_series(1,5) i;
INSERT INTO connection(id,surface_id,account_label,login_mode)
  SELECT id,id,'synthetic','fixture' FROM surface;
INSERT INTO standard_config(id,surface_id,revision,config)
  SELECT id,id,1,'{}' FROM surface;
INSERT INTO run(id,subject_id,query_set_id,purpose,data_origin,replicates,snapshot,status,created_at)
  SELECT pg_temp.k('r',i),pg_temp.sid(i),pg_temp.sid(i),'operations','live',2,'{}','done',
         timestamp '2026-12-16'-(:n/10+1-i)*interval '900 seconds' FROM generate_series(1,:n/10) i;
INSERT INTO planned_sample(id,run_id,prompt_revision_id,surface_id,connection_id,standard_config_id,
                         replicate_index,panel,status)
  SELECT pg_temp.k('ps',i),pg_temp.k('r',g),pg_temp.sid(g),sf,sf,sf,(i-1)%2+1,'fixed','done'
    FROM (SELECT i,(i-1)/10+1 g,pg_temp.k('surf',1+(i-1)%5) sf FROM generate_series(1,:n) i) ps;
INSERT INTO sample_attempt(id,planned_sample_id,attempt_no,acquisition_status,response_kind,turn_finished,
                           text_complete,citations_complete,protocol_match,requested_config,observed_config,
                           answer_text,citations,evidence_refs,is_valid,started_at)
  SELECT pg_temp.k('sample',i),pg_temp.k('ps',i),1,'complete','answer',true,true,true,'matched','{}','{}',
         repeat('synthetic ',20),'[]','[]',true,
         timestamp '2026-12-16'-(:n+1-i)*interval '90 seconds'
    FROM generate_series(1,:n) i;
"""

TODAY = "TIMESTAMPTZ '2026-12-15 00:00:00+00'"
LEARN = """
FROM effect_record e JOIN retest r ON e.retest_id=r.id
WHERE e.subject_id=pg_temp.k('s',1) AND r.subject_id=pg_temp.k('s',1)
AND e.horizon_days=7 AND r.status='done'
AND (r.comparison ->> 'baseline_contaminated')::boolean IS NOT TRUE
AND ((r.comparison ->> 'learning_eligible')::boolean IS TRUE
OR (r.run_id IS NULL AND r.baseline_run_id IS NULL AND r.publication_id IS NULL AND r.comparison='{}'))
"""
TRACE = """
SELECT a.*,s.key FROM sample_attempt a
JOIN planned_sample p ON p.id=a.planned_sample_id
JOIN run r ON p.run_id=r.id JOIN surface s ON s.id=p.surface_id
WHERE r.subject_id=pg_temp.k('s',1) AND r.data_origin='live'
  AND a.is_valid IS TRUE AND a.started_at>=
"""

QUERIES = {
    "daily": f"""SELECT coalesce(sum(total_tokens) FILTER (WHERE context IS DISTINCT FROM 'usage_inflight'),0),
        count(id) FILTER (WHERE context IS DISTINCT FROM 'usage_inflight'),
        count(id) FILTER (WHERE context IS DISTINCT FROM 'usage_inflight' AND purpose='retrieval'),
        count(id) FILTER (WHERE context='usage_unknown'),
        count(id) FILTER (WHERE context='usage_inflight')
        FROM model_usage WHERE created_at >= {TODAY} OR context='usage_inflight'""",
    "retry": """SELECT f.*,s.* FROM schedule_fire f JOIN schedule s ON f.schedule_id=s.id
      WHERE f.status='failed' AND s.enabled IS TRUE AND s.kind='audit'
      AND (f.result ->> 'retry_exhausted')::boolean IS NOT TRUE
      AND coalesce((f.result ->> 'failed_at')::float,0)<=1797379200
      ORDER BY f.created_at,f.id LIMIT 1 FOR UPDATE OF f SKIP LOCKED""",
    "retests_due": f"""SELECT * FROM retest WHERE status IN ('planned','running') AND due_at <= {TODAY}
                            ORDER BY due_at""",
    "pub_retests": """SELECT * FROM retest WHERE publication_id=pg_temp.k('pub',121)""",
    "history": """SELECT * FROM retest WHERE subject_id=pg_temp.k('s',1) ORDER BY created_at DESC LIMIT 200""",
    "learn_narrow": """SELECT coalesce(sum(e.room_to_improve),0),coalesce(sum(e.improved),0),
          coalesce(sum(e.worsened),0),count(*),coalesce(sum(e.control_room),0),coalesce(sum(e.control_improved),0)
          """
    + LEARN
    + """ AND e.business_type='fixture' AND e.action_kind='publish_content'
          AND e.cluster='topic:0' AND e.channel='channel-0'""",
    "learn_broad": "SELECT e.* " + LEARN + " ORDER BY e.created_at DESC",
    "trace_1d": TRACE + TODAY + " ORDER BY a.started_at",
    "trace_90d": TRACE + " TIMESTAMPTZ '2026-09-17 00:00:00+00' ORDER BY a.started_at",
    "trends": """SELECT * FROM run WHERE subject_id=pg_temp.k('s',1) AND data_origin='live'
       AND purpose NOT IN ('retest','retest_base') AND status IN ('done','partial')
       ORDER BY created_at DESC LIMIT 20""",
    "single_run": """SELECT a.* FROM sample_attempt a JOIN planned_sample p ON p.id=a.planned_sample_id
       WHERE p.run_id=pg_temp.k('r',10) ORDER BY a.planned_sample_id,a.attempt_no""",
}


# The labels indicate which SQL operations are measured again after DDL.
CANDIDATES = [
    ("usage_date", "model_usage(created_at)", ["daily"]),
    ("usage_held", "model_usage(context) WHERE context='usage_inflight'", ["daily"]),
    ("failed", "schedule_fire(created_at,id) WHERE status='failed'", ["retry"]),
    ("due", "retest(due_at) WHERE status IN ('planned','running')", ["retests_due"]),
    ("publication", "retest(publication_id)", ["pub_retests"]),
    ("recent", "retest(subject_id,created_at)", ["history"]),
    (
        "effects",
        "effect_record(subject_id,horizon_days,action_kind,cluster,channel)",
        ["learn_narrow", "learn_broad"],
    ),
    (
        "attempt_time",
        "sample_attempt(started_at) WHERE is_valid IS TRUE",
        ["trace_1d", "trace_90d", "single_run"],
    ),
    ("run_history", "run(subject_id,created_at)", ["trends"]),
]


def nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from nodes(child)


def explain(c, sql):
    # One warm-up and five measured samples. Time excludes network/ORM.
    rows = []
    for _ in range(6):
        plan = c.execute("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql).fetchone()[
            0
        ][0]
        rows.append(plan)
    rows = rows[1:]
    median = sorted(rows, key=lambda item: item["Execution Time"])[2]
    p = median["Plan"]
    shape = [
        node.get("Index Name", node["Node Type"])
        for node in nodes(p)
        if "Scan" in node["Node Type"]
    ]
    return {
        "ms": [v["Execution Time"] for v in rows],
        "median_ms": median["Execution Time"],
        "blocks": p["Shared Hit Blocks"] + p["Shared Read Blocks"],
        "result_rows": p["Actual Rows"],
        "plan": shape,
        "median_plan": median,
    }


def sample(c, report, stage, queries):
    rec = report["plans"][stage] = {}
    for key in queries:
        sql = QUERIES[key]
        value = rec[key] = explain(c, sql)
        print(
            stage,
            key,
            value["median_ms"],
            "ms",
            value["blocks"],
            "blocks",
            value["result_rows"],
            "rows",
            value["plan"],
            flush=True,
        )
        if stage != "baseline":
            assert report["plans"]["baseline"][key]["result_rows"] == value["result_rows"]
        if key in ("daily", "generic_daily", "learn_narrow"):
            value["aggregate"] = c.execute(sql).fetchone()
            assert report["plans"]["baseline"][key]["aggregate"] == value["aggregate"]


def consistency_probes(c):
    probes = {
        "second_valid_attempt": """INSERT INTO sample_attempt(id,planned_sample_id,attempt_no,
        acquisition_status,requested_config,observed_config,citations,evidence_refs,is_valid)
        SELECT pg_temp.k('double',1),planned_sample_id,2,'complete','{}','{}','[]','[]',true
           FROM sample_attempt WHERE id=pg_temp.k('sample',1)""",
        "duplicate_retest": """INSERT INTO retest(id,subject_id,action_id,publication_id,prompt_revision_ids,
            kind,due_at,status,comparison)
         SELECT pg_temp.k('duplicate',1),subject_id,action_id,publication_id,prompt_revision_ids,
            kind,due_at,status,comparison FROM retest WHERE id=pg_temp.k('rt',2)""",
        "cross_subject_effect": """UPDATE effect_record SET subject_id=pg_temp.k('s',1)
            WHERE id=pg_temp.k('e',2)""",
    }
    result = {}
    for name, sql in probes.items():
        try:
            with c.transaction(force_rollback=True):
                assert c.execute(sql).rowcount == 1
                result[name] = "allowed"
        except psycopg.IntegrityError as error:
            result[name] = error.sqlstate
    return result


def benchmark(c, n, report):
    c.execute("SET TIME ZONE 'UTC'")
    print("seeding synthetic SQL selector fixtures", flush=True)
    for statement in SEED.split(";"):
        if statement.strip():
            c.execute(statement.replace(":n", str(n)))
    c.execute("VACUUM (ANALYZE)")
    tables = [
        "model_usage",
        "schedule_fire",
        "retest",
        "effect_record",
        "run",
        "planned_sample",
        "sample_attempt",
    ]
    report["table_rows"] = {
        tbl: c.execute("SELECT count(*) FROM " + tbl).fetchone()[0] for tbl in tables
    }
    report["db_bytes"] = c.execute("SELECT pg_database_size(current_database())").fetchone()[0]
    report["consistency"] = consistency_probes(c)
    print(report["table_rows"], report["db_bytes"], report["consistency"], flush=True)
    report["plans"] = {}
    report["candidate_bytes"] = {}
    sample(c, report, "baseline", list(QUERIES))
    with c.transaction(force_rollback=True):
        for name, ddl, keys in CANDIDATES:
            idx = "probe_" + name
            c.execute(f"CREATE INDEX {idx} ON {ddl}")
            report["candidate_bytes"][name] = c.execute(
                f"SELECT pg_relation_size('{idx}')"
            ).fetchone()[0]
            sample(c, report, name, keys)
    compare_prepared(c, report)
    assert (
        c.execute("SELECT count(*) FROM pg_indexes WHERE indexname LIKE 'probe_%'").fetchone()[0]
        == 0
    )


def compare_prepared(c, report):
    """Stress generic plans, without assuming every ORM session uses one."""
    types = {
        "daily": (
            "varchar,timestamptz",
            {"'usage_inflight'": "$1", TODAY: "$2"},
            f"'usage_inflight',{TODAY}",
        ),
        "retry": (
            "varchar,text,text,double precision,varchar",
            {
                "'failed'": "$1",
                "'retry_exhausted'": "$2",
                "'failed_at'": "$3",
                "1797379200": "$4",
                "'audit'": "$5",
            },
            "'failed','retry_exhausted','failed_at',1797379200,'audit'",
        ),
        "retests_due": (
            "varchar,varchar,timestamptz",
            {"'planned'": "$1", "'running'": "$2", TODAY: "$3"},
            f"'planned','running',{TODAY}",
        ),
    }
    for key, (params, replacements, args) in types.items():
        query = QUERIES[key]
        for src, dst in replacements.items():
            query = query.replace(src, dst)
        c.execute(f"PREPARE param_{key}({params}) AS " + query)
        name = "generic_" + key
        QUERIES[name] = f"EXECUTE param_{key}({args})"
    with c.transaction(force_rollback=True):
        c.execute("SET LOCAL plan_cache_mode='force_generic_plan'")
        for key in types:
            name = "generic_" + key
            measurement = explain(c, QUERIES[name])
            assert measurement["result_rows"] == report["plans"]["baseline"][key]["result_rows"]
            if key == "daily":
                measurement["aggregate"] = c.execute(QUERIES[name]).fetchone()
                assert measurement["aggregate"] == report["plans"]["baseline"][key]["aggregate"]
            report["plans"]["baseline"][name] = measurement
    stages = [
        (
            "partial",
            [
                "model_usage(created_at)",
                "model_usage(context) WHERE context='usage_inflight'",
                "schedule_fire(created_at,id) WHERE status='failed'",
                "retest(due_at) WHERE status IN ('planned','running')",
            ],
        ),
        (
            "wide",
            [
                "model_usage(created_at)",
                "model_usage(context) WHERE context IS NOT NULL",
                "schedule_fire(status,created_at,id)",
                "retest(status,due_at)",
            ],
        ),
        (
            "brin",
            [
                "model_usage USING brin(created_at) WITH (pages_per_range=16)",
                "model_usage(context) WHERE context IS NOT NULL",
                "schedule_fire(created_at,id) WHERE status='failed' AND (result->>'retry_exhausted')::boolean IS NOT TRUE",
                "retest(status,due_at)",
            ],
        ),
    ]
    for stage, idxs in stages:
        with c.transaction(force_rollback=True):
            for i, ddl in enumerate(idxs):
                idx = f"probe_{stage}_{i}"
                c.execute(f"CREATE INDEX {idx} ON {ddl}")
                report["candidate_bytes"][idx] = c.execute(
                    f"SELECT pg_relation_size('{idx}')"
                ).fetchone()[0]
            c.execute("SET LOCAL plan_cache_mode='force_generic_plan'")
            sample(c, report, stage, list(types) + ["generic_" + t for t in types])
    with c.transaction(force_rollback=True):
        c.execute(
            "CREATE UNIQUE INDEX probe_valid ON sample_attempt(planned_sample_id) WHERE is_valid"
        )
        c.execute(
            "CREATE UNIQUE INDEX probe_rt ON retest(publication_id,kind) WHERE publication_id IS NOT NULL"
        )
        report["consistency_unique"] = consistency_probes(c)
        print(report["consistency_unique"], flush=True)


if __name__ == "__main__":
    run()
