"""Fresh fixture data only. Subject creation, upload contracts and query budget."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from geo.api.app import app
from geo.content import media
from geo.storage.db import engine, session_scope
from geo.storage.models import Subject
from geo.subjects.service import add_knowledge, get_or_create_subject

from .test_product_api import clean  # noqa: F401


@pytest.fixture
def subject_api():
    with session_scope() as s:
        sid = get_or_create_subject(s, "Fixture").id
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, f"/api/subjects/{sid}"


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "k" * 33),
        ("region", "r" * 65),
        ("name", "bad\x00name"),
        ("website", "https://"),
        ("website", "https://fixture.test/" + "x" * 240),
        ("website", "https://a@fixture.test/"),
    ],
)
def test_invalid_subject_is_user_correctable(field, value, subject_api):
    c, _ = subject_api
    response = c.post("/api/subjects", json={"name": "catalog", field: value})
    assert response.status_code == 422


@pytest.mark.parametrize(
    "field,value",
    [
        ("category", ""),
        ("category", "q" * 33),
        ("title", "t" * 201),
        ("content", " \n"),
        ("content", "x\x00"),
    ],
)
def test_bad_facts_are_not_written(field, value, subject_api):
    c, path = subject_api
    r = c.post(
        path + "/knowledge",
        json={"category": "other", "title": "Title", "content": "Text", field: value},
    )
    assert r.status_code == 422
    assert c.get(path + "/knowledge").json() == []


def test_header_list_uses_constant_read_count(subject_api):
    c, _ = subject_api
    with session_scope() as s:
        for i in range(12):
            sub = get_or_create_subject(s, f"Test {i}")
            old = add_knowledge(s, sub.id, "other", "old", "old", "staff_import")
            add_knowledge(s, sub.id, "other", "new", "new", "user_correction", supersedes=old.id)
    calls = []

    def observe(*args):
        calls.append(args[2].split()[0])

    event.listen(engine(), "before_cursor_execute", observe)
    try:
        rows = c.get("/api/subjects").json()
    finally:
        event.remove(engine(), "before_cursor_execute", observe)
    assert len(rows) == 13 and sum(row["knowledge_count"] for row in rows) == 12
    assert calls.count("SELECT") == 1


def test_parallel_duplicate_subject_returns_conflict_and_preserves_first_fields(subject_api):
    c, _ = subject_api
    gate = Barrier(5)

    def send(i):
        gate.wait(timeout=5)
        return c.post("/api/subjects", json={"name": "Simultaneous", "region": f"City {i}"})

    with ThreadPoolExecutor(max_workers=5) as pool:
        replies = list(pool.map(send, range(5)))
    assert sorted(r.status_code for r in replies) == [200, 409, 409, 409, 409]
    winner = next(r.json() for r in replies if r.status_code == 200)
    with session_scope() as s:
        assert (
            s.scalars(select(Subject).where(Subject.name == "Simultaneous")).one().region
            == winner["region"]
        )


@pytest.mark.parametrize(
    "data", ["", "123!", "!!!!YWJj", "file,YWJj", "图", "data:text/plain;base64,YWJj"]
)
def test_bad_encoding_is_rejected_before_media_store(data, subject_api, monkeypatch):
    c, path = subject_api

    def forbidden(*args):
        raise AssertionError("must not reach store")

    monkeypatch.setattr(media, "store", forbidden)
    r = c.post(path + "/media", json={"data_b64": data})
    assert r.status_code == 422 and "base64" in r.text


def test_media_size_is_checked_before_decode(subject_api, monkeypatch):
    import base64

    c, path = subject_api
    monkeypatch.setattr(media, "MAX_BYTES", 6)
    monkeypatch.setattr(base64, "b64decode", lambda *a, **k: pytest.fail("decoded"))
    r = c.post(path + "/media", json={"data_b64": "QUJD" * 4})
    assert r.status_code == 413 and "QUJD" not in r.text


def test_media_body_stream_limit_even_on_extra_json(subject_api, monkeypatch):
    c, path = subject_api
    monkeypatch.setattr(media, "MAX_BYTES", 6)
    parts = [b'{"unused":"', b"x" * 20000, b'","data_b64":"YWJj"}']
    r = c.post(path + "/media", content=iter(parts), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and "xxxx" not in r.text


def test_valid_media_data_and_missing_file_status(subject_api, monkeypatch):
    import base64
    import io

    from PIL import Image

    c, path = subject_api
    buffer = io.BytesIO()
    Image.new("RGB", (500, 400), "navy").save(buffer, "PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    for payload in [encoded, "data:image/png;base64," + encoded]:
        r = c.post(path + "/media", json={"data_b64": payload, "use": "logo"})
        assert r.status_code == 200
        url = r.json()["url"]
        assert c.get(url).status_code == 200

    def rejected(_):
        raise FileNotFoundError

    monkeypatch.setattr(media, "file_of", rejected)
    assert c.get(url).status_code == 404
