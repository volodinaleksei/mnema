"""AI-fallback UI: валидация входа/решения, вызов VLM, observe и API-роуты."""
import json

import pytest

from mnema.core import llm_client as lc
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
    monkeypatch.setenv("UI_AI_MAX_IMAGES", "4")
    monkeypatch.setenv("UI_AI_TIMEOUT_S", "8")
    monkeypatch.setattr(lc, "_ollama_base", lambda: None)
    monkeypatch.setattr(lc, "_THINK_REJECTED", False)


def test_normalize_candidates_clips_and_dedupes():
    out = ui_ai.normalize_candidates([
        {"id": 1, "label": "x" * 500, "text": "t", "frame": "2", "extra": 1},
        {"id": 1, "label": "dup"},
        {"id": "bad"},
        {"id": 2, "label": "Join", "type": "submit"},
    ])
    assert [c["id"] for c in out] == [1, 2]
    assert len(out[0]["label"]) == ui_ai.MAX_LABEL_CHARS
    assert out[0]["frame"] == 2
    assert out[1]["type"] == "submit"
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
    # Валидируются и элементы сверх лимита / при max_images=0.
    with pytest.raises(ValueError):
        ui_ai.normalize_images([
            {"mime": "image/png", "b64": "AAAA"},
            {"mime": "image/svg+xml", "b64": "BBBB"},
        ], 1)
    with pytest.raises(ValueError):
        ui_ai.normalize_images([{"mime": "image/svg+xml", "b64": "AAAA"}], 0)


def test_validate_decision_click_and_none():
    cands = ui_ai.normalize_candidates([{"id": 5, "label": "Join"}])
    ok = ui_ai.validate_decision(
        {"action": "click", "candidate_id": 5, "confidence": 0.9,
         "reason": "button"}, cands, goal="join_meeting")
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


def test_validate_decision_rejects_bool_and_fractional_candidate_id():
    cands = ui_ai.normalize_candidates([{"id": 1, "label": "Join"}])
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "click", "candidate_id": True}, cands, goal="join_meeting")
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "click", "candidate_id": 1.5}, cands, goal="join_meeting")
    ok = ui_ai.validate_decision(
        {"action": "click", "candidate_id": 1.0}, cands, goal="join_meeting")
    assert ok["candidate_id"] == 1


def test_validate_decision_server_checks_all_label_fields():
    cands = ui_ai.normalize_candidates([
        {"id": 1, "label": "Leave", "text": "End meeting for all"},
        {"id": 2, "label": "Mute", "text": "Unmute my microphone"},
    ])
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "click", "candidate_id": 1}, cands, goal="leave_meeting")
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "click", "candidate_id": 2}, cands, goal="mute_mic")
    ok = ui_ai.validate_decision(
        {"action": "click", "candidate_id": 1}, cands, goal="confirm_leave")
    assert ok["candidate_id"] == 1


def test_validate_decision_trusted_fill_value_overrides_model():
    cands = ui_ai.normalize_candidates([
        {"id": 1, "tag": "input", "type": "text", "role": "textbox"},
    ])
    ok = ui_ai.validate_decision(
        {"action": "fill", "candidate_id": 1, "value": "Hacked"},
        cands, goal="fill_name", trusted_value="Mnema Bot")
    assert ok["value"] == "Mnema Bot"
    ok2 = ui_ai.validate_decision(
        {"action": "fill", "candidate_id": 1, "value": ""},
        cands, goal="fill_name", trusted_value="Mnema Bot")
    assert ok2["value"] == "Mnema Bot"
    button = ui_ai.normalize_candidates(
        [{"id": 2, "tag": "button", "role": "button", "label": "Name"}])
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "fill", "candidate_id": 2, "value": "x"},
            button, goal="fill_name", trusted_value="Mnema Bot")
    join_input = ui_ai.normalize_candidates(
        [{"id": 3, "tag": "input", "type": "text", "label": "Join"}])
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "fill", "candidate_id": 3, "value": "x"},
            join_input, goal="join_meeting")


def test_validate_decision_fill_requires_trusted_value():
    """Аудит 12.2026: без доверенного значения от вызывающей стороны fill
    отклоняется — значение, авторство которого модель, недоверенный ввод
    (инъекция из страницы/стенограммы могла бы подставить строку)."""
    cands = ui_ai.normalize_candidates([
        {"id": 1, "tag": "input", "type": "text", "role": "textbox"},
    ])
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "fill", "candidate_id": 1, "value": "Hacked"},
            cands, goal="fill_name")
    # пустое trusted-значение не спасает: нужен непустой value вызова
    with pytest.raises(LLMError):
        ui_ai.validate_decision(
            {"action": "fill", "candidate_id": 1, "value": "Hacked"},
            cands, goal="fill_name", trusted_value="   ")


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


