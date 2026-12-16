import pytest
from sqlalchemy import text

from geo.storage.db import engine, session_scope
from geo.subjects.inherit import CLEAR, resolve_profile, set_parent
from geo.subjects.service import get_or_create_subject


@pytest.fixture(autouse=True)
def clean():
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))


def test_inherit_replace_clear_and_only_shared_fields_flow():
    with session_scope() as s:
        parent = get_or_create_subject(s, "集团")
        parent.profile = {
            "shared_fields": ["brand_intro", "service_area"],
            "brand_intro": "集团介绍",
            "service_area": ["北京"],
            "business_hours": "9-18",
            "equipment": ["SSL"],
        }
        child = get_or_create_subject(s, "子对象")
        set_parent(s, child, parent.id)
        child.profile = {"service_area": ["天津"], "brand_intro": CLEAR}
        s.flush()
        r = resolve_profile(s, child)
        assert r["service_area"] == {
            "value": ["天津"],
            "source": str(child.id),
            "mode": "replace",
        }  # 列表替换，不合并
        assert r["brand_intro"]["mode"] == "clear" and r["brand_intro"]["value"] is None
        assert (
            "business_hours" not in r and "equipment" not in r
        )  # 未声明共享：营业时间/设备不自动带入
        child.profile = {}
        s.flush()
        r2 = resolve_profile(s, child)
        assert r2["brand_intro"] == {
            "value": "集团介绍",
            "source": str(parent.id),
            "mode": "inherit",
        }


def test_parent_validation():
    with session_scope() as s:
        a = get_or_create_subject(s, "A")
        with pytest.raises(ValueError):
            set_parent(s, a, a.id)
