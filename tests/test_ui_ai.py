"""AI-fallback UI: валидация входа/решения, вызов VLM, observe и API-роуты."""
import os

import pytest

from mnema.core import ui_ai
from mnema.core.llm_client import LLMError


class FakeResp:
    def __init__(self, status_code=200, content="", payload=None):
        self.status_code = status_code
        self._content = content
        self._payload = payload
        self.text = "oops" if status_code >= 400 else "ok"

    def json(self):
        if self._payload is not None:
            return self._payload
        return {"choices": [{"message": {"content": self._content}}]}


@pytest.fixture()
def llm_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("LLM_MODEL", "vision-model")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VISION", "1")
    monkeypatch.setenv("UI_AI_VERIFY", "1")


def test_normalize_candidates_clips_and_dedupes():
    out = ui_ai.normalize_candidates([
        {"id": 1, "label": "x" * 500, "text": "t", "frame": "2", "extra": 1},
        {"id": 1, "label": "dup"},
        {"id": "bad"},
        {"id": 2, "label": "Join"},
    ])
    assert [c["id"] for c in out] == [1, 2]
    assert len(out[0]["label"]) == ui_ai.MAX_LABEL_CHARS
    assert out[0]["frame"] == 2
    assert "extra" not in out[0]


def test_normalize_images_rejects_bad_mime_and_oversize():
    with pytest.raises(ValueError):
        ui_ai.normalize_images([{"mime": "image/svg+xml", "b64": "AAAA"}], 4)
    with pytest.raises(ValueError):
        ui_ai.normalize_images([
            {"mime": "image/png", "b64": "A" * (ui_ai.MAX_IMAGE_B64_BYTES + 1)}
        ], 4)
    out = ui_ai.normalize_images([
        {"mime": "image/png", "b64": "AAAA"},
        {"mime": "image/jpeg", "b64": "BBBB"},
    ], 1)
    assert len(out) == 1 and out[0]["mime"] == "image/png"


def test_validate_decision_click_and_none():
    cands = ui_ai.normalize_candidates([{"id": 5, "label": "Join"}])
    ok = ui_ai.validate_decision(
        {"action": "click", "candidate_id": 5, "confidence": 0.9,
         "reason": "button"}, cands)
    assert ok["action"] == "click" and ok["candidate_id"] == 5
    assert ok["confidence"] == 0.9
    n = ui_ai.validate_decision({"action": "none"}, cands)
    assert n["action"] == "none" and n["candidate_id"] is None


def test_validate_decision_rejects_unknown_candidate_and_bad_action():
    cands = ui_ai.normalize_candidates([{"id": 5, "label": "Join"}])
    with pytest.raises(LLMError):
        ui_ai.validate_decision({"action": "click", "candidate_id": 99}, cands)
    with pytest.raises(LLMError):
        ui_ai.validate_decision({"action": "js_eval"}, cands)
    with pytest.raises(LLMError):
        ui_ai.validate_decision({"action": "fill", "candidate_id": 5,
                                 "value": ""}, cands)


def test_decide_disabled_and_llm_not_configured(monkeypatch):
    monkeypatch.setenv("UI_AI_FALLBACK", "0")
    r = ui_ai.decide_ui_action("prejoin", "join_meeting",
                               [{"id": 1, "label": "Join"}])
    assert r["action"] == "none" and r["reason"] == "ui_ai_disabled"
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("LLM_BASE_URL", "")
    r = ui_ai.decide_ui_action("prejoin", "join_meeting",
                               [{"id": 1, "label": "Join"}])
    assert r["action"] == "none" and r["reason"] == "llm_not_configured"


