"""Подбор сохранённого пресета по самой встрече (ссылка / число / PMN)."""
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-pmatch.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # noqa: F401 — регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from mnema.core import preset_match
    preset_match.clear_cache()
    yield engine
    preset_match.clear_cache()


def _add(title, link):
    from mnema.core.presets_api import add_preset
    return add_preset(title=title, meeting_link=link)


def test_match_by_direct_link(db):
    from mnema.core.preset_match import preset_join_for_meeting
    _add("Gold", "https://us06web.zoom.us/j/222333444?pwd=goldpw")
    matched = preset_join_for_meeting(
        "222333444", "https://us06web.zoom.us/j/222333444?pwd=other")
    assert matched is not None
    link, pwd, title = matched
    assert link == "https://us06web.zoom.us/j/222333444"
    assert pwd == "goldpw"
    assert title == "Gold"


def test_match_by_direct_meeting_id(db):
    from mnema.core.preset_match import preset_join_for_meeting
    _add("Silver", "https://us06web.zoom.us/j/555666777?pwd=silverpw")
    matched = preset_join_for_meeting("555666777", None)
    assert matched == ("https://us06web.zoom.us/j/555666777", "silverpw",
                       "Silver")


def test_match_pmn_link_by_numeric_id(db, monkeypatch):
    """Числовой id job совпадает с PMN-пресетом после резолва /my/ -> /j/."""
    from mnema.core import preset_match
    _add("VIP", "https://us06web.zoom.us/my/corp.vip?pwd=vippw")
    monkeypatch.setattr(preset_match, "resolve_pmn_meeting_id",
                        lambda link, **kw: "9662572906")
    matched = preset_match.preset_join_for_meeting(
        "9662572906", "https://us06web.zoom.us/j/9662572906")
    assert matched == ("https://us06web.zoom.us/my/corp.vip", "vippw", "VIP")


def test_no_match_returns_none(db, monkeypatch):
    from mnema.core import preset_match
    _add("VIP", "https://us06web.zoom.us/my/corp.vip?pwd=vippw")
    monkeypatch.setattr(preset_match, "resolve_pmn_meeting_id",
                        lambda link, **kw: "111111111")
    assert preset_match.preset_join_for_meeting(
        "9662572906", "https://us06web.zoom.us/j/9662572906") is None


def test_resolve_pmn_parses_redirect_and_caches(db, monkeypatch):
    from mnema.core import preset_match

    class _Resp:
        headers = {"location": "https://us06web.zoom.us/j/9662572906?x=1"}
        text = ""

    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(preset_match.httpx, "get", fake_get)
    link = "https://us06web.zoom.us/my/corp.vip"
    assert preset_match.resolve_pmn_meeting_id(link) == "9662572906"
    assert preset_match.resolve_pmn_meeting_id(link) == "9662572906"
    assert calls == [link]


def test_resolve_pmn_failure_returns_none(db, monkeypatch):
    import httpx
    from mnema.core import preset_match

    def boom(url, **kwargs):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(preset_match.httpx, "get", boom)
    assert preset_match.resolve_pmn_meeting_id(
        "https://us06web.zoom.us/my/corp.vip") is None
