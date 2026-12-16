"""统一发布接口（10.4/10.5）：prepare → write_or_update → submit → inspect_remote → verify_content → record_result。

规则：远端变更前先保存 operation 意图；响应丢失/进程中断后先按 client_ref 核对，已有对象沿用原 ID，不重复创建；
发布回执不等于业务完成，必须回读公开页面核对；声明 submitted 与 verified 分开；声明要求 unknown 时不默认 not_required。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.http_client import service_client
from geo.publish.targets import Target, WriteRefused, assert_writable, load_target
from geo.storage.models import (
    Action,
    ContentItem,
    ContentVersion,
    Publication,
    PublishOperation,
)

TIMEOUT = 15


class Remote:
    """CMS API 客户端。所有调用只面向配置里的 base_url。"""

    def __init__(self, t: Target, headers: dict | None = None):
        self.c = service_client(t.base_url, timeout=TIMEOUT, headers=headers or {})

    def find(self, client_ref: str) -> list[dict]:
        r = self.c.get("/api/articles", params={"client_ref": client_ref})
        r.raise_for_status()
        return r.json()

    def get(self, rid: str) -> dict:
        r = self.c.get(f"/api/articles/{rid}")
        r.raise_for_status()
        return r.json()


def _op(s: Session, pub: Publication, kind: str, version: int, expected: dict) -> PublishOperation:
    op = PublishOperation(
        publication_id=pub.id, kind=kind, target_version=version, expected_outcome=expected
    )
    s.add(op)
    s.commit()  # 意图先落库，再动远端
    return op


def _done(s: Session, op: PublishOperation, status: str, **result) -> None:
    op.status, op.result, op.finished_at = status, result, datetime.now(UTC)
    op.phase = "verify" if status == "done" else "reconcile"
    s.commit()


def _close_stale_intents(s: Session, pub: Publication, started: datetime) -> None:
    """收口：此前中断遗留的 intent 已按远端实际状态核对完毕，关闭它们（不留悬空操作）。"""
    for op in s.scalars(
        select(PublishOperation).where(
            PublishOperation.publication_id == pub.id,
            PublishOperation.status == "intent",
            PublishOperation.created_at < started,
        )
    ):
        op.status = "done" if pub.remote_id else "unknown"
        op.result, op.finished_at = (
            {"closed_after_reconcile": True, "remote_id": pub.remote_id},
            datetime.now(UTC),
        )


def _get_pub(s: Session, item: ContentItem, t: Target, slug: str) -> Publication:
    pub = s.scalar(
        select(Publication).where(Publication.item_id == item.id, Publication.target_key == t.key)
    )
    if pub is None:
        pub = Publication(item_id=item.id, target_key=t.key, slug=slug)
        s.add(pub)
        s.commit()
    return pub


def _reconcile_create(s: Session, rem: Remote, pub: Publication, item: ContentItem) -> dict | None:
    """创建结果不明时核对：按 client_ref 查远端，找到则沿用原 ID。"""
    found = rem.find(str(item.id))
    if found:
        pub.remote_id, pub.remote_state = found[0]["id"], found[0]["state"]
        s.commit()
        return found[0]
    return None


def verify_page(rem: Remote, t: Target, slug: str, ver: ContentVersion, expect_label: bool) -> dict:
    """回读公开页面，核对标题、正文关键片段、canonical 与声明标识。"""
    r = rem.c.get(f"/p/{slug}")
    body = r.text if r.status_code == 200 else ""
    needle = ver.body_html[:40]
    checks = {
        "http_200": r.status_code == 200,
        "title": f"<title>{ver.title}</title>" in body.replace("&amp;", "&") or ver.title in body,
        "body_marker": needle in body,
        "canonical": f'rel="canonical" href="/p/{slug}"' in body,
        "ai_label": ("ai-label" in body) if expect_label else True,
    }
    return {"status_code": r.status_code, "checks": checks, "passed": all(checks.values())}


def publish_item(
    s: Session,
    item: ContentItem,
    version: int,
    target_key: str,
    slug: str,
    fault_header: str | None = None,
) -> Publication:
    """发布或更新 item 的指定版本到目标；可安全重复调用（同一目标同一内容不会重复创建）。"""
    t = load_target(target_key)
    assert_writable(t)
    if t.kind == "read_only":  # 官网等只读目标：只抓取/审计，永不写入（负责人决策，代码级硬约束）
        raise WriteRefused(f"target_is_read_only:{t.key}")
    if t.kind != "cms_api":  # 其他 kind 尚无适配器：拒绝写入，不能按 CMS API 打到别的域名
        raise WriteRefused(f"target_kind_not_supported:{t.kind}")
    from geo.content.quality import plan_archived_block, publish_block

    ver = s.scalar(
        select(ContentVersion).where(
            ContentVersion.item_id == item.id, ContentVersion.version == version
        )
    )
    if ver is None:
        raise WriteRefused(f"version_not_found:{version}")
    # 先挡：不是可发布状态或没过可发布门槛的版本，不产生任何意图记录或远端请求
    if why := publish_block(item.status, ver.check_report):
        raise WriteRefused(why)
    if item.action_id:
        act = s.get(Action, item.action_id)
        if arch := plan_archived_block(act.status if act is not None else None):
            raise WriteRefused(arch)
    if t.environment != "test":
        # 生产 CMS：除内容门槛外还要过声明核实与对象级上限（审查 P2-10；测试目标不公开、不占真实额度）
        from geo.publish.guard import check_cms_target_allowed

        if why := check_cms_target_allowed(s, item, ver, t.key, t.declaration):
            raise WriteRefused("guard_blocked：" + "；".join(why))
    pub = _get_pub(s, item, t, slug)
    slug = pub.slug  # 已有发布沿用原 slug（同一远端对象）
    rem = Remote(t)
    started = datetime.now(UTC)
    decl_req = t.declaration.get("requirement_status", "unknown")

    # 1) 找到或创建远端对象（先核对已有 operation/远端，避免重复创建）
    if not pub.remote_id:
        existing = _reconcile_create(s, rem, pub, item)
        if existing is None:
            op = _op(s, pub, "create", version, {"client_ref": str(item.id), "slug": slug})
            try:
                hdr = {
                    "Idempotency-Key": str(op.id),
                    **({"X-Fault": fault_header} if fault_header else {}),
                }
                r = rem.c.post(
                    "/api/articles",
                    headers=hdr,
                    json={
                        "client_ref": str(item.id),
                        "slug": slug,
                        "title": ver.title,
                        "body_html": ver.body_html,
                        "meta_description": ver.meta_description,
                    },
                )
                r.raise_for_status()
                pub.remote_id, pub.remote_state = r.json()["id"], "draft"
                _done(s, op, "done", remote_id=pub.remote_id)
            except httpx.HTTPError:
                # 结果不明：保持 unknown，先核对，不盲目重建
                pub.remote_state = "unknown"
                s.commit()
                found = _reconcile_create(s, rem, pub, item)
                if found is None:
                    _done(s, op, "unknown", note="remote_not_found_after_error")
                    _close_stale_intents(s, pub, started)
                    s.commit()
                    return pub
                _done(s, op, "done", remote_id=pub.remote_id, reconciled=True)

    # 2) 内容是否已是目标版本：不是则更新同一对象
    remote = rem.get(pub.remote_id)
    if (
        remote["title"] != ver.title
        or remote["body_html"] != ver.body_html
        or remote["meta_description"] != ver.meta_description
    ):
        op = _op(s, pub, "update", version, {"remote_id": pub.remote_id, "title": ver.title})
        try:
            r = rem.c.patch(
                f"/api/articles/{pub.remote_id}",
                json={
                    "title": ver.title,
                    "body_html": ver.body_html,
                    "meta_description": ver.meta_description,
                },
                headers={"X-Fault": fault_header} if fault_header == "drop_after_update" else {},
            )
            r.raise_for_status()
            _done(s, op, "done")
        except httpx.HTTPError:
            after = rem.get(pub.remote_id)  # 核对更新是否已生效
            ok = after["title"] == ver.title and after["body_html"] == ver.body_html
            _done(s, op, "done" if ok else "unknown", reconciled=True, applied=ok)
            if not ok:
                _close_stale_intents(s, pub, started)
                s.commit()
                return pub

    # 3) 声明（先于发布提交；submitted 与 verified 分开；声明要求 unknown 时不发布）
    decl = dict(pub.declaration or {})
    decl.update(
        {"requirement_status": decl_req, "basis_ref": t.declaration.get("basis_ref"), "methods": []}
    )
    expect_label = False
    if decl_req == "unknown":
        # 未核验渠道要求：不默认 not_required；依赖声明的发布步骤暂缓，远端保持草稿，先核验再续跑
        decl["actual_result"] = "pending"
        decl["blocked_reason"] = "declaration_requirement_unknown"
        pub.declaration, pub.remote_state, pub.verification = (
            decl,
            rem.get(pub.remote_id)["state"],
            "pending",
        )
        _close_stale_intents(s, pub, started)
        s.commit()
        return pub
    if decl_req == "required":
        method = t.declaration.get("method", "platform_api")
        if method != "platform_api":
            # 渠道要求的声明方式（如 visible_notice）还没有适配器：不冒充已声明，停在草稿等实现/人工处理
            decl["actual_result"] = "unsupported"
            decl["blocked_reason"] = f"declaration_method_not_implemented:{method}"
            pub.declaration, pub.remote_state, pub.verification = (
                decl,
                rem.get(pub.remote_id)["state"],
                "pending",
            )
            _close_stale_intents(s, pub, started)
            s.commit()
            return pub
        dop = _op(s, pub, "declare", version, {"remote_id": pub.remote_id, "ai_declared": True})
        dop.phase = "write"
        r = rem.c.put(f"/api/articles/{pub.remote_id}/declaration", json={"ai_generated": True})
        r.raise_for_status()
        _done(s, dop, "done", submitted=True)
        # methods 只记真正用过的方法（配置里的目标方式不等于已执行方式）
        decl["methods"], decl["actual_result"] = ["platform_api"], "submitted"
        expect_label = True
    else:
        decl["actual_result"] = "not_applicable"
    pub.declaration = decl
    s.commit()

    # 4) 提交发布（核对规则：已发布则不重复提交）
    if rem.get(pub.remote_id)["state"] != "published":
        op = _op(s, pub, "publish", version, {"remote_id": pub.remote_id, "state": "published"})
        try:
            r = rem.c.post(
                f"/api/articles/{pub.remote_id}/publish",
                headers={"X-Fault": fault_header} if fault_header == "drop_after_published" else {},
            )
            r.raise_for_status()
            _done(s, op, "done")
        except httpx.HTTPError:
            st = rem.get(pub.remote_id)["state"]
            _done(
                s, op, "done" if st == "published" else "unknown", reconciled=True, remote_state=st
            )
    pub.remote_state = rem.get(pub.remote_id)["state"]

    # 5) 回读与核对；声明 verified 需要页面上有标识
    chk = verify_page(rem, t, slug, ver, expect_label)
    pub.remote_url = f"{t.base_url}/p/{slug}"
    if decl_req == "required":
        label_ok = bool(chk["checks"].get("ai_label"))
        if label_ok:
            pub.declaration = {
                **pub.declaration,
                "actual_result": "verified",
                "verification": "passed",
                "evidence_ref": f"{pub.remote_url}#ai-label",
                "verified_at": datetime.now(UTC).isoformat(),
            }
        else:
            # 声明已提交（远端 API 成功），但页面回读没看到标识：submitted 与 verified 分开记录
            pub.declaration = {
                **pub.declaration,
                "actual_result": "submitted",
                "verification": "failed",
                "verification_note": "声明 API 已提交成功，但页面回读未见 AI 标识",
            }
    decl_ok = pub.declaration.get("actual_result") in ("verified", "not_applicable")
    passed = chk["passed"] and pub.remote_state == "published" and decl_ok
    pub.verification = "passed" if passed else ("failed" if chk["status_code"] else "pending")
    pub.published_version = version if pub.remote_state == "published" else pub.published_version
    pub.verified_at = datetime.now(UTC) if passed else None
    if passed:
        item.status = "published"
    pub.declaration = {**pub.declaration, "last_check": chk}
    _close_stale_intents(s, pub, started)
    s.commit()
    if passed:  # 闭环：回读通过才安排复测（含对照组）；失败不影响发布结果本身
        try:
            from geo.planning.loop import schedule_retests

            schedule_retests(s, pub)
            s.commit()
        except Exception:
            s.rollback()
            import logging

            logging.getLogger("geo.publish").exception("schedule_retests failed for %s", pub.id)
    return pub


def new_slug(prefix: str = "a") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def unpublish_item(
    s: Session, item: ContentItem, target_key: str, fault_header: str | None = None
) -> Publication:
    """撤回：先记意图；响应丢失时按远端实际状态核对；回读公开页面确认不可访问。不重新创建。"""
    t = load_target(target_key)
    assert_writable(t)
    if t.kind == "read_only":  # 官网等只读目标：只抓取/审计，永不写入（负责人决策，代码级硬约束）
        raise WriteRefused(f"target_is_read_only:{t.key}")
    if t.kind != "cms_api":  # 其他 kind 尚无适配器：拒绝写入，不能按 CMS API 打到别的域名
        raise WriteRefused(f"target_kind_not_supported:{t.kind}")
    pub = s.scalar(
        select(Publication).where(Publication.item_id == item.id, Publication.target_key == t.key)
    )
    if pub is None or not pub.remote_id:
        raise WriteRefused("nothing_to_unpublish")
    rem = Remote(t)
    if rem.get(pub.remote_id)["state"] != "unpublished":
        op = _op(
            s,
            pub,
            "unpublish",
            pub.published_version or item.current_version,
            {"remote_id": pub.remote_id, "state": "unpublished"},
        )
        try:
            r = rem.c.post(
                f"/api/articles/{pub.remote_id}/unpublish",
                headers={"X-Fault": fault_header} if fault_header else {},
            )
            r.raise_for_status()
            _done(s, op, "done")
        except httpx.HTTPError:
            st = rem.get(pub.remote_id)["state"]
            _done(
                s,
                op,
                "done" if st == "unpublished" else "unknown",
                reconciled=True,
                remote_state=st,
            )
    pub.remote_state = rem.get(pub.remote_id)["state"]
    gone = rem.c.get(f"/p/{pub.slug}").status_code == 404
    pub.verification = "passed" if pub.remote_state == "unpublished" and gone else "failed"
    pub.verified_at = datetime.now(UTC) if pub.verification == "passed" else None
    if pub.verification == "passed":
        item.status = "ready"
    s.commit()
    return pub
