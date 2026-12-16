"""“需要人做的事”清单：从系统真实状态算出，告诉负责人/运营现在具体要做什么才能让闭环继续转。

只读计算，不改任何状态。每项给出：谁做（负责人/运营）、级别（blocker 卡住闭环 / do 该做 / info 知道就行）、
做什么、为什么、去哪个页面。系统能自己做的（起草、出包、复测、补抽取）不列；只列必须由人完成的事
（登录与验证、Key 与账号、真实资料与照片、在平台点发布并登记链接、真人提问登记）。
"""

from __future__ import annotations

import os

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from geo.jobs.errors import hint_for
from geo.publish import agent as agent_pub
from geo.storage.models import (
    Action,
    ChannelAccount,
    ContentItem,
    ContentVersion,
    MediaAsset,
    PlannedSample,
    Publication,
    QuerySet,
    QuerySetItem,
    Retest,
    Run,
    Schedule,
    Subject,
)

KIND_NAME = {"monitor": "定期监测", "audit": "官网检查", "review": "周复盘", "retest": "复测"}

TODO_VERSION = "todo-v5"  # Pre-flight, paused operations and retest reminders.
# Agent 发布停下的原因（给清单标题用，详细处理办法在发布计划页）
AGENT_PAUSE = {
    "captcha_required": "窗口里出现了验证",
    "login_required": "副账号未登录",
    "human_verification": "平台要求本人短信/扫码验证",
    "existing_draft": "编辑器里有上次留下的内容",
    "editor_mismatch": "提交前核对没通过",
}
LEVEL_ORDER = {"blocker": 0, "do": 1, "info": 2}


def _item(key, level, who, title, why, page, **extra) -> dict:
    return {
        "key": key,
        "level": level,
        "who": who,
        "title": title,
        "why": why,
        "page": page,
        **extra,
    }


def platform_todos() -> list[dict]:
    """与具体对象无关的：消费端账号受限/验证码、API 轨道缺 Key。"""
    from geo.platforms import pacing
    from geo.platforms import registry as R

    out = []
    rows = [("qwen_web", "qwen", "千问网页版")] + [
        (k, v["profile"], v["name"])
        for k, v in R.specs().items()
        if v.get("kind") not in ("manual", "api")
    ]
    for key, profile, name in rows:
        d = pacing.describe(profile, key)
        if d["blocked"] == "disabled_by_owner":
            continue  # 负责人主动停用的不催
        if d.get("hold"):
            out.append(
                _item(
                    f"hold:{profile}",
                    "blocker",
                    "负责人",
                    f"{name}账号受限：请真人确认账号恢复正常后解除",
                    f"平台提示：{str(d['hold'])[:80]}。系统已停止在该账号上自动提问，不会自动恢复。",
                    "runs",
                )
            )
        elif d.get("cooldown_reason") and "captcha" in str(d["cooldown_reason"]):
            out.append(
                _item(
                    f"captcha:{profile}",
                    "blocker",
                    "运营",
                    f"{name}需要真人处理验证码",
                    "检测到人机验证，系统已暂停该账号提问；请按平台要求在独立窗口完成验证，等冷却结束后再补采。",
                    "runs",
                )
            )
    from geo.observations.retest import API_SURFACE

    for b in R.unavailable([API_SURFACE]):
        out.append(
            _item(
                f"key:{API_SURFACE}",
                "blocker",
                "负责人",
                f"配置 {API_SURFACE}（每日监测）",
                f"{b['reason']}。如需该入口的周期监测，请先核对费用、模型与密钥。真人登记可独立进行。",
                "tasks",
            )
        )
    return out


