"""Внутренний endpoint AI-fallback нажатия кнопок (вызывает только web-bot)."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

from ..core.llm_client import LLMError
from ..core.ui_ai import (
    MAX_CANDIDATES, MAX_IMAGE_B64_BYTES, MAX_IMAGES_HARD, MAX_LABEL_CHARS,
    MAX_VALUE_CHARS, decide_ui_action, effective_ui_ai_config,
    observe_ui_screen,
)

router = APIRouter()


class UiCandidateIn(BaseModel):
    id: StrictInt
    role: str = Field("", max_length=40)
    label: str = Field("", max_length=MAX_LABEL_CHARS)
    text: str = Field("", max_length=MAX_LABEL_CHARS)
    tag: str = Field("", max_length=20)
    type: str = Field("", max_length=20)
    frame: int = 0


class UiImageIn(BaseModel):
    mime: str = Field("image/png", max_length=40)
    b64: str = Field(..., max_length=MAX_IMAGE_B64_BYTES)


class UiAiDecideIn(BaseModel):
    scene: str = Field(..., max_length=40)
    goal: str = Field(..., max_length=40)
    candidates: list[UiCandidateIn] = Field(default_factory=list,
                                            max_length=MAX_CANDIDATES)
    images: list[UiImageIn] = Field(default_factory=list,
                                    max_length=MAX_IMAGES_HARD)
    value: str | None = Field(None, max_length=MAX_VALUE_CHARS)


class UiAiObserveIn(BaseModel):
    expectation: str = Field(..., max_length=40)
    dom_hints: str = Field("", max_length=800)
    images: list[UiImageIn] = Field(default_factory=list,
                                    max_length=MAX_IMAGES_HARD)


@router.get("/api/internal/ui-ai/config")
def api_ui_ai_config():
    """Эффективные настройки AI-контроля для web-bot (env + веб-UI)."""
    return effective_ui_ai_config()


@router.post("/api/internal/ui-ai/decide")
def api_ui_ai_decide(body: UiAiDecideIn):
    """Выбрать одно безопасное действие по DOM-кандидатам и скриншотам.

    Тело ограничено pydantic-схемой; семантика (белый список целей/сцен,
    лимиты скриншотов, проверка candidate_id) — в mnema/core/ui_ai.py.
    """
    try:
        decision = decide_ui_action(
            body.scene, body.goal,
            [c.model_dump() for c in body.candidates],
            [i.model_dump() for i in body.images],
            value=body.value,
        )
        return decision
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    except LLMError as e:
        return JSONResponse({"detail": str(e)}, status_code=502)


@router.post("/api/internal/ui-ai/observe")
def api_ui_ai_observe(body: UiAiObserveIn):
    """Визуально проверить экран: штатный pre-join или видим ли встречу Zoom."""
    try:
        result = observe_ui_screen(
            body.expectation,
            [i.model_dump() for i in body.images],
            body.dom_hints,
        )
        return result
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    except LLMError as e:
        return JSONResponse({"detail": str(e)}, status_code=502)