def test_decide_invalid_images_rejected_even_when_disabled(monkeypatch):
    monkeypatch.setenv("UI_AI_FALLBACK", "0")
    monkeypatch.setenv("UI_AI_VISION", "0")
    with pytest.raises(ValueError):
        ui_ai.decide_ui_action(
            "prejoin", "join_meeting", [{"id": 1, "label": "Join"}],
            [{"mime": "image/svg+xml", "b64": "AAAA"}])


def test_decide_uses_vision_model_and_payload(llm_env, monkeypatch):
    calls = []
    monkeypatch.setenv("UI_AI_VISION_MODEL", "vlm-1")

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json, timeout))
        return FakeResp(content='```json\n{"action":"click",'
                               '"candidate_id":1,"confidence":0.8,'
                               '"reason":"join"}\n```')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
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
    assert payload["think"] is False
    assert timeout == 8.0
    user_msg = payload["messages"][1]
    assert isinstance(user_msg["content"], list)
    assert any(part.get("type") == "image_url"
               for part in user_msg["content"] if isinstance(part, dict))


def test_decide_fill_name_sends_and_uses_trusted_value(llm_env, monkeypatch):
    sent = []
    monkeypatch.setenv("UI_AI_VISION", "0")

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        return FakeResp(content='{"action":"fill","candidate_id":1,'
                               '"value":"Invented"}')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.decide_ui_action(
        "prejoin", "fill_name",
        [{"id": 1, "tag": "input", "type": "text", "role": "textbox"}],
        [], value="Mnema Bot")
    assert r["action"] == "fill" and r["value"] == "Mnema Bot"
    payload = json.loads(sent[0]["messages"][1]["content"])
    assert payload["value"] == "Mnema Bot"
    assert "value" in payload["instruction"]


def test_decide_retries_text_when_vision_rejected(llm_env, monkeypatch):
    models = []

    def fake_post(url, headers=None, json=None, timeout=None):
        models.append(json["model"])
        if len(models) == 1:
            return FakeResp(status_code=400)
        return FakeResp(content='{"action":"click","candidate_id":2}')

    monkeypatch.setenv("UI_AI_VISION_MODEL", "text-only")
    monkeypatch.setenv("UI_AI_MODEL", "text-model")
    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.decide_ui_action(
        "prejoin", "join_meeting",
        [{"id": 2, "label": "Join"}],
        [{"mime": "image/png", "b64": "AAAA"}],
    )
    assert r["action"] == "click" and r["candidate_id"] == 2
    assert r["vision"] is False
    assert models == ["text-only", "text-model"]


@pytest.mark.parametrize("status", [401, 429, 500])
def test_decide_does_not_retry_text_on_non_image_errors(
        llm_env, monkeypatch, status):
    models = []

    def fake_post(url, headers=None, json=None, timeout=None):
        models.append(json["model"])
        return FakeResp(status_code=status)

    monkeypatch.setenv("UI_AI_VISION_MODEL", "text-only")
    monkeypatch.setenv("UI_AI_MODEL", "text-model")
    monkeypatch.setattr(lc.httpx, "post", fake_post)
    with pytest.raises(LLMError):
        ui_ai.decide_ui_action(
            "prejoin", "join_meeting",
            [{"id": 2, "label": "Join"}],
            [{"mime": "image/png", "b64": "AAAA"}],
        )
    assert models == ["text-only"]


def test_decide_content_null_is_llm_error(llm_env, monkeypatch):
    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(payload={
            "choices": [{"message": {"content": None}}]}))
    with pytest.raises(LLMError):
        ui_ai.decide_ui_action(
            "prejoin", "join_meeting",
            [{"id": 1, "label": "Join"}],
        )


def test_decide_timeout_budget_covers_retry(llm_env, monkeypatch):
    timeouts = []

    def fake_post(url, headers=None, json=None, timeout=None):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            return FakeResp(status_code=400)
        return FakeResp(content='{"action":"click","candidate_id":2}')

    monkeypatch.setenv("UI_AI_VISION_MODEL", "text-only")
    monkeypatch.setenv("UI_AI_MODEL", "text-model")
    monkeypatch.setattr(lc.httpx, "post", fake_post)
    ui_ai.decide_ui_action(
        "prejoin", "join_meeting",
        [{"id": 2, "label": "Join"}],
        [{"mime": "image/png", "b64": "AAAA"}], timeout_s=8.0)
    assert timeouts[0] == 8.0
    assert 0 < timeouts[1] <= 8.0


