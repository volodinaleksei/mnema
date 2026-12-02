"""Тесты статики на node (tests/js/): календарь даты/времени dtp.js.

Запускает `node --test tests/js/`. Node есть в проекте (web-bot), но чтобы
pytest не падал на машинах без него — skip.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="нет node")
def test_js_dtp_unit_tests():
    r = subprocess.run(
        ["node", "--test", "tests/js"],
        cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"node --test провалился:\n{r.stdout}\n{r.stderr}"
    assert "fail 0" in r.stdout, r.stdout


def test_dtp_js_covers_pair_rules():
    """Санити: файл существует и экспортирует правила пары начало/конец."""
    src = (ROOT / "mnema" / "api" / "static" / "dtp.js").read_text("utf-8")
    assert "endBump" in src and "dayDisabled" in src
    assert "base.html" in src  # ссылка на стили/подключение