def subject_todos(s: Session, sub: Subject) -> list[dict]:
    from geo.content.quality import publish_block
    from geo.publish.package import formats
    from geo.publish.targets import test_target_keys

    test_keys = test_target_keys()

    out: list[dict] = []
    # 1 监测数据
    n_live = s.scalar(
        select(func.count())
        .select_from(Run)
        .where(
            Run.subject_id == sub.id,
            Run.data_origin == "live",
            Run.purpose.notin_(("retest", "retest_base")),
            (Run.purpose != "manual")
            | select(PlannedSample.id)
            .where(PlannedSample.run_id == Run.id, PlannedSample.status == "done")
            .exists(),
        )
    )
    if not n_live:
        out.append(
            _item(
                "no_runs",
                "blocker",
                "运营",
                "完成第一次监测",
                "还没有真实采样：没有基线就无法选题、排计划和复测。",
                "runs",
            )
        )
    else:
        from geo.planning.service import current_question_data_ready

        if not current_question_data_ready(s, sub):
            from geo.observations.retest import active_api_surface

            api = active_api_surface()
            out.append(
                _item(
                    "no_current_baseline",
                    "blocker",
                    "运营",
                    "给当前问题集做一次基线采样",
                    "问题集重建后还没有可判读的样本，计划是空的。"
                    + (
                        f"可以直接用 API 轨道（{api}）跑一次当前问题集；"
                        if api
                        else "API Key 未配置时，只能在白天提问时段用网页版小批采样，或真人提问回收；"
                    )
                    + "有数据后重新生成计划。",
                    "runs",
                )
            )
    from geo.observations.retest import API_SURFACE
    from geo.platforms import registry as R

    if (
        R.track_of(API_SURFACE) == "api_answer"
        and not R.unavailable([API_SURFACE])
        and not any(
            API_SURFACE in ((sc.params or {}).get("surfaces") or [])
            for sc in s.scalars(
                select(Schedule).where(
                    Schedule.subject_id == sub.id,
                    Schedule.kind == "monitor",
                    Schedule.enabled.is_(True),
                )
            )
        )
    ):
        out.append(
            _item(
                "standard_schedule",
                "do",
                "运营",
                "检查标准节奏，API 每日轮转 8 题",
                f"已配置 {API_SURFACE}，当前没有启用该入口的监测计划。启用前请核对费用和调度器。自动复测需单独配置。",
                "tasks",
            )
        )
    pending_rt = s.scalar(
        select(func.count())
        .select_from(Retest)
        .where(Retest.subject_id == sub.id, Retest.status.in_(("planned", "running")))
    )
    if pending_rt and os.environ.get("GEO_AUTO_RETEST") != "1":
        out.append(
            _item(
                "auto_retest_off",
                "blocker",
                "负责人",
                f"到期复测不会自动跑（{pending_rt} 条待复测）",
                "后端没开 GEO_AUTO_RETEST=1：d7/d14 到期后不会采样，也不会写效果记录。"
                "用 deploy/mac-start.sh 启动（已默认打开），或在 .env 写 GEO_AUTO_RETEST=1 后重启后端。",
                "tasks",
            )
        )
    # 2 问题集
    qs = s.scalar(
        select(QuerySet).where(QuerySet.subject_id == sub.id).order_by(QuerySet.version.desc())
    )
    if qs is None:
        out.append(
            _item("no_queries", "blocker", "运营", "生成推荐问题", "还没有问题集。", "queries")
        )
    else:
        nf = s.scalar(
            select(func.count())
            .select_from(QuerySetItem)
            .where(QuerySetItem.query_set_id == qs.id, QuerySetItem.panel == "fixed")
        )
        if nf < 24:
            out.append(
                _item(
                    "fixed_short",
                    "do",
                    "运营",
                    f"固定题只有 {nf}/24：点“刷新”补齐，补不齐就先补业务资料",
                    "固定题少会让覆盖率和前后对比变弱。",
                    "queries",
                )
            )
    # 3 真实资料（推荐理由缺口 → 补资料行动）
    n_fact_gaps = s.scalar(
        select(func.count())
        .select_from(Action)
        .where(
            Action.subject_id == sub.id,
            Action.status == "open",
            Action.cluster == "recommend_factor_gap",
        )
    )
    if n_fact_gaps:
        out.append(
            _item(
                "fact_gaps",
                "do",
                "负责人",
                f"补 {n_fact_gaps} 项推荐理由缺口：AI 推荐同行时常提、我们缺的真实资料或真实评价",
                "资料里没有的事实系统不会写，内容只能写得泛；补的必须是真的（团队、设备、案例、资质等）；"
                "口碑只能邀请真实客户评价，不刷评、不返现换好评。详见优化行动里的具体步骤。",
                "actions",
            )
        )
    # 4 照片（图文渠道要真实图片）
    n_img = s.scalar(
        select(func.count())
        .select_from(MediaAsset)
        .where(
            MediaAsset.subject_id == sub.id,
            MediaAsset.status == "active",
            (MediaAsset.use.is_(None)) | (MediaAsset.use != "logo"),
        )
    )
    need_img = max((int(f.get("min_images", 0)) for f in formats().values()), default=0)
    if n_img < need_img:
        out.append(
            _item(
                "media_short",
                "blocker" if n_img == 0 else "do",
                "负责人",
                f"上传真实照片（现有 {n_img} 张，图文渠道至少要 {need_img} 张）",
                "抖音、小红书等图文渠道没有真实图片就不能发；系统不生成“实拍图”。",
                "content",
            )
        )
    # 5 副账号
    accts = s.scalars(select(ChannelAccount).where(ChannelAccount.subject_id == sub.id)).all()
    if not any(a.role == "secondary" and a.status == "active" for a in accts):
        out.append(
            _item(
                "no_accounts",
                "blocker",
                "负责人",
                "登记至少一个可用的副账号（发布用）",
                "没有副账号，计划只是建议，内容发不出去，闭环停在“写好了”。",
                "channels",
            )
        )
    for a in accts:
        if a.status == "login_required":
            out.append(
                _item(
                    f"relogin:{a.id}",
                    "blocker",
                    "运营",
                    f"重新登录 {a.channel_key} 副账号 {a.handle}",
                    "登录失效，这个账号的发布和回读都停了。",
                    "channels",
                )
            )
    # 6 待发布 / 待核对
    rows = s.execute(
        select(ContentItem, ContentVersion, Action)
        .join(
            ContentVersion,
            (ContentVersion.item_id == ContentItem.id)
            & (ContentVersion.version == ContentItem.current_version),
        )
        .outerjoin(Action, Action.id == ContentItem.action_id)
        .where(ContentItem.subject_id == sub.id, ContentItem.status == "ready")
    ).all()
    legacy = 0
    for it, ver, act in rows:
        if act is not None and act.status == "superseded":
            continue  # 旧计划已归档的稿子不再发布（plan_archived），不催
        blk = publish_block(it.status, ver.check_report)
        if blk and blk.startswith("quality_gate_missing"):
            legacy += 1
        if blk:
            continue
        pubs = s.scalars(select(Publication).where(Publication.item_id == it.id)).all()
        real = [
            p
            for p in pubs
            if p.target_key not in test_keys and not agent_pub.abandoned_placeholder(s, p)
        ]
        ch = act.target if act is not None else None
        name = (formats().get(ch or "") or {}).get("name") or ch or "目标渠道"
        short = (ver.title or "")[:30]
        if real:
            # Agent 尝试停下等人处理时发布记录已建好；不列出来这篇就会从清单里消失。
            pend = agent_pub.pending_attempt(s, it, ch) if ch else None
            if pend and pend["clicked"]:
                out.append(
                    _item(
                        f"agent_unknown:{it.id}",
                        "blocker",
                        "运营",
                        f"{name}《{short}》已点发布、结果还没核实",
                        "Agent 点了发布但还没确认结果（不会重复提交）。核实之前，这个对象的其他内容不能再提交："
                        "在「发布计划」点“已处理，继续”或“重新核对”，或到平台作品管理里核对。",
                        "plan",
                        content_id=str(it.id),
                        channel=ch,
                    )
                )
            elif pend:
                why = AGENT_PAUSE.get(pend["reason"] or "", pend["reason"] or "未完成")
                out.append(
                    _item(
                        f"agent_paused:{it.id}",
                        "do",
                        "运营",
                        f"{name}《{short}》的 Agent 发布停下了：{why}",
                        "还没点发布。到「发布计划」看处理办法：在副账号窗口处理完点“已处理，继续”；"
                        "内容或设置已变就点“放弃这次尝试”再重新发布。",
                        "plan",
                        content_id=str(it.id),
                        channel=ch,
                    )
                )
            continue
        pkg = ((it.brief or {}).get("packages") or {}).get(ch or "", {})
        ready_pkg = bool(pkg.get("ok"))
        pre = agent_pub.preflight(s, it, ch) if ch and ready_pkg else None
        if pre is not None and not pre["ok"]:
            out.append(
                _item(
                    f"publish:{it.id}",
                    "do",
                    "负责人" if pre["owner"] else "运营",
                    f"{name}《{short}》Agent 发布前自检没通过",
                    (hint_for(pre["code"]) or pre["code"])
                    + "。不处理的话点“Agent 发布”也会被同样拦下；也可以改用图文包半自动发布。",
                    "plan",
                    content_id=str(it.id),
                    channel=ch,
                    agent_check=pre["code"],
                )
            )
            continue
        out.append(
            _item(
                f"publish:{it.id}",
                "do",
                "运营",
                f"在{name}发布《{short}》" + ("" if pre else "并登记链接"),
                (
                    "可以用 Agent 发布：在「发布计划」该条目点“Agent 发布”。平台要求短信/扫码验证时由真人在副账号窗口完成；"
                    "发布后系统自动回读、登记并安排复测。"
                    if pre
                    else "图文包已就绪：复制标题/正文/图片到平台后台（或打开 Agent 存好的草稿），按平台功能标注 AI 生成，点发布；"
                    "发布后回到内容页登记链接，系统回读核对并自动安排复测。"
                    if ready_pkg
                    else "内容已通过门槛，先在内容页生成该渠道的图文包，再发布并登记链接。"
                ),
                "plan" if pre else "content",
                content_id=str(it.id),
                channel=ch,
            )
        )
    if legacy:
        out.append(
            _item(
                "legacy_drafts",
                "do",
                "运营",
                f"{legacy} 篇旧稿没经过编辑审稿，不能发布：在内容页点“重新起草”",
                "这些稿子是可发布门槛上线前写的；重新起草会走事实核对和编辑审稿，过了门槛才能发。",
                "content",
            )
        )
    stuck = s.scalars(
        select(Publication)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == sub.id,
            Publication.target_key.notin_(test_keys or {""}),
            Publication.remote_state == "not_created",
        )
    ).all()
    for p in stuck:
        out.append(
            _item(
                f"not_created:{p.id}",
                "do",
                "运营",
                f"发到 {p.target_key} 没有成功：去内容页看原因并重试",
                "远端没有创建成功（网络、登录或平台拒绝）；系统不会自动重复发布，避免重复内容。",
                "content",
            )
        )
    # 复测到期超过 1 天还没开始（以前只在日志里：API Key 不可用时 API 基线的复测保持待测，不退回消费端）
    from datetime import UTC, datetime, timedelta

    late = s.scalars(
        select(Retest).where(
            Retest.subject_id == sub.id,
            Retest.status == "planned",
            Retest.run_id.is_(None),
            Retest.due_at < datetime.now(UTC) - timedelta(days=1),
        )
    ).all()
    if late:
        from geo.observations.retest import run_surface_keys

        api_down = False
        for rt in late:
            base = s.get(Run, rt.baseline_run_id) if rt.baseline_run_id else None
            keys = run_surface_keys(s, base) if base is not None else []
            api_keys = [k for k in keys if R.track_of(k) == "api_answer"]
            if api_keys and R.unavailable(api_keys):
                api_down = True
                break
        out.append(
            _item(
                "retest_late",
                "blocker" if api_down else "do",
                "负责人" if api_down else "运营",
                f"{len(late)} 个复测已到期超过 1 天还没开始",
                (
                    "基线用的是 API 轨道，但现在 API Key 不可用；复测不会改用网页版（口径不同不可比），"
                    "请检查原平台密钥、调度器和自动复测开关。"
                    if api_down
                    else "请检查调度器、自动复测开关和基线采样进度，再到“监测与证据”核对暂停原因。"
                ),
                "runs",
            )
        )
    # 定时任务上次失败（以前是每天静默失败）
    from geo.scheduler.service import schedules_with_latest

    for sc, last in schedules_with_latest(s, sub.id, enabled_only=True):
        if last is None or last.status != "failed":
            continue
        err = str((last.result or {}).get("error") or "")
        if ("未配置" in err or "API_KEY" in err) and sc.kind == "monitor":
            keys = (sc.params or {}).get("surfaces") or [API_SURFACE]
            if not R.unavailable(keys):
                continue
        owner = "未配置" in err or "API_KEY" in err or "预算" in err or "上限" in err
        out.append(
            _item(
                f"schedule_failed:{sc.id}",
                "blocker" if owner else "do",
                "负责人" if owner else "运营",
                f"定时任务“{KIND_NAME.get(sc.kind, sc.kind)}”上次失败",
                f"{err[:160] or '原因未记录'}。不处理的话下次大概率还会失败；不需要就在计划任务页停用。",
                "tasks",
            )
        )
    bad = s.scalars(
        select(Publication)
        .join(ContentItem, ContentItem.id == Publication.item_id)
        .where(
            ContentItem.subject_id == sub.id,
            Publication.target_key.notin_(test_keys or {""}),
            Publication.verification == "failed",
        )
    ).all()
    for p in bad:
        out.append(
            _item(
                f"verify:{p.id}",
                "do",
                "运营",
                f"回读核对没通过：{(p.remote_url or '')[:60]}",
                "线上内容和登记的不一致（被删、被改、链接错或要登录才能看）；核对后重新登记或点“重新核对”。",
                "content",
            )
        )
    # 7 真人提问题单（零自动化轨道）
    n_manual = s.scalar(
        select(func.count())
        .select_from(PlannedSample)
        .join(Run, Run.id == PlannedSample.run_id)
        .where(
            Run.subject_id == sub.id,
            Run.purpose == "manual",
            Run.status == "awaiting_manual",
            PlannedSample.status != "done",
        )
    )
    if n_manual:
        out.append(
            _item(
                "manual_pending",
                "do",
                "运营",
                f"真人提问题单还有 {n_manual} 题没登记回答",
                "按平台规则提问，登记脱敏后的回答原文与来源。请注明是否为新会话，来源是否完整。",
                "runs",
            )
        )
    return out


def todos(s: Session, sub: Subject | None) -> dict:
    items = platform_todos() + (subject_todos(s, sub) if sub is not None else [])
    items.sort(key=lambda x: (LEVEL_ORDER[x["level"]], x["who"] != "负责人", x["key"]))
    return {
        "version": TODO_VERSION,
        "items": items,
        "counts": {lv: sum(1 for x in items if x["level"] == lv) for lv in LEVEL_ORDER},
    }
