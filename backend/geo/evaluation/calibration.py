"""双轨校准：同一时间窗内、同一问题在 API 联网轨道与消费端（网页低频/真人回收）上的结果是否一致。

用途：决定某个平台能多大程度依赖 API 轨道看趋势（一致率高 → API 可作主测；低 → 以消费端为准，API 只看方向）。
- 只用两边都有有效、可判读、协议匹配样本的问题；同一问题多次采样按“任一次提及即提及”合并成一个问题级结果。
- 来源一致率：两边引用都完整时，按问题算来源域名 Jaccard 再取平均（调研：API 与网页来源域名重合常只有 12–28%）。
- 样本少时只看方向；这是数据质量指标，不是效果指标。
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.storage.models import PlannedSample, Run, SampleAttempt, Subject


def _collect(s: Session, sub: Subject, days: int) -> dict:
    from geo.observations.executor import sample_records

    since = datetime.now(UTC) - timedelta(days=days)
    data: dict[tuple[str, str], dict] = {}
    for run in s.scalars(
        select(Run).where(
            Run.subject_id == sub.id, Run.data_origin == "live", Run.created_at >= since
        )
    ):
        for r in sample_records(s, run):
            if (
                r.protocol_match != "matched"
                or r.acquisition_status != "complete"
                or r.refused
                or r.mention is None
                or r.intent_group == "brand"
            ):
                continue
            ps = s.get(PlannedSample, uuid.UUID(r.planned_id))
            d = data.setdefault(
                (r.surface_key, str(ps.prompt_revision_id)), {"mention": False, "domains": None}
            )
            d["mention"] = d["mention"] or bool(r.mention)
            if r.citations_complete is True:
                at = s.scalar(
                    select(SampleAttempt).where(
                        SampleAttempt.planned_sample_id == ps.id, SampleAttempt.is_valid
                    )
                )
                doms = {
                    (c.get("domain") or "").lower().removeprefix("www.")
                    for c in (at.citations if at else None) or []
                    if c.get("kind") == "displayed_citation" and c.get("domain")
                }
                d["domains"] = (d["domains"] or set()) | doms
    return data


def calibration(s: Session, sub: Subject, days: int = 14) -> dict:
    from geo.platforms.registry import track_of

    data = _collect(s, sub, days)
    by_surface: dict[str, dict] = defaultdict(dict)
    for (sk, pr), d in data.items():
        by_surface[sk][pr] = d
    api = sorted(k for k in by_surface if track_of(k) == "api_answer")
    other = sorted(k for k in by_surface if track_of(k) != "api_answer")
    rows = []
    for a in api:
        for c in other:
            common = sorted(set(by_surface[a]) & set(by_surface[c]))
            if not common:
                continue
            agree = both = a_only = c_only = 0
            jac = []
            for pr in common:
                x, y = by_surface[a][pr], by_surface[c][pr]
                agree += x["mention"] == y["mention"]
                both += x["mention"] and y["mention"]
                a_only += x["mention"] and not y["mention"]
                c_only += y["mention"] and not x["mention"]
                if x["domains"] is not None and y["domains"] is not None:
                    u = x["domains"] | y["domains"]
                    jac.append(len(x["domains"] & y["domains"]) / len(u) if u else 1.0)
            rows.append(
                {
                    "api": a,
                    "other": c,
                    "n_prompts": len(common),
                    "mention_agree": agree,
                    "mention_agree_rate": round(agree / len(common), 3),
                    "both_mention": both,
                    "api_only": a_only,
                    "other_only": c_only,
                    "domain_pairs": len(jac),
                    "domain_jaccard": round(sum(jac) / len(jac), 3) if jac else None,
                    "small_sample": len(common) < 8,
                }
            )
    return {
        "days": days,
        "pairs": rows,
        "surfaces": {k: len(v) for k, v in by_surface.items()},
        "note": "同一问题在 API 轨道与消费端（网页/真人）上的提及是否一致、来源域名重合度（Jaccard）。"
        "一致率高的平台可多依赖 API 轨道看趋势；低的以消费端为准。问题少于 8 个时只看方向。",
    }
