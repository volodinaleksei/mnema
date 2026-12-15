"""Внутренний endpoint AI-fallback нажатия кнопок (вызывает только web-bot)."""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..core.llm_client import LLMError
from ..core.ui_ai import decide_ui_action, observe_ui_screen

router = APIRouter()


class UiCandidateIn(BaseModel):
    id: int
    role: str = ""
    label: str = ""
    text: str = ""
    tag: str = ""
    frame: int = 0


class UiImageIn(BaseModel):
    mime: str = "image/png"
    b64: str


class UiAiDecideIn(BaseModel):
    scene: str
    goal: str
    candidates: list[UiCandidateIn] = []
    images: list[UiImageIn] = []


class UiAiObserveIn(BaseModel):
    expectation: str
    dom_hints: str = ""
    images: list[UiImageIn] = []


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
