"""Единая настройка ходовых логов Mnema (api, worker).

Соглашение: все ходовые сообщения — на английском, через стандартный
logging. Формат единый для всех процессов; уровень — LOG_LEVEL (default INFO).
Модули берут логгер так: ``log = logging.getLogger("mnema.<component>")``.
CLI-утилиты (registry, speaker_backfill) печатают результат в stdout/stderr —
это вывод утилиты, не ходовой лог, и через этот модуль не идёт.
"""
from __future__ import annotations

import logging
import os
import re
import sys

FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"

_configured = False

# P2-5: одноразовый токен confirm-end живёт в пути (/confirm-end/<token>),
# поэтому uvicorn пишет его в access-log, а json-file на хосте — это утечка
# секрета (любой с доступом к логам может завершить чужую запись).
# Маскируем сегмент токена, оставляя сам маршрут для диагностики.
CONFIRM_END_TOKEN_RE = re.compile(r"/confirm-end/[^\s/?#]+")
CONFIRM_END_MASK = "/confirm-end/***"


def mask_confirm_end_tokens(text: str) -> str:
    """Заменяет токен в пути на ``***``; остальные пути не трогает."""
    return CONFIRM_END_TOKEN_RE.sub(CONFIRM_END_MASK, text)


class ConfirmEndTokenMaskFilter(logging.Filter):
    """Маскирует токен confirm-end в записи access-log uvicorn.

    uvicorn передаёт путь в args записи (``%s - "%s %s HTTP/%s" %d``), а
    AccessFormatter собирает из них ``request_line``; фильтр на логгере
    срабатывает раньше форматтера, поэтому достаточно переписать args.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_confirm_end_tokens(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._mask(v) for v in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: self._mask(v) for k, v in record.args.items()}
        request_line = record.__dict__.get("request_line")
        if isinstance(request_line, str):
            record.request_line = mask_confirm_end_tokens(request_line)
        return True

    @staticmethod
    def _mask(value):
        if isinstance(value, str):
            return mask_confirm_end_tokens(value)
        return value


def install_access_log_redaction() -> logging.Logger:
    """Ставит фильтр на ``uvicorn.access`` (идемпотентно).

    Вызывается на импорте mnema.api.main: uvicorn конфигурирует логгеры позже
    (dictConfig), но фильтры самого логгера при этом сохраняются — так защита
    работает и для ``python -m mnema.api.main``, и для ``uvicorn ...:app``.
    """
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, ConfirmEndTokenMaskFilter)
               for f in logger.filters):
        logger.addFilter(ConfirmEndTokenMaskFilter())
    return logger


def setup_logging(component: str) -> logging.Logger:
    """Настраивает root handler (идемпотентно), возвращает сервисный логгер."""
    global _configured
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    if not _configured:
        logging.basicConfig(stream=sys.stdout, level=level, format=FORMAT,
                            force=False)
        _configured = True
    elif logging.root.level != level:
        logging.root.setLevel(level)
    return logging.getLogger(f"mnema.{component}")
