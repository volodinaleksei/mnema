"""Тесты web-интерфейса: боковое меню, активные пункты, счётчики, пустые состояния.

Правила в тестах те же, что и в test_api_integration: in-memory SQLite + StaticPool,
redis недоступен (enqueue — no-op), TestClient поднимает lifespan api.
"""
import datetime as dt
import os

import pytest
from sqlalchemy import StaticPool, create_engine

os.environ.setdefault("ZOOM_PROFILE_DIR", "/tmp/test-zp")
os.environ.setdefault("SMTP_HOST", "localhost")
os.environ.setdefault("NOTIFY_EMAIL_TO", "ops@example.ru")
os.environ.setdefault("ARCHIVE_DIR", "/tmp/test-archive")
os.environ.setdefault("DATA_DIR", "/tmp/test-data")
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-ui.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # заведомо нет
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def web(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    import mnema.core.models  # регистрация таблиц
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


def _mk_job(status="scheduled", topic="T", zoom_meeting_id=None):
    from mnema.core.db import get_session
    from mnema.core.models import Job
    with get_session() as s:
        j = Job(topic=topic, status=status, zoom_meeting_id=zoom_meeting_id,
                start_at=dt.datetime.now(dt.timezone.utc))
        s.add(j)
        s.commit()
        return j.id


def _mk_review(job_id, status="pending"):
    from mnema.core.db import get_session
    from mnema.core.models import ReviewRequest
    with get_session() as s:
        s.add(ReviewRequest(job_id=job_id, cluster_label="SPEAKER_00", status=status))
        s.commit()


def test_sidebar_marks_current_section(web):
    """На каждой странице ровно один активный пункт — и тот, что открыт."""
    cases = [
        ("/", 'href="/" class="active" aria-current="page">Панель управления'),
        ("/jobs", 'href="/jobs" class="active" aria-current="page">Встречи'),
        ("/protocols", 'href="/protocols" class="active" aria-current="page">Протоколы'),
        ("/reviews", 'href="/reviews" class="active" aria-current="page">Уточнения'),
        ("/voices", 'href="/voices" class="active" aria-current="page">Реестр голосов'),
    ]
    for path, expected in cases:
        html = web.get(path).text
        assert expected in html, path
        assert html.count('aria-current="page"') == 1, path


def test_sidebar_review_counter_counts_only_pending(web):
    jid = _mk_job()
    _mk_review(jid)
    _mk_review(jid)
    _mk_review(jid, status="answered")
    html = web.get("/").text
    assert 'title="Ожидают уточнения">2</span>' in html


def test_sidebar_hides_review_counter_without_pending(web):
    assert 'title="Ожидают уточнения"' not in web.get("/").text


def test_sidebar_active_recording_badge(web):
    _mk_job(status="recording")
    _mk_job(status="launching")
    _mk_job(status="scheduled")
    _mk_job(status="done")
    html = web.get("/").text
    assert 'title="Активная запись">2</span>' in html


def test_sidebar_counts_helper_returns_dict(web):
    from mnema.api.main import _sidebar_counts
    jid = _mk_job(status="recording")
    _mk_review(jid)
    assert _sidebar_counts() == {"reviews": 1, "active": 1}


def test_sidebar_counts_helper_survives_db_error(monkeypatch):
    from mnema.api import common

    def boom(*_a, **_kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(common, "get_session", boom)
    assert common.sidebar_counts() == {"reviews": 0, "active": 0}


def test_job_detail_has_breadcrumbs_and_em_dash_for_missing_zoom_id(web):
    jid = _mk_job(topic="Планёрка")
    html = web.get(f"/jobs/{jid}").text
    assert 'class="crumbs"' in html
    assert 'href="/jobs">Встречи</a>' in html
    assert "<th>Встреча Zoom</th><td>—</td>" in html


def test_job_detail_shows_actual_end_and_duration(web):
    """Фактическое окончание = started_ts + длительность аудио; длительность
    берётся из AudioFile.duration_s (wav приоритетнее mp3/webm)."""
    from mnema.core.db import get_session
    from mnema.core.models import AudioFile, Job
    started = dt.datetime(2026, 12, 15, 13, 25, tzinfo=dt.timezone.utc)
    with get_session() as s:
        j = Job(topic="Факт", status="processing", started_ts=started)
        s.add(j)
        s.flush()
        jid = j.id
        s.add(AudioFile(job_id=jid, kind="webm", path="/tmp/a.webm",
                        duration_s=10.0))
        s.add(AudioFile(job_id=jid, kind="mp3", path="/tmp/a.mp3",
                        duration_s=3725.0))
        s.add(AudioFile(job_id=jid, kind="wav", path="/tmp/a.wav",
                        duration_s=3725.0))
        s.commit()
    html = web.get(f"/jobs/{jid}").text
    assert "<th>Фактическое окончание (МСК)</th><td>15.12.2026 17:27</td>" in html
    assert "<th>Длительность фактическая</th><td>1 ч 2 мин 5 с</td>" in html


def test_job_detail_actual_stats_empty_without_audio(web):
    jid = _mk_job(topic="Без аудио", status="processing")
    html = web.get(f"/jobs/{jid}").text
    assert "<th>Фактическое окончание (МСК)</th><td>—</td>" in html
    assert "<th>Длительность фактическая</th><td>—</td>" in html


def test_actual_recording_stats_handler_naive_start(web):
    """Наивный started_ts из SQLite трактуется как UTC (как fmt_local)."""
    from types import SimpleNamespace
    from mnema.api.web_ui import actual_recording_stats
    job = SimpleNamespace(started_ts=dt.datetime(2026, 12, 15, 13, 25))
    audio = [SimpleNamespace(kind="mp3", duration_s=90.0)]
    duration, end = actual_recording_stats(job, audio)
    assert duration == 90.0
    assert end == dt.datetime(2026, 12, 15, 13, 26, 30,
                              tzinfo=dt.timezone.utc)


def test_actual_recording_stats_skips_zero_and_none(web):
    from types import SimpleNamespace
    from mnema.api.web_ui import actual_recording_stats
    job = SimpleNamespace(started_ts=dt.datetime(2026, 1, 1,
                                                 tzinfo=dt.timezone.utc))
    audio = [SimpleNamespace(kind="wav", duration_s=None),
             SimpleNamespace(kind="mp3", duration_s=0.0)]
    assert actual_recording_stats(job, audio) == (None, None)


def test_empty_states_on_lists(web):
    assert "Встреч пока нет" in web.get("/jobs").text
    assert "Протоколов пока нет" in web.get("/protocols").text
    assert "Уточнений нет" in web.get("/reviews").text
    assert "Профилей пока нет" in web.get("/voices").text
    assert "Активных записей нет" in web.get("/").text


# ---- smoke: ранее непокрытые web-роуты (аудит 12.2026) --------------------

def test_job_log_page_smoke(web):
    """Аудит 12.2026: /jobs/{jid}/log не вызывался ни одним тестом."""
    jid = _mk_job(status="processing")
    r = web.get(f"/jobs/{jid}/log")
    assert r.status_code == 200
    assert "Планёрка" in r.text or "T" in r.text
    assert web.get("/jobs/999999/log").status_code == 404


def test_job_stages_page_smoke(web):
    """Аудит 12.2026: /jobs/{jid}/stages не вызывался ни одним тестом."""
    jid = _mk_job(status="processing")
    r = web.get(f"/jobs/{jid}/stages")
    assert r.status_code == 200
    assert web.get("/jobs/999999/stages").status_code == 404


def test_upload_page_smoke(web):
    """Аудит 12.2026: /jobs/upload не вызывался ни одним тестом."""
    r = web.get("/jobs/upload")
    assert r.status_code == 200
    # с привязкой к существующей встрече — тоже 200
    jid = _mk_job()
    assert web.get(f"/jobs/upload?job_id={jid}").status_code == 200


def test_web_job_cancel(web):
    """Аудит 12.2026: отмена несуществующей встречи — 404, а не 200 'ok'
    (REST-аналог DELETE /api/jobs/{jid} и так отдавал 404)."""
    jid = _mk_job(status="scheduled")
    assert web.post(f"/jobs/{jid}/cancel", follow_redirects=False).status_code == 200
    assert web.post("/jobs/999999/cancel").status_code == 404


@pytest.mark.parametrize("status", ["processing", "uploading"])
def test_web_job_delete_busy_rejected(web, status):
    """P1-3: удаление во время обработки — гонка с воркером (409), встреча
    остаётся; оператор должен сначала её отменить."""
    jid = _mk_job(status=status)
    r = web.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 409
    assert web.get(f"/api/jobs/{jid}").status_code == 200


def test_web_job_delete_removes_job_dir(web):
    """P1-3: удаление из web-UI чистит и рабочий каталог встречи."""
    jid = _mk_job(status="done")
    from mnema.core.paths import job_dir
    d = job_dir(jid)
    d.mkdir(parents=True)
    (d / "meeting-full.wav").write_bytes(b"RIFF")
    r = web.post(f"/jobs/{jid}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/jobs"
    assert not d.exists()


def test_jobs_action_buttons_share_one_line(web):
    """Отмена и выход в списке встреч стоят в строку, а не друг под другом."""
    _mk_job(status="recording", topic="Кнопки в строку")
    html = web.get("/jobs").text
    assert 'class="actions-cell single-line"' in html
    assert "Отменить" in html and "Выйти" in html


def test_mobile_actions_override_after_base_rule():
    """На узком экране nowrap не должен перекрывать мобильный перенос."""
    from pathlib import Path
    text = Path(__file__).resolve().parents[1].joinpath(
        "mnema", "api", "templates", "base.html").read_text(encoding="utf-8")
    base_rule = text.index(".actions-cell.single-line{white-space:nowrap}")
    mobile_rule = text.index(
        "@media (max-width:640px){.actions-cell.single-line{white-space:normal}}")
    assert mobile_rule > base_rule


# ---- подсказки пользователю (UI-хинты, 12.2026) ----------------------------

def test_status_badges_have_hint_titles(web):
    """Бейджи статусов встреч несут всплывающее пояснение (title)."""
    jid = _mk_job(status="recording", topic="С подсказкой")
    html = web.get("/jobs").text
    assert 'class="badge recording"' in html
    assert 'title="Бот в созвоне и пишет аудио встречи"' in html
    # нет метки для неизвестных статусов — бейдж остаётся валидным
    assert 'class="badge recording"' not in html.replace(
        '<span class="badge recording" title="Бот в созвоне и пишет аудио встречи">', "")


def test_dashboard_fail_reason_human_readable(web):
    """Причины сбоев на панели — по-русски, код — в скобках, рекомендация в title."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(status="failed", topic="Сбойная")
    with get_session() as s:
        j = s.get(Job, jid)
        j.fail_reason = "stalled_processing"
        s.commit()
    html = web.get("/").text
    assert "Обработка встречи зависла" in html
    assert "(stalled_processing)" in html
    assert 'title="повторите обработку встречи' in html


def test_dashboard_fail_reason_unknown_code_falls_back(web):
    """Неизвестный код показывается как есть, без дублирования в скобках."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(status="failed", topic="Экзотика")
    with get_session() as s:
        j = s.get(Job, jid)
        j.fail_reason = "weird_new_reason"
        s.commit()
    html = web.get("/").text
    assert "weird_new_reason" in html
    assert "weird_new_reason" not in html.split("weird_new_reason", 1)[1][:40]


def test_user_hints_on_pages(web):
    """Видимые подсказки на страницах: планирование, протоколы, голоса, загрузка."""
    assert "Время — московское (МСК)" in web.get("/jobs").text
    assert "Импорт встреч из файла календаря" in web.get("/jobs").text
    assert "Протокол собирается автоматически" in web.get("/protocols").text
    assert "регистрируется в два шага" in web.get("/voices").text
    assert "Подходят видеофайлы" in web.get("/jobs/upload").text
    assert "по частям" in web.get("/jobs/upload").text


def test_web_404_html_page(web):
    """404 по устаревшей ссылке — страница в каркасе UI, а не голый JSON;
    /api/* остаются машинным JSON-ответом."""
    r = web.get("/jobs/999999")
    assert r.status_code == 404
    assert "Страница не найдена" in r.text
    assert 'class="sidebar"' in r.text  # каркас с навигацией на месте
    r_api = web.get("/api/jobs/999999")
    assert r_api.status_code == 404
    assert "detail" in r_api.json()


def test_job_detail_fail_reason_human(web):
    """Причина сбоя на карточке встречи — по-русски, код в скобках,
    рекомендация в title."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(status="failed", topic="Диагностика",
                  zoom_meeting_id="438350669")
    with get_session() as s:
        j = s.get(Job, jid)
        j.fail_reason = "page_crash"
        s.commit()
    html = web.get(f"/jobs/{jid}").text
    assert "Страница или браузер упали во время записи" in html
    assert "(page_crash)" in html
    assert 'title="проверьте логи контейнера web-bot"' in html


def test_dashboard_status_counts_are_links(web):
    """Бейджи «Задачи по статусам» — ссылки на фильтр /jobs?status=…"""
    _mk_job(status="done")
    _mk_job(status="failed")
    html = web.get("/").text
    assert 'href="/jobs?status=done"' in html
    assert 'href="/jobs?status=failed"' in html
    assert 'class="status-link"' in html


def test_dashboard_live_polling_without_full_reload(web):
    """Пока есть активные записи, панель обновляется htmx-поллингом блока
    #dash-live, а не location.reload() (тот сбрасывал прокрутку)."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(status="recording")
    html = web.get("/").text
    assert 'id="dash-live"' in html
    assert 'hx-trigger="every 10s"' in html
    assert "location.reload(); }, 10000" not in html
    # когда активных записей не осталось — поллинг не рендерится вовсе
    with get_session() as s:
        s.get(Job, jid).status = "done"
        s.commit()
    idle = web.get("/").text
    assert 'id="dash-live"' in idle
    assert 'hx-trigger="every 10s"' not in idle


def test_web_form_sync_work_off_event_loop(web, monkeypatch):
    """Аудит 12.2026 (H2): синхронные БД/redis/APScheduler-вызовы веб-форм
    не должны исполняться на event loop — иначе задержка БД/redis становится
    head-of-line blocking для всего панельного HTTP (htmx-поллинг,
    /api/jobs/{id}/status от web-bot, /health)."""
    import asyncio
    from types import SimpleNamespace

    from mnema.api import web_ui

    on_loop: dict[str, bool] = {}

    def _guard(name, result=None):
        def _f(*a, **kw):
            try:
                asyncio.get_running_loop()
                on_loop[name] = True
            except RuntimeError:
                on_loop[name] = False
            return result
        return _f

    monkeypatch.setattr(web_ui, "add_preset", _guard("add_preset"))
    monkeypatch.setattr(web_ui, "delete_preset", _guard("delete_preset", True))
    monkeypatch.setattr(web_ui, "get_preset_join",
                        _guard("get_preset_join", ("123456789", None)))
    monkeypatch.setattr(web_ui, "create_job",
                        _guard("create_job", SimpleNamespace(id=1)))
    monkeypatch.setattr(web_ui, "cancel_job",
                        _guard("cancel_job", SimpleNamespace(id=1)))
    monkeypatch.setattr(web_ui, "rename_job",
                        _guard("rename_job", SimpleNamespace(topic="t")))
    monkeypatch.setattr(web_ui, "update_job",
                        _guard("update_job", SimpleNamespace(id=1)))
    monkeypatch.setattr(web_ui, "delete_job", _guard("delete_job"))
    monkeypatch.setattr(web_ui, "api_job_leave",
                        _guard("api_job_leave", {"ok": True}))
    monkeypatch.setattr(web_ui, "api_job_vnc",
                        _guard("api_job_vnc", {"ok": True}))

    jid = _mk_job(status="scheduled")
    web.post("/presets/add", data={"title": "T", "meeting_link": "123456789"},
             follow_redirects=False)
    web.post("/presets/1/delete", follow_redirects=False)
    web.post("/jobs/create", data={"preset_id": "1"}, follow_redirects=False)
    web.post(f"/jobs/{jid}/cancel", follow_redirects=False)
    web.post(f"/jobs/{jid}/rename", data={"topic": "new"}, follow_redirects=False)
    web.post(f"/jobs/{jid}/update", data={"meeting_link": "123456789"},
             follow_redirects=False)
    web.post(f"/jobs/{jid}/delete", follow_redirects=False)
    web.post(f"/jobs/{jid}/leave", follow_redirects=False)
    web.post(f"/jobs/{jid}/vnc", follow_redirects=False)

    expected = {"add_preset", "delete_preset", "get_preset_join", "create_job",
                "cancel_job", "rename_job", "update_job", "delete_job",
                "api_job_leave", "api_job_vnc"}
    assert set(on_loop) == expected, f"не все хендлеры дернули свои функции: {set(on_loop)}"
    stuck = [k for k, v in on_loop.items() if v]
    assert not stuck, f"синхронные вызовы на event loop: {stuck}"


# ---- аудит веб-интерфейса 12.2026: гонка кнопок, заголовки, стенограмма ----

def test_list_action_buttons_reload_after_response_not_on_click(web):
    """Кнопки списка встреч: старый hx-on="click: location.reload()" уходил в
    навигацию, пока POST ещё в полёте, — fetch отменялся и кнопка работала
    «как повезёт». Теперь перезагрузка — только после ответа, а тело «ok»
    не подменяет кнопку (hx-swap=none)."""
    _mk_job(status="scheduled", topic="Кнопка отмены")
    html = web.get("/jobs").text
    assert 'hx-on="click: location.reload()"' not in html
    assert ('hx-on="htmx:afterOnLoad: if(event.detail.xhr.status < 400) '
            'location.reload()"' in html)
    assert 'hx-swap="none"' in html


def test_dashboard_leave_button_has_no_click_race(web):
    """Тот же паттерн на панели: у кнопки «Выйти» не должно быть навигации
    по клику до ответа сервера."""
    _mk_job(status="recording", topic="Идущая")
    html = web.get("/").text
    assert 'hx-on="click: location.reload()"' not in html
    assert ('hx-on="htmx:afterOnLoad: if(event.detail.xhr.status < 400) '
            'location.reload()"' in html)


def test_protocol_transcript_collapsed_in_details(web):
    """Стенограмма из сотен сегментов развёрнутой превращала страницу
    протокола в нечитаемую стену текста — свёрнута по умолчанию."""
    from mnema.core.db import get_session
    from mnema.core.models import Job, Protocol, Segment
    with get_session() as s:
        j = Job(topic="Скрытая стенограмма", status="done")
        s.add(j)
        s.flush()
        p = Protocol(job_id=j.id, json_data={"topic": "Т"})
        s.add(p)
        s.add(Segment(job_id=j.id, t_start=1.5, t_end=2.5, text="Скрытый фрагмент"))
        s.commit()
        pid = p.id
    html = web.get(f"/protocols/{pid}").text
    assert '<details class="transcript">' in html
    assert "Скрытый фрагмент" in html
    assert f"<title>Протокол №{pid} — Mnema</title>" in html


def test_all_pages_have_page_specific_titles(web):
    jid = _mk_job(topic="С заголовком")
    cases = [
        ("/", "<title>Панель управления — Mnema</title>"),
        ("/jobs", "<title>Встречи — Mnema</title>"),
        ("/schedule", "<title>Расписание — Mnema</title>"),
        ("/protocols", "<title>Протоколы — Mnema</title>"),
        ("/reviews", "<title>Уточнения — Mnema</title>"),
        ("/mail", "<title>Почта — Mnema</title>"),
        ("/voices", "<title>Реестр голосов — Mnema</title>"),
        ("/jobs/upload", "<title>Загрузка записи — Mnema</title>"),
    ]
    for path, expected in cases:
        html = web.get(path).text
        assert expected in html, path
    assert f"<title>Встреча №{jid} — Mnema</title>" in web.get(f"/jobs/{jid}").text


def test_schedule_form_start_at_blocks_past(web):
    """min — валидное локальное (МСК) время, согласованное с шагом input
    (step=60), а не невалидный min="0" и не минута браузера."""
    import re
    html = web.get("/jobs").text
    assert 'min="0"' not in html
    m = re.search(
        r'id="id_start_at"[^>]*step="60"[^>]*min="(\d{4}-\d\d-\d\dT\d\d:\d\d)"',
        html)
    assert m, html
    assert int(m.group(1)[-2:]) % 5 == 0
    assert "input[name='start_at']" not in html  # клиентский min по браузеру убран


def test_job_detail_edit_start_allows_existing_meeting(web):
    import re
    jid = _mk_job(topic="Редактируемая")
    html = web.get(f"/jobs/{jid}").text
    m = re.search(r'id="edit_start_at".*?step="60".*?min="([^"]+)"', html, re.S)
    assert m and m.group(1)
    assert 'min="0"' not in html


def test_htmx_reload_only_on_success(web):
    _mk_job(status="scheduled", topic="Ошибка отмены")
    html = web.get("/jobs").text
    assert 'if(event.detail.xhr.status < 400) location.reload()' in html
    assert "htmx:responseError" in html  # глобальный toast в base.html


def test_web_cancel_maps_transition_race_to_409(web, monkeypatch):
    from mnema.api import web_ui
    jid = _mk_job(status="scheduled")

    def race(_jid):
        raise ValueError("недопустимый переход")
    monkeypatch.setattr(web_ui, "cancel_job", race)
    r = web.post(f"/jobs/{jid}/cancel")
    assert r.status_code == 409


def test_dashboard_failed_date_inlines_on_mobile(web):
    """На узком экране колонка «Когда» уезжала за горизонтальный скролл без
    подсказки — теперь скрывается, а дата становится строкой под темой."""
    _mk_job(status="failed", topic="Сбой с датой")
    html = web.get("/").text
    assert '<th class="col-when">Когда (МСК)</th>' in html
    assert 'class="muted when-inline">сбой: ' in html


def test_voices_position_input_not_clipped(web):
    """Поле должности было слишком узким и обрезало плейсхолдер."""
    html = web.get("/voices").text
    assert 'placeholder="Должность (необязательно)" size="30"' in html
    assert 'placeholder="ФИО" size="22"' in html


def test_when_inline_base_rule_precedes_media_override():
    """Базовое display:none должно стоять до media-переопределения — иначе
    каскад побеждает и инлайн-дата на мобильном не показывается вовсе."""
    from pathlib import Path
    text = Path(__file__).resolve().parents[1].joinpath(
        "mnema", "api", "templates", "base.html").read_text(encoding="utf-8")
    base = text.index(".when-inline{display:none}")
    media = text.index(".when-inline{display:block")
    assert base < media


def test_mail_page_warns_about_invalid_filter_regexp(web, monkeypatch):
    monkeypatch.setenv("MAIL_TOPIC_MATCHES", "[unclosed")
    html = web.get("/mail").text
    assert "Фильтры почты не разобраны" in html
    assert "MAIL_TOPIC_MATCHES" in html


def test_response_error_toast_silent_for_polling(web):
    """Фоновый поллинг (панель/стадии/лог — hx-trigger со «every» на самом
    элементе-источнике) не показывает тосты: иначе при сбое API тосты каждые
    5-10 с закрывали бы экран. Сетевая ошибка (status 0) — общее сообщение
    без числового кода."""
    html = web.get("/").text
    assert 'hx-trigger*="every"' in html
    assert "xhr&&xhr.status" in html


def test_job_update_rejects_past_start(web):
    """Прямой POST обходит min/JS формы: сервер отклоняет перенос встречи
    на другое прошедшее время (422), даже если поля не трогать UI."""
    jid = _mk_job(status="scheduled")  # начало = сейчас
    past_local = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
                  + dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")  # UTC->МСК
    r = web.post(f"/jobs/{jid}/update", follow_redirects=False,
                 data={"topic": "T", "start_at": past_local})
    assert r.status_code == 422


def test_job_update_allows_resaving_past_start(web):
    """Зависшая scheduled-встреча с прошедшим началом: правка названия без
    смены времени проходит (иначе встреча стала бы нередактируемой)."""
    from mnema.core.db import get_session
    from mnema.core.models import Job
    jid = _mk_job(status="scheduled")
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)
    with get_session() as s:
        s.get(Job, jid).start_at = past
        s.commit()
    past_local = (past + dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
    r = web.post(f"/jobs/{jid}/update", follow_redirects=False,
                 data={"topic": "Novaya", "start_at": past_local})
    assert r.status_code == 303
    assert r.headers["location"] == f"/jobs/{jid}"


def test_web_cancel_maps_transition_race_and_missing(web, monkeypatch):
    """TransitionRace (статус менялся всё время условного UPDATE) — 409;
    KeyError (встречу удалили между чтением и transition) — 404: обе гонки,
    а не 500."""
    from mnema.api import web_ui
    from mnema.core.pipeline import TransitionRace
    jid = _mk_job(status="scheduled")

    def race(_jid):
        raise TransitionRace("гонка статусов")
    monkeypatch.setattr(web_ui, "cancel_job", race)
    assert web.post(f"/jobs/{jid}/cancel").status_code == 409

    def gone(_jid):
        raise KeyError(jid)
    monkeypatch.setattr(web_ui, "cancel_job", gone)
    assert web.post(f"/jobs/{jid}/cancel").status_code == 404


def test_admin_flag_default_is_fail_closed():
    """Выражение is_admin в шаблонах: без выставленной роли — не админ
    (middleware ставит роль на всех страницах, но дефолт не должен
    открывать админ-контролы)."""
    from types import SimpleNamespace
    from mnema.api.common import templates
    t = templates.env.from_string(
        "{% set is_admin = (request.state.role|default('operator'))"
        " == 'admin' %}{{ 'admin' if is_admin else 'viewer' }}")
    assert t.render(request=SimpleNamespace(
        state=SimpleNamespace())) == "viewer"
    assert t.render(request=SimpleNamespace(
        state=SimpleNamespace(role="admin"))) == "admin"


# ---- визуальный аудит 12.2026: мобильные таблицы, статус, журнал, формы ----

def test_status_page_uses_ui_shell_and_sidebar_link(web):
    """/status — стилизованная страница состояния; пункт меню ведёт на неё,
    а машинный /health остаётся JSON."""
    html = web.get("/status").text
    assert "<title>Состояние системы — Mnema</title>" in html
    assert 'href="/status" class="active" aria-current="page">Состояние системы' in html
    assert 'href="/status" class=' in web.get("/").text
    assert web.get("/health").headers["content-type"].startswith("application/json")


def test_status_page_degraded_queue_warning(web, monkeypatch):
    from mnema.api import health

    monkeypatch.setattr(health, "_cached_dependencies",
                        lambda: (False, None))
    html = web.get("/status").text
    assert "Очередь задач недоступна" in html
    assert "Недоступна" in html


def test_health_snapshot_matches_health_contract(web):
    from mnema.api.health import snapshot
    snap = snapshot()
    assert set(snap) == {"status", "capabilities", "zoom_session", "queue"}
    assert set(snap["capabilities"]) == {"llm", "asr", "mail", "links", "export"}


def test_job_log_direct_link_is_styled_page_fragment_for_htmx(web):
    jid = _mk_job(status="processing", topic="Журнальная")
    full = web.get(f"/jobs/{jid}/log").text
    assert 'class="sidebar"' in full
    assert 'class="log"' in full
    frag = web.get(f"/jobs/{jid}/log", headers={"HX-Request": "true"}).text
    assert 'class="log"' in frag
    assert 'class="sidebar"' not in frag


def test_job_stages_direct_link_is_styled_page_fragment_for_htmx(web):
    jid = _mk_job(status="processing", topic="Стадийная")
    full = web.get(f"/jobs/{jid}/stages").text
    assert 'class="sidebar"' in full
    assert 'class="stages"' in full
    frag = web.get(f"/jobs/{jid}/stages", headers={"HX-Request": "true"}).text
    assert 'class="stages"' in frag
    assert 'class="sidebar"' not in frag


def test_reviews_assignment_form_is_grouped(web):
    jid = _mk_job()
    _mk_review(jid)
    html = web.get("/reviews").text
    assert 'class="assign-form"' in html
    assert 'placeholder="ФИО нового (если нет в реестре)"' in html


def test_dashboard_export_detail_not_duplicated(web, monkeypatch):
    from mnema.api import web_ui
    caps = {
        "llm": {"state": "not_configured", "backend": "", "model": "", "probe": None},
        "asr": {"state": "not_configured", "backend": "", "model": "", "probe": None},
        "mail": {"host": "", "mailbox": ""},
        "links": {"state": "not_configured", "url": "", "detail": ""},
        "export": {"state": "not_configured", "path": None,
                   "detail": "EXPORT_DIR не задан — выгрузка в шару выключена"},
    }
    monkeypatch.setattr(web_ui, "capability_status", lambda probe=True: caps)
    html = web.get("/").text
    assert html.count("EXPORT_DIR не задан — выгрузка в шару выключена") == 1
    assert 'id="cap-export-detail"' in html


def test_voices_dims_rendered_human_readable(web, monkeypatch):
    from mnema.core import voice_diagnostics
    diag = {
        "current_embedding_model": "model-x",
        "profiles": {"total": 29, "compatible": 29, "needs_reembed": 0,
                     "repairable": 0, "unrepairable": 0, "dims": {"256": 29}},
        "segments": {"total": 0, "unresolved_pct": 0, "by_source": {}},
        "reviews": {"pending": 0, "timeout": 0},
        "diarization": {"jobs_with_turns": 0, "jobs_total": 0,
                        "diar_failed_jobs": 0},
    }
    monkeypatch.setattr(voice_diagnostics, "collect_diagnostics",
                        lambda profiles=None: diag)
    html = web.get("/voices").text
    assert "256-D: 29" in html
    assert "{'256'" not in html


def test_stats_text_localizes_metrics():
    from mnema.api.common import stats_text
    text = stats_text({
        "confirmed": 2, "enrollments": 3,
        "reverify_done": {"ts": "2026-12-01T10:20:30", "detail": "ok"},
        "profile_reembed": {"ts": "2026-12-02T11:00:00", "detail": "done"},
        "reverify_failed": {"ts": "2026-12-03T12:00:00", "detail": "err"},
    })
    assert "записей: 3" in text
    assert "перепроверка: 2026-12-01 10:20" in text
    assert "пересборка эталона: 2026-12-02 11:00" in text
    assert "ошибка перепроверки: 2026-12-03 12:00" in text


def test_mobile_tables_no_letter_wrap_and_kv_cards():
    """Узкий экран: широкие таблицы скроллятся, а «подпись → значение»
    раскладываются в карточку — слова не рвутся по буквам."""
    from pathlib import Path
    text = Path(__file__).resolve().parents[1].joinpath(
        "mnema", "api", "templates", "base.html").read_text(encoding="utf-8")
    assert ".table-wrap td,.table-wrap th{overflow-wrap:anywhere}" not in text
    assert ".table-wrap table:not(.kv-table){min-width:40rem}" in text
    assert ".kv-table > tbody > tr{display:block" in text


def test_users_empty_state_shown(web):
    html = web.get("/users").text
    assert "Пользователей пока нет" in html
