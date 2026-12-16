"""Bounded synthetic images and an in-memory HTTP transport. No user files."""

import io
import uuid
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, PngImagePlugin
from sqlalchemy import select, text

from geo.content import media
from geo.publish import agent, package
from geo.storage.db import engine, session_scope
from geo.storage.models import ContentItem, ContentVersion, MediaAsset
from geo.subjects.service import get_or_create_subject


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(media, "MEDIA_DIR", tmp_path / "media")
    with engine().begin() as c:
        c.execute(text("TRUNCATE subject CASCADE"))
    with session_scope() as s:
        sub = get_or_create_subject(s, "云弦谷音乐工作室", "https://example.org", "北京")
        yield s, sub


def graphic():
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Description", "synthetic-note")
    buf = io.BytesIO()
    Image.new("RGBA", (48, 36), (18, 60, 90, 150)).save(buf, "PNG", pnginfo=meta)
    return buf.getvalue()


def photo(annotated):
    buf = io.BytesIO()
    opts = {}
    if annotated:
        exif = Image.Exif()
        exif[270] = "synthetic-note"
        exif[274] = 6
        opts.update(exif=exif, comment=b"synthetic-label")
    Image.linear_gradient("L").convert("RGB").save(buf, "JPEG", quality=93, **opts)
    return buf.getvalue()


@pytest.mark.parametrize("annotated", [False, True])
def test_jpeg_keeps_pixels_and_visual_orientation_without_personal_tags(annotated):
    original = photo(annotated)
    result, kind, _, _ = media._normalize(original)
    assert kind == "image/jpeg"
    assert b"synthetic-note" not in result and b"synthetic-label" not in result
    with Image.open(io.BytesIO(result)) as cleaned, Image.open(io.BytesIO(original)) as source:
        assert cleaned.tobytes() == source.tobytes()
        if annotated:
            assert dict(cleaned.getexif()) == {274: 6}
        else:
            assert result == original


def test_transparent_asset_keeps_alpha_but_not_annotations():
    raw = graphic()
    body, kind, w, h = media._normalize(raw)
    assert (kind, w, h) == ("image/png", 48, 36)
    with Image.open(io.BytesIO(body)) as image:
        assert image.getpixel((1, 1)) == (18, 60, 90, 150)
        assert "Description" not in image.info


def test_pixel_limit_precedes_decode(monkeypatch, world):
    s, sub = world
    raw = graphic()
    monkeypatch.setattr(media, "MAX_PIXELS", 100, raising=False)
    monkeypatch.setattr(
        PngImagePlugin.PngImageFile, "load", lambda *_: pytest.fail("pixel decoding attempted")
    )
    assert media.store(s, sub, raw, "owner_upload", use="logo") == (None, "too_large")


def test_output_byte_limit_applies_after_conversion(monkeypatch, world):
    s, sub = world
    raw = graphic()
    monkeypatch.setattr(media, "MAX_BYTES", len(raw))
    monkeypatch.setattr(media, "_normalize", lambda _: (raw + b"1", "image/png", 48, 36))
    assert media.store(s, sub, raw, "owner_upload", use="logo") == (None, "too_large")
    assert not media.MEDIA_DIR.exists()


def test_metadata_links_exclude_query_and_fragment_from_persistence_and_output(world):
    s, sub = world
    url = "https://example.org/logo.png?ticket=fixture#marker"
    row, why = media.store(
        s, sub, graphic(), "official_site", use="logo", source_url=url, page_url=url
    )
    assert why == "stored"
    assert row.source_url == row.page_url == "https://example.org/logo.png"
    assert media.file_of(row).is_file()
    row.source_url = url
    assert media.asset_out(row)["source_url"] == "https://example.org/logo.png"


def test_media_requires_matching_subject_directory(world, tmp_path):
    _, sub = world
    other = uuid.uuid4()
    item = SimpleNamespace(subject_id=sub.id, file_path=f"{other}/logo.png")
    with pytest.raises(FileNotFoundError):
        media.file_of(item)
    item.file_path = f"{sub.id}/logo.png"
    root = media.MEDIA_DIR / str(sub.id)
    root.mkdir(parents=True)
    (root / "logo.png").symlink_to(tmp_path / "other.png")
    with pytest.raises(FileNotFoundError):
        media.file_of(item)


def test_site_media_obeys_same_site_on_redirect_and_closes_only_owned_clients(world):
    s, sub = world
    fetched = []

    def transport(req):
        fetched.append(req.url.host)
        if req.url.path == "/image":
            return httpx.Response(302, headers={"Location": "https://cdn.example.org/logo.png"})
        return httpx.Response(200, content=graphic())

    page = SimpleNamespace(
        url=sub.website,
        images=[
            {"src": "https://example.org/image", "alt": "logo"},
            {"src": "https://www.example.org/logo.png", "alt": "logo"},
            {"src": "https://example.org/unused.png", "alt": "logo"},
        ],
    )
    with httpx.Client(transport=httpx.MockTransport(transport), follow_redirects=True) as client:
        stats = media.collect_site_images(s, sub, [page], client, limit=2)
        assert not client.is_closed
    assert fetched == ["example.org", "www.example.org"]
    assert stats == {"fetch_failed": 1, "stored": 1}
    assert len(s.scalars(select(MediaAsset)).all()) == 1


@pytest.mark.parametrize("stage", ["plan", "publish"])
def test_foreign_subject_asset_is_never_attached_to_a_package(world, stage):
    s, sub = world
    other = get_or_create_subject(s, "合成样本乙", "https://example.net", "测试")
    row, _ = media.store(s, other, graphic(), "owner_upload", "foreign image", use="logo")
    ref = {"asset_id": str(row.id), "slot": "cover"}
    if stage == "plan":
        selected, issues = package._package_images(s, sub, [ref], [], {}, {"min_images": 0})
        assert selected == [] and issues
    else:
        pack = {"ok": True, "content_version": 1, "images": [ref], "body": "demo", "title": "demo"}
        item = ContentItem(
            subject_id=sub.id, current_version=1, status="ready", brief={"packages": {"demo": pack}}
        )
        s.add(item)
        s.flush()
        s.add(ContentVersion(item_id=item.id, version=1, title="demo", body_html="demo"))
        s.flush()
        with pytest.raises(agent.AgentPublishError, match="image_missing"):
            agent._materials(s, item, "demo")


@pytest.mark.parametrize("approval", ["false", "yes", 1])
def test_package_approval_requires_an_explicit_boolean(world, approval):
    s, sub = world
    pack = {"ok": approval, "content_version": 1, "body": "demo", "title": "demo"}
    item = ContentItem(
        subject_id=sub.id, current_version=1, status="ready", brief={"packages": {"demo": pack}}
    )
    s.add(item)
    s.flush()
    s.add(ContentVersion(item_id=item.id, version=1, title="demo", body_html="demo"))
    s.flush()
    with pytest.raises(agent.AgentPublishError, match="package_not_ok"):
        agent._materials(s, item, "demo")


def test_missing_draft_is_blocked_even_with_a_valid_package_marker(world):
    s, sub = world
    pack = {"ok": True, "content_version": 1, "body": "demo", "title": "demo"}
    item = ContentItem(
        subject_id=sub.id, current_version=1, status="ready", brief={"packages": {"demo": pack}}
    )
    s.add(item)
    s.flush()
    with pytest.raises(agent.AgentPublishError, match="no_package"):
        agent._materials(s, item, "demo")