def test_decide_uses_vision_model_and_payload(llm_env, monkeypatch):
    calls = []
    monkeypatch.setenv("UI_AI_VISION_MODEL", "vlm-1")

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json, timeout))
        return FakeResp(content='```json\n{"action":"click",'
                               '"candidate_id":1,"confidence":0.8,'
                               '"reason":"join"}\n```')

    monkeypatch.setattr(ui_ai.httpx, "post", fake_post)
    r = ui_ai.decide_ui_action(
        "prejoin", "join_meeting",
        [{"id": 1, "label": "Join", "role": "button"}],
        [{"mime": "image/png", "b64": "AAAA"}],
    )
    assert r["action"] == "click" and r["candidate_id"] == 1
    assert r["model"] == "vlm-1" and r["vision"] is True
    url, payload, timeout = calls[0]
    assert url == "http://llm.local/v1/chat/completions"
    assert payload["model"] == "vlm-1"
    assert payload["max_tokens"] == 200
    assert timeout == 8.0
    user_msg = payload["messages"][1]
    assert isinstance(user_msg["content"], list)
    assert any(part.get("type") == "image_url"
               for part in user_msg["content"] if isinstance(part, dict))


def test_decide_retries_text_when_vision_rejected(llm_env, monkeypatch):
    models = []

    def fake_post(url, headers=None, json=None, timeout=None):
        models.append(json["model"])
        if len(models) == 1:
            return FakeResp(status_code=400)
        return FakeResp(content='{"action":"click","candidate_id":2}')

    monkeypatch.setenv("UI_AI_VISION_MODEL", "text-only")
    monkeypatch.setenv("UI_AI_MODEL", "text-model")
    monkeypatch.setattr(ui_ai.httpx, "post", fake_post)
    r = ui_ai.decide_ui_action(
        "prejoin", "join_meeting",
        [{"id": 2, "label": "Join"}],
        [{"mime": "image/png", "b64": "AAAA"}],
    )
    assert r["action"] == "click" and r["candidate_id"] == 2
    assert r["vision"] is False
    assert models == ["text-only", "text-model"]


def test_observe_joined_requires_joined_state(llm_env, monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp(content='{"ok":true,"state":"prejoin","confidence":0.9}')

    monkeypatch.setattr(ui_ai.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False and r["state"] == "prejoin"
    assert r["vision"] is True


def test_observe_prejoin_blocker_and_skipped(llm_env, monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp(content='{"ok":false,"state":"captcha","confidence":0.8}')

    monkeypatch.setattr(ui_ai.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen("prejoin", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False and r["state"] == "captcha"

    monkeypatch.setenv("UI_AI_VERIFY", "0")
    r2 = ui_ai.observe_ui_screen("joined", [])
    assert r2["ok"] is True and r2["skipped"] is True
    assert r2["reason"] == "ui_ai_verify_disabled"


def test_observe_unknown_expectation_raises(llm_env):
    with pytest.raises(ValueError):
        ui_ai.observe_ui_screen("nonsense", [])


# --- API-роуты (внутренняя авторизация + ошибки) ---------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    from sqlalchemy import StaticPool, create_engine
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def test_internal_ui_ai_route_auth_and_not_configured(client, monkeypatch):
    monkeypatch.setenv("API_TOKEN", "operator-token")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    body = {"scene": "prejoin", "goal": "join_meeting",
            "candidates": [{"id": 1, "label": "Join"}], "images": []}
    r = client.post("/api/internal/ui-ai/decide", json=body)
    assert r.status_code == 401
    r = client.post("/api/internal/ui-ai/decide", json=body,
                    headers={"X-API-Key": "operator-token"})
    assert r.status_code == 401
    r = client.post("/api/internal/ui-ai/decide", json=body,
                    headers={"X-API-Key": "internal-token"})
    assert r.status_code == 200
    assert r.json()["action"] == "none"
    assert r.json()["reason"] == "llm_not_configured"


def test_internal_ui_ai_route_validation_and_llm_error(client, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("UI_AI_FALLBACK", "0")
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "nonsense", "images": []})
    assert r.status_code == 400
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VERIFY", "0")
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "joined", "images": []})
    assert r.status_code == 200
    assert r.json()["skipped"] is True

    def boom(*a, **k):
        return FakeResp(status_code=500)
    monkeypatch.setenv("UI_AI_VERIFY", "1")
    monkeypatch.setattr(ui_ai.httpx, "post", boom)
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "joined", "images": []})
    assert r.status_code == 502
