"""条目资料包：标准写法只取资料原文；文案不含价格/联系方式/绝对化/无据数字；已登记条目逐项比对。"""

import json
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import text

from geo.channels.listing_kit import generate_copy, kit, standard_nap
from geo.storage.db import engine, session_scope
from geo.storage.models import ChannelListing
from geo.subjects.service import add_knowledge, get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE sample_attempt, planned_sample, run, query_set_item, query_set, "
                "standard_config, connection, surface, prompt_revision, query, query_family, "
                "action, channel_listing, media_asset, knowledge_item, subject CASCADE"
            )
        )


FACTS = [
    ("brand", "机构名称", "云弦谷音乐工作室，定位为北京丰台专业录音棚。"),
    ("region", "详细地址", "位于北京市丰台区样本街8号，示例学校东门左侧，示例咖啡1层101。"),
    ("region", "机构地址", "公司地址位于北京市丰台区样本街8号。"),
    ("contact", "联系电话/微信", "电话和微信号均为 130-0000-0000。"),
    ("contact", "联系电话", "预约咨询电话为13000000000，微信同号。"),
    ("contact", "人才招聘", "招聘电话 139-0000-9999"),
    ("hours", "营业时段", "实行全天24小时预约制，常规时段为每日10:00–22:00。"),
    ("hours", "常规营业时间", "常规时段为10:00至22:00。"),
    ("product", "话筒", "配备 Neumann U87 Ai 等话筒。"),
    ("price", "精品单曲价格", "限时特惠价 ¥899/首。"),
]


def _sub(s):
    sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://studio.example", "北京")
    for cat, title, content in FACTS:
        add_knowledge(s, sub.id, cat, title, content, "website", "https://studio.example")
    return sub


class GW:
    """文案 → 修订 → 定性核对 三次调用的确定性替身。"""

    def __init__(self):
        self.calls = []

    def chat(self, purpose, messages, **kw):
        p = messages[-1]["content"]
        self.calls.append(purpose)
        if "事实核对员" in p:
            body = {
                "unsupported": [
                    {"sentence": "工作室提供上门录音服务。", "about": "subject", "why": "资料没有"}
                ]
            }
        elif "只修正这些问题" in p:
            body = {
                "short_intro": "北京丰台的专业录音棚",
                "intro": "云弦谷音乐工作室是位于北京丰台的录音棚，提供个人录歌、翻唱等录音服务。"
                "棚内配备 Neumann U87 Ai 等话筒，常规时段每日开放，实行预约制，适合个人与小团体录音。"
                "工作室提供上门录音服务。录音、修音与混音流程完整，可满足多数个人录歌需求。"
                "曾为国庆活动提供录音保障。",
                "search_terms": ["丰台录音棚", "国网合作单位"],
            }
        else:
            body = {
                "category_keywords": ["录音棚", "音乐工作室"],
                "services": ["个人录歌", "翻唱录制", "混音"],
                "short_intro": "北京最专业的录音棚！",
                "intro": "云弦谷是北京最专业的录音棚，精品单曲仅需 899 元，电话 13000000000，成立 15 年。",
                "search_terms": ["丰台录音棚", "北京录歌"],
            }
        return NS(content=json.dumps(body, ensure_ascii=False), finish_reason="stop")


def test_standard_nap_from_facts_only():
    with session_scope() as s:
        sub = _sub(s)
        from geo.subjects.service import active_knowledge

        nap = standard_nap(sub, active_knowledge(s, sub.id))
    assert nap["address"] == "北京市丰台区样本街8号"  # “位于/公司地址位于”被去掉
    assert nap["address_variants"] == []
    assert nap["landmark"] == "示例学校东门左侧，示例咖啡1层101"
    assert [p["number"] for p in nap["phones"]] == ["130-0000-0000"]  # 招聘电话不进条目
    assert nap["phones"][0]["wechat_same"] is True
    assert nap["hours"] == {"standard": "每日 10:00–22:00", "notes": ["24小时预约"]}
    assert nap["unknown"] == []


def test_copy_checked_revised_and_unsupported_removed_then_listing_diff():
    gw = GW()
    with session_scope() as s:
        sub = _sub(s)
        c = generate_copy(s, sub, gw)
        assert c["check"]["revised"] is True
        assert "最专业" not in c["intro"] + c["short_intro"] and "899" not in c["intro"]
        assert "上门录音" not in c["intro"]  # 定性核对：资料不支持的句子删掉
        assert "工作室提供上门录音服务。" in c["check"]["removed_unsupported"]
        assert "国庆" not in c["intro"] and c["search_terms"] == [
            "丰台录音棚"
        ]  # 敏感背书整句/整项删掉
        assert c["check"]["ok"] is True, c["check"]
        s.add(
            ChannelListing(
                subject_id=sub.id,
                channel_key="map360",
                status="present",
                name="云弦谷录音棚",
                address="北京市丰台区样本街8号",
                phone="010-12345678",
                hours="10:00-22:00",
                source="manual",
            )
        )
        s.flush()
        k = kit(s, sub)
    assert k["copy"]["intro"] == c["intro"] and k["copy_stale"] is False
    reg = {r["channel"]: r for r in k["registered"]}
    assert reg["map360"]["diff"]["address"] == "consistent"
    assert reg["map360"]["diff"]["hours"] == "consistent"
    assert reg["map360"]["needs_fix"] == ["phone"]  # 条目电话和资料不一致 → 需纠错


def test_listing_kit_api_unknown_when_no_facts():
    from fastapi.testclient import TestClient

    from geo.api.app import app

    with session_scope() as s:
        sid = str(get_or_create_subject(s, "示例咖啡", None, "北京").id)
    with TestClient(app) as c:
        d = c.get(f"/api/subjects/{sid}/listing-kit").json()
    assert d["nap"]["address"] is None and set(d["nap"]["unknown"]) == {"address", "phone", "hours"}
    assert d["copy"] is None and d["job"] is None
