"""测试用：给对象登记几张真实素材记录（图文渠道无图不发）。"""

import uuid

from geo.storage.models import MediaAsset


def give_media(s, sub, n: int = 3) -> list[MediaAsset]:
    out = []
    for i in range(n):
        a = MediaAsset(
            subject_id=sub.id,
            source="official_site",
            file_path=f"{sub.id}/t{i}.jpg",
            content_type="image/jpeg",
            bytes=50000,
            width=1200,
            height=800,
            sha256=uuid.uuid4().hex,
            caption=f"录音室实拍 {i}",
            use="space",
        )
        s.add(a)
        out.append(a)
    s.flush()
    return out
