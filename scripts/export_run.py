"""从数据库导出一次 run 的指标与逐样本摘要到 runtime/exports/。用法：export_run.py <run_id>"""
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from geo.envfile import load_env

load_env()  # 在任意目录运行都能读到仓库根的 .env
import uuid

from sqlalchemy import select

from geo.metrics.core import citation_coverage_rate, non_brand_mention_rate, non_brand_recommendation_rate, sampling_coverage
from geo.observations.executor import sample_records
from geo.storage.db import session_scope
from geo.storage.models import PlannedSample, PromptRevision, Run, SampleAttempt

rid = uuid.UUID(sys.argv[1])
with session_scope() as s:
    run = s.get(Run, rid)
    recs = sample_records(s, run)
    rows = []
    for ps in s.scalars(select(PlannedSample).where(PlannedSample.run_id == rid)):
        pr = s.get(PromptRevision, ps.prompt_revision_id)
        ats = s.scalars(select(SampleAttempt).where(SampleAttempt.planned_sample_id == ps.id).order_by(SampleAttempt.attempt_no)).all()
        v = next((a for a in ats if a.is_valid), None)
        rows.append({"prompt": pr.prompt, "replicate": ps.replicate_index, "status": ps.status, "attempts": [
            {"n": a.attempt_no, "acq": a.acquisition_status, "valid": a.is_valid, "error": a.error} for a in ats],
            "answer_len": len(v.answer_text or "") if v else None, "citations": len(v.citations or []) if v else None,
            "judgment": v.judgment if v else None})
    out = {"run_id": str(rid), "planned": len(recs), "sampling_coverage": sampling_coverage(recs, len(recs)),
           "metrics": [asdict(m) for m in (non_brand_mention_rate(recs), non_brand_recommendation_rate(recs, "all"), citation_coverage_rate(recs))],
           "samples": rows}
    p = ROOT / f"runtime/exports/sampling_run_{str(rid)[:8]}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2, default=str), "utf-8")
    for m in out["metrics"]:
        print(m["name"], m["positive_n"], "/", m["known_n"], "elig", m["eligible_n"], "unknown", m["unknown_reasons"])
    print("coverage", out["sampling_coverage"])
    for r in rows:
        print(r["status"], r["replicate"], r["prompt"][:28], [(a["acq"], a["valid"], (a["error"] or "")[:40]) for a in r["attempts"]], r["citations"],
              (r["judgment"] or {}).get("mention") if isinstance(r["judgment"], dict) else r["judgment"])