def test_observe_joined_requires_joined_state(llm_env, monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp(content='{"ok":true,"state":"prejoin","confidence":0.9}')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False and r["state"] == "prejoin"
    assert r["vision"] is True


def test_observe_prejoin_blocker_and_skipped(llm_env, monkeypatch):
    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp(content='{"ok":false,"state":"captcha","confidence":0.8}')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen("prejoin", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False and r["state"] == "captcha"

    monkeypatch.setenv("UI_AI_VERIFY", "0")
    r2 = ui_ai.observe_ui_screen("joined", [])
    assert r2["ok"] is True and r2["skipped"] is True
    assert r2["reason"] == "ui_ai_verify_disabled"


def test_observe_prejoin_unknown_fail_closed(llm_env, monkeypatch):
    """Аудит 12.2026: prejoin fail-closed, как joined — self-reported
    ok=True при state=unknown больше не проходит."""
    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(content='{"ok":true,"state":"unknown",'
                                         '"confidence":0.9}'))
    r = ui_ai.observe_ui_screen(
        "prejoin", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False and r["state"] == "unknown"

    # штатный pre-join по-прежнему подтверждается
    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(content='{"ok":true,"state":"prejoin"}'))
    r2 = ui_ai.observe_ui_screen(
        "prejoin", [{"mime": "image/png", "b64": "AAAA"}])
    assert r2["ok"] is True and r2["state"] == "prejoin"


def test_observe_skips_without_image_or_vision(llm_env, monkeypatch):
    calls = []

    def fake_post(*a, **k):
        calls.append(1)
        return FakeResp(content='{"ok":true,"state":"joined"}')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen("joined", [])
    assert r["skipped"] is True and r["reason"] == "no_images"
    assert calls == []

    monkeypatch.setenv("UI_AI_VISION", "0")
    r2 = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r2["skipped"] is True and r2["reason"] == "vision_disabled"
    assert calls == []


def test_observe_vision_rejected_skips_without_text_retry(
        llm_env, monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json)
        return FakeResp(status_code=400)

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["skipped"] is True and r["reason"] == "vision_rejected"
    assert len(calls) == 1


def test_observe_strict_ok_and_explicit_false(llm_env, monkeypatch):
    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(content='{"ok":"false","state":"joined"}'))
    r = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r["ok"] is False

    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(content='{"ok":false,"state":"joined"}'))
    r2 = ui_ai.observe_ui_screen(
        "joined", [{"mime": "image/png", "b64": "AAAA"}])
    assert r2["ok"] is False


def test_observe_unknown_expectation_raises(llm_env):
    with pytest.raises(ValueError):
        ui_ai.observe_ui_screen("nonsense", [])


