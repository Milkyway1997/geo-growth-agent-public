"""素材库：对象的真实图片（官网自有图片只读抓取、负责人上传/提供）。图文内容只从这里选图，系统不生成“实拍”。

文件存 runtime/media/<subject_id>/<sha>.jpg（不进 git）。WebP/PNG 照片统一转 JPEG（平台上传兼容），
带透明的 PNG（logo）保留 PNG。太小的图（图标、装饰）不收。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from geo.knowledge.public_http import fetch_page, same_site, site_client
from geo.storage.models import MediaAsset, Subject

MEDIA_DIR = Path(
    os.environ.get("GEO_MEDIA_DIR", Path(__file__).resolve().parents[3] / "runtime" / "media")
)
MIN_BYTES, MAX_BYTES, MIN_SIDE = 8_000, 12_000_000, 320
MAX_PIXELS = 25_000_000
UA = "GEO-Agent/0.1 (site-reader)"
USES = ("cover", "space", "equipment", "process", "people", "product", "logo", "other")

_USE_HINTS = [
    ("logo", r"^\s*(品牌)?(logo|标识|商标)|/logo[^/]*$"),
    (
        "equipment",
        r"mic|话筒|麦|neve|ssl|rack|设备|console|调音|母带|u87|监听|机架|仪器|配电|变压器|柜",
    ),
    ("space", r"room|studio|空间|录音室|大厅|环境|店内|门店|室内|厂房|现场|wide|live"),
    ("product", r"product|产品|饮品|咖啡|蛋糕|菜品|menu"),
    ("people", r"team|staff|团队|老师|录音师|工程师"),
    ("process", r"process|流程|施工|安装|作业"),
]


CONTACT_IMG = re.compile(r"二维码|qr[-_ ]?code|wechat-qr|微信号|联系方式|电话", re.IGNORECASE)


def guess_use(text: str) -> str:
    t = (text or "").lower()
    for use, pat in _USE_HINTS:
        if re.search(pat, t, re.IGNORECASE):
            return use
    return "other"


class _TooLarge(ValueError):
    pass


def _clean_jpeg(data: bytes, im) -> bytes:
    """使用 Pillow 已识别的 APP1、APP13 和 COM 段移除 EXIF/XMP/IPTC/注释。保留方向，不重压像素。"""
    from PIL import Image

    markers = {"APP1": b"\xff\xe1", "APP13": b"\xff\xed", "COM": b"\xff\xfe"}
    parts, cursor = [], 0
    for name, payload in im.applist:
        if name not in markers:
            continue
        packet = markers[name] + (len(payload) + 2).to_bytes(2, "big") + payload
        start = data.find(packet, cursor)
        if start < 0:
            raise ValueError("JPEG 元数据不完整")
        parts.append(data[cursor:start])
        cursor = start + len(packet)
    if not parts:
        return data
    orientation = im.getexif().get(274)
    keep = b""
    if orientation in range(2, 9):
        exif = Image.Exif()
        exif[274] = orientation
        keep = exif.tobytes()
        parts.insert(1, markers["APP1"] + (len(keep) + 2).to_bytes(2, "big") + keep)
    cleaned = b"".join([*parts, data[cursor:]])
    with Image.open(io.BytesIO(cleaned)) as check:
        if any(
            name in markers and not (name == "APP1" and payload == keep)
            for name, payload in check.applist
        ):
            raise ValueError("JPEG 元数据未能清除")
    return cleaned


def _normalize(data: bytes) -> tuple[bytes, str, int, int]:
    """压缩文件与解码像素分别限额。透明图转 PNG，其他非 JPEG 图转 JPEG。"""
    from PIL import Image, ImageOps

    try:
        source = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError:
        raise _TooLarge from None
    with source:
        w, h = source.size
        if w * h > MAX_PIXELS or max(w, h) > 16_384:
            raise _TooLarge
        source.load()
        if source.format == "JPEG":
            return _clean_jpeg(data, source), "image/jpeg", w, h
        im = ImageOps.exif_transpose(source)
        w, h = im.size
        if im.mode == "P" and "transparency" in im.info:
            im = im.convert("RGBA")
        alpha = im.mode in ("RGBA", "LA") and im.getchannel("A").getextrema()[0] < 250
        im.info.clear()
        buf = io.BytesIO()
        if alpha:
            im.save(buf, "PNG")
            return buf.getvalue(), "image/png", w, h
        im.convert("RGB").save(buf, "JPEG", quality=90)
        return buf.getvalue(), "image/jpeg", w, h


def _source(value: str | None) -> str | None:
    try:
        url = urlsplit(value or "")
        if url.scheme in ("https", "http") and url.hostname and url.username is None:
            return url._replace(query="", fragment="").geturl()[:1024]
    except ValueError:
        pass
    return None


def _asset_path(subject_id: uuid.UUID, relative: str) -> Path:
    path = Path(relative)
    if len(path.parts) != 2 or path.is_absolute() or path.name == "..":
        raise FileNotFoundError("素材目录无效")
    try:
        matches = uuid.UUID(path.parts[0]) == subject_id
    except ValueError:
        matches = False
    target = MEDIA_DIR / path
    if not matches or target.parent.is_symlink() or target.is_symlink():
        raise FileNotFoundError("素材目录无效")
    return target


def store(
    s: Session,
    sub: Subject,
    data: bytes,
    source: str,
    caption: str = "",
    use: str | None = None,
    source_url: str | None = None,
    page_url: str | None = None,
) -> tuple[MediaAsset | None, str]:
    """sha256 保留导入文件的指纹。磁盘文件是清理后的图像，旧素材不会在重复导入时重写。"""
    if len(data) > MAX_BYTES:
        return None, "too_large"
    sha = hashlib.sha256(data).hexdigest()
    old = s.scalar(
        select(MediaAsset).where(MediaAsset.subject_id == sub.id, MediaAsset.sha256 == sha)
    )
    if old is not None:
        if caption and (not old.caption or source in ("import", "owner_upload")):
            old.caption = caption[:300]  # 人提供的说明优先于网页 alt
            if use in USES:
                old.use = use
        return old, "duplicate"
    try:
        body, ctype, w, h = _normalize(data)
    except _TooLarge:
        return None, "too_large"
    except Exception:  # noqa: BLE001 不是可识别的图片
        return None, "not_image"
    if len(body) > MAX_BYTES:
        return None, "too_large"
    u = use if use in USES else guess_use(caption) if caption else guess_use(source_url or "")
    if u == "other" and source_url:
        u = guess_use(source_url)
    if u != "logo" and (len(data) < MIN_BYTES or min(w or 0, h or 0) < MIN_SIDE):
        return None, "too_small"
    ext = "png" if ctype == "image/png" else "jpg"
    rel = f"{sub.id}/{sha[:20]}.{ext}"
    path = _asset_path(sub.id, rel)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
        tmp.write(body)
        tmp.close()
        os.replace(tmp.name, path)
    a = MediaAsset(
        subject_id=sub.id,
        source=source,
        source_url=_source(source_url),
        page_url=_source(page_url),
        file_path=rel,
        content_type=ctype,
        bytes=len(body),
        width=w,
        height=h,
        sha256=sha,
        caption=(caption or "")[:300],
        use=u,
        # 二维码/联系方式图默认不用于内容（多数平台不允许站外联系方式，负责人也要求不写联系方式）
        status="hidden" if CONTACT_IMG.search(f"{caption} {source_url or ''}") else "active",
    )
    s.add(a)
    s.flush()
    return a, "stored"


def collect_site_images(
    s: Session, sub: Subject, pages, client: httpx.Client | None = None, limit: int = 24
) -> dict:
    """从官网页面收图：只收本站域名下的图片（自有素材），只读 GET。"""
    with site_client(client, UA) as c:
        return _collect(s, sub, pages, c, limit)


def _collect(s: Session, sub: Subject, pages, c: httpx.Client, limit: int) -> dict:
    stats: dict[str, int] = {}
    tried = 0
    for pg in pages:
        for im in getattr(pg, "images", []) or []:
            if tried >= limit:
                break
            root = sub.website or pg.url
            if not same_site(root, im["src"]):
                stats["other_site"] = stats.get("other_site", 0) + 1
                continue
            if re.search(r"\.svg(\?|$)", im["src"], re.IGNORECASE):
                continue
            tried += 1
            try:
                r = fetch_page(c, root, im["src"], max_bytes=MAX_BYTES)
            except httpx.HTTPError:
                stats["fetch_failed"] = stats.get("fetch_failed", 0) + 1
                continue
            if r.status_code != 200:
                stats["fetch_failed"] = stats.get("fetch_failed", 0) + 1
                continue
            cap = im.get("alt") or ""
            if im.get("section") and im["section"] not in cap:
                cap = f"{cap}（{im['section']}）" if cap else im["section"]
            _a, why = store(s, sub, r.content, "official_site", cap, None, im["src"], pg.url)
            stats[why] = stats.get(why, 0) + 1
    return stats


def import_files(s: Session, sub: Subject, items: list[dict]) -> dict:
    """负责人/执行者提供的图片：[{path, caption, use}]。"""
    stats: dict[str, int] = {}
    for it in items:
        with Path(it["path"]).open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        _a, why = store(s, sub, data, "import", it.get("caption", ""), it.get("use"))
        stats[why] = stats.get(why, 0) + 1
    return stats


def assets(s: Session, subject_id, active_only: bool = True) -> list[MediaAsset]:
    q = select(MediaAsset).where(MediaAsset.subject_id == subject_id)
    if active_only:
        q = q.where(MediaAsset.status == "active")
    return list(s.scalars(q.order_by(MediaAsset.created_at)))


def asset_out(a: MediaAsset) -> dict:
    return {
        "id": str(a.id),
        "source": a.source,
        "source_url": _source(a.source_url),
        "caption": a.caption,
        "use": a.use,
        "width": a.width,
        "height": a.height,
        "content_type": a.content_type,
        "status": a.status,
        "url": f"/api/media/{a.id}/file",
    }


def file_of(a: MediaAsset) -> Path:
    return _asset_path(a.subject_id, a.file_path)


def image_fingerprint(path: str | Path) -> tuple[int, int] | None:
    """感知指纹 (dHash, aHash)：识别同一张图的不同裁切/分辨率，避免同篇图文两张几乎一样的图。"""
    try:
        from PIL import Image

        im = Image.open(path).convert("L")
    except Exception:  # noqa: BLE001 坏图/缺文件：不参与去重判断
        return None

    def bits(size: int) -> int:
        raw = list(im.resize((size, size)).tobytes())
        avg = sum(raw) / max(1, len(raw))
        out = 0
        for v in raw:
            out = (out << 1) | (1 if v > avg else 0)
        return out

    try:
        d_raw = list(im.resize((9, 8)).tobytes())
        d = 0
        for y in range(8):
            row = d_raw[y * 9 : (y + 1) * 9]
            for x in range(8):
                d = (d << 1) | (1 if row[x] > row[x + 1] else 0)
        return d, bits(8)
    except Exception:  # noqa: BLE001
        return None


def similar_images(a: MediaAsset | str | Path, b: MediaAsset | str | Path) -> bool:
    """两张图是否近似（同一场景/裁切）：dHash 与 aHash 都接近才判近似，阈值偏保守。"""
    try:
        pa = file_of(a) if isinstance(a, MediaAsset) else Path(a)
        pb = file_of(b) if isinstance(b, MediaAsset) else Path(b)
    except Exception:  # noqa: BLE001 单测里的假素材对象没有 file_path：不做近似判断
        return False
    fa, fb = image_fingerprint(pa), image_fingerprint(pb)
    if not fa or not fb:
        return False
    dh = (fa[0] ^ fb[0]).bit_count()
    ah = (fa[1] ^ fb[1]).bit_count()
    return dh <= 8 and ah <= 8
