"""No inherited company, URL, secrets or target permissions in a new checkout."""

import pytest

from geo.publish.targets import WriteRefused, load_target
from geo.subjects.bootstrap import SubjectSettings, configured_subject


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("NAME", "WEBSITE", "REGION"):
        monkeypatch.delenv(f"GEO_SUBJECT_{name}", raising=False)
    monkeypatch.delenv("GEO_TARGETS", raising=False)


def test_no_implicit_subject_or_website(monkeypatch):
    with pytest.raises(ValueError, match="GEO_SUBJECT_NAME"):
        configured_subject()
    assert load_target("subject_official").base_url == ""
    monkeypatch.setenv("GEO_SUBJECT_NAME", "  First example  ")
    assert configured_subject() == SubjectSettings("First example", None, None)
    with pytest.raises(ValueError, match="GEO_SUBJECT_WEBSITE"):
        configured_subject(require_website=True)


def test_explicit_site_remains_read_only(monkeypatch):
    monkeypatch.setenv("GEO_SUBJECT_NAME", "虚构对象")
    monkeypatch.setenv("GEO_SUBJECT_REGION", " 示例区 ")
    monkeypatch.setenv("GEO_SUBJECT_WEBSITE", "https://studio.example/")
    assert configured_subject(require_website=True) == SubjectSettings(
        "虚构对象", "https://studio.example/", "示例区"
    )
    target = load_target("subject_official")
    assert target.base_url == "https://studio.example"
    assert target.kind == "read_only" and target.production_write_enabled is False
    with pytest.raises(WriteRefused, match="unknown_target"):
        load_target("unregistered_site")


@pytest.mark.parametrize(
    "name, value",
    [
        ("NAME", "  "),
        ("NAME", "x" * 129),
        ("REGION", "x" * 65),
        ("WEBSITE", "file:///example"),
        ("WEBSITE", "https://name:password@studio.example"),
        ("WEBSITE", "https://studio.example/?token=hidden"),
        ("WEBSITE", "https://studio.example/ extra"),
        ("WEBSITE", "https://studio.example/" + "x" * 256),
    ],
)
def test_reject_invalid_settings_without_logging_values(monkeypatch, name, value):
    monkeypatch.setenv("GEO_SUBJECT_NAME", "Example")
    monkeypatch.setenv(f"GEO_SUBJECT_{name}", value)
    with pytest.raises(ValueError, match=f"GEO_SUBJECT_{name}") as error:
        configured_subject()
    assert value not in str(error.value)