def test_effective_config_reflects_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("LLM_MODEL", "base-model")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VERIFY", "1")
    monkeypatch.setenv("UI_AI_VISION", "1")
    monkeypatch.setenv("UI_AI_MODEL", "")
    monkeypatch.setenv("UI_AI_VISION_MODEL", "vlm-1")
    monkeypatch.setenv("UI_AI_TIMEOUT_S", "6")
    monkeypatch.setenv("UI_AI_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("UI_AI_MAX_IMAGES", "2")
    cfg = ui_ai.effective_ui_ai_config()
    assert cfg["fallback"] is True and cfg["verify"] is True
    assert cfg["vision"] is True
    assert cfg["timeout_s"] == 6.0
    assert cfg["max_attempts"] == 3 and cfg["max_images"] == 2
    assert cfg["model"] == "base-model"
    assert cfg["vision_model"] == "vlm-1"
    assert cfg["llm_configured"] is True


def test_ui_ai_settings_registered_in_specs_and_validated():
    from mnema.core import settings
    for key in ("UI_AI_FALLBACK", "UI_AI_VERIFY", "UI_AI_VISION",
                "UI_AI_MODEL", "UI_AI_VISION_MODEL", "UI_AI_TIMEOUT_S",
                "UI_AI_MAX_ATTEMPTS", "UI_AI_MAX_IMAGES"):
        spec = settings.SPEC_INDEX[key]
        assert spec.group == "llm"
        assert spec.reload == "hot"
    assert settings.normalize(settings.SPEC_INDEX["UI_AI_FALLBACK"], "on") == "1"
    assert settings.normalize(settings.SPEC_INDEX["UI_AI_VISION"], "off") == "0"
    with pytest.raises(ValueError):
        settings.normalize(settings.SPEC_INDEX["UI_AI_TIMEOUT_S"], "0")
    with pytest.raises(ValueError):
        settings.normalize(settings.SPEC_INDEX["UI_AI_MAX_IMAGES"], "9")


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


def test_internal_ui_ai_config_route_auth_and_web_overlay(client, monkeypatch):
    from mnema.core import settings
    monkeypatch.setenv("API_TOKEN", "operator-token")
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("LLM_MODEL", "base-model")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VISION", "0")
    monkeypatch.setenv("UI_AI_VERIFY", "0")
    r = client.get("/api/internal/ui-ai/config")
    assert r.status_code == 401
    r = client.get("/api/internal/ui-ai/config",
                   headers={"X-API-Key": "operator-token"})
    assert r.status_code == 401
    r = client.get("/api/internal/ui-ai/config",
                   headers={"X-API-Key": "internal-token"})
    assert r.status_code == 200
    first = r.json()
    assert first["fallback"] is True and first["vision"] is False
    assert first["verify"] is False
    assert first["model"] == "base-model"
    assert first["llm_configured"] is True

    settings.apply(values={
        "UI_AI_FALLBACK": "0",
        "UI_AI_VISION": "1",
        "UI_AI_VERIFY": "1",
        "UI_AI_MODEL": "ui-model",
        "UI_AI_VISION_MODEL": "ui-vision",
        "UI_AI_TIMEOUT_S": "5",
        "UI_AI_MAX_ATTEMPTS": "1",
        "UI_AI_MAX_IMAGES": "2",
    }, actor="test")
    settings.refresh()
    r2 = client.get("/api/internal/ui-ai/config",
                    headers={"X-API-Key": "internal-token"})
    assert r2.status_code == 200
    second = r2.json()
    assert second["fallback"] is False
    assert second["vision"] is True and second["verify"] is True
    assert second["model"] == "ui-model"
    assert second["vision_model"] == "ui-vision"
    assert second["timeout_s"] == 5.0
    assert second["max_attempts"] == 1 and second["max_images"] == 2


def test_internal_ui_ai_route_validation_and_llm_error(client, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("UI_AI_FALLBACK", "0")
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "nonsense", "images": []})
    assert r.status_code == 400
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "joined",
        "images": [{"mime": "image/svg+xml", "b64": "AAAA"}]})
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
    monkeypatch.setenv("UI_AI_VISION", "1")
    monkeypatch.setattr(lc, "_ollama_base", lambda: None)
    monkeypatch.setattr(lc, "_THINK_REJECTED", False)
    monkeypatch.setattr(lc.httpx, "post", boom)
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "joined",
        "images": [{"mime": "image/png", "b64": "AAAA"}]})
    assert r.status_code == 502


def test_internal_ui_ai_route_null_content_returns_502(client, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VERIFY", "1")
    monkeypatch.setenv("UI_AI_VISION", "1")
    monkeypatch.setattr(lc, "_ollama_base", lambda: None)
    monkeypatch.setattr(lc, "_THINK_REJECTED", False)
    monkeypatch.setattr(
        lc.httpx, "post",
        lambda *a, **k: FakeResp(payload={
            "choices": [{"message": {"content": None}}]}))
    r = client.post("/api/internal/ui-ai/observe", json={
        "expectation": "joined",
        "images": [{"mime": "image/png", "b64": "AAAA"}]})
    assert r.status_code == 502


def test_internal_ui_ai_route_passes_value_and_caps_lists(
        client, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.local/v1")
    monkeypatch.setenv("UI_AI_FALLBACK", "1")
    monkeypatch.setenv("UI_AI_VISION", "0")
    monkeypatch.setattr(lc, "_ollama_base", lambda: None)
    monkeypatch.setattr(lc, "_THINK_REJECTED", False)

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeResp(content='{"action":"fill","candidate_id":1,'
                               '"value":"Hacked"}')

    monkeypatch.setattr(lc.httpx, "post", fake_post)
    r = client.post("/api/internal/ui-ai/decide", json={
        "scene": "prejoin", "goal": "fill_name", "value": "Mnema Bot",
        "candidates": [{"id": 1, "tag": "input", "type": "text",
                        "role": "textbox"}],
        "images": []})
    assert r.status_code == 200
    assert r.json()["value"] == "Mnema Bot"

    many = [{"id": i, "label": "Join"} for i in range(61)]
    r2 = client.post("/api/internal/ui-ai/decide", json={
        "scene": "prejoin", "goal": "join_meeting",
        "candidates": many, "images": []})
    assert r2.status_code == 422

    r3 = client.post("/api/internal/ui-ai/decide", json={
        "scene": "prejoin", "goal": "join_meeting",
        "candidates": [{"id": True, "label": "Join"}], "images": []})
    assert r3.status_code == 422
