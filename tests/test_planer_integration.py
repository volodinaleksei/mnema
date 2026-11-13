"""Integraciya s portalom planerok (POST/PATCH/DELETE /api/planer/meetings).

Redis niedostupen v testah — enqueue/stop padayut v no-op; komnaty — cherez
presety Gold/Silver/VIP; vremya iz portala — naivnyye = MSK.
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
os.environ.setdefault("DATABASE_URL", "sqlite:////tmp/test-mnema-planer.sqlite")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")  # zavedomo niet
os.environ["LLM_BASE_URL"] = ""
os.environ["ASR_BASE_URL"] = ""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def rooms(client):
    """Tri komnaty nastroeny presetami, kak v boevoy konfiguracii."""
    from mnema.core.presets_api import add_preset
    add_preset(title="Gold", meeting_link="https://us02web.zoom.us/j/111111111?pwd=goldpw")
    add_preset(title="Silver", meeting_link="https://us02web.zoom.us/j/222222222?pwd=silvpw")
    add_preset(title="VIP", meeting_link="https://us06web.zoom.us/j/333333333?pwd=vippw")
    return client


@pytest.fixture()
def file_client(tmp_path, monkeypatch):
    """Engine na faylovoy SQLite (pool razdelyayet soedineniya) — dlya paralel'nykh
    zaprosov: v-memory StaticPool delit odno soedinenie sqlite na vse vetki."""
    engine = create_engine(f"sqlite:///{tmp_path}/planer-race.sqlite",
                           connect_args={"check_same_thread": False})
    from mnema.core.db import Base, set_engine_for_test
    Base.metadata.create_all(engine)
    set_engine_for_test(engine)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ARCHIVE_DIR", str(tmp_path / "archive"))
    from fastapi.testclient import TestClient
    from mnema.api.main import app
    with TestClient(app) as c:
        yield c


PLANER = dt.datetime(2026, 11, 20, 10, 0)  # naive = MSK = 07:00 UTC


def as_utc(value: str) -> dt.datetime:
    """SQLite serializes naive (UTC) — privodim k aware UTC nedvusmyslenno."""
    d = dt.datetime.fromisoformat(value)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def _body(**over):
    b = {"room": "Room Gold", "title": "Planerka",
         "start_at": PLANER.isoformat(), "end_at": None}
    b.update(over)
    return b


# ------------------------------------------------------------------ sozdanie

def test_create_uses_room_preset_and_msk(client, rooms):
    r = client.post("/api/planer/meetings", json=_body(end_at=(PLANER + dt.timedelta(hours=1)).isoformat()))
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "scheduled"
    assert j["deduplicated"] is False
    assert as_utc(j["start_at"]) == dt.datetime(2026, 11, 20, 7, 0, tzinfo=dt.timezone.utc)
    card = client.get(f"/api/jobs/{j['id']}").json()
    assert card["topic"] == "Planerka"
    detail = [e for e in card["events"] if e["event"] == "created"][0]["detail"]
    assert "planer" in detail


def test_created_job_uses_zoom_link_of_room(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body(room="Room Vip")).json()["id"]
    info = client.get(f"/api/jobs/{jid}/join-info").json()
    assert info["meeting_id"] == "333333333"
    assert info["pwd"] == "vippw"


def test_room_mapping_case_and_space_insensitive(client, rooms):
    # "Room VIP" i "Room Vip " - odna komnata; pri odnom vremeni eto dedup
    a = client.post("/api/planer/meetings",
                    json=_body(room="Room VIP", title="A")).json()
    b = client.post("/api/planer/meetings",
                    json=_body(room="Room Vip ", title="A")).json()
    assert a["id"] == b["id"] and b["deduplicated"] is True
    # different rooms, same title -> different meetings
    ids = {client.post("/api/planer/meetings", json=_body(
        room=r, title="T",
        start_at=(PLANER + dt.timedelta(days=n)).isoformat())).json()["id"]
        for n, r in enumerate(["Room Gold", "Room silver"])}
    assert len(ids) == 2


def test_create_unknown_room_400(client, rooms):
    r = client.post("/api/planer/meetings", json=_body(room="Zoom Bronze"))
    assert r.status_code == 400
    assert "Bronze" in r.json()["detail"]


def test_create_room_without_preset_409(client):
    r = client.post("/api/planer/meetings", json=_body())
    assert r.status_code == 409


def test_missing_room_presets_startup_check(client):
    from mnema.core.planer_sync import missing_room_presets
    assert missing_room_presets() == ["Gold", "Silver", "VIP"]
    from mnema.core.presets_api import add_preset
    add_preset(title="Gold", meeting_link="https://us02web.zoom.us/j/111111111")
    assert missing_room_presets() == ["Silver", "VIP"]


def test_create_empty_title_422(client, rooms):
    r = client.post("/api/planer/meetings", json=_body(title="   "))
    assert r.status_code == 422


def test_create_end_before_start_422(client, rooms):
    r = client.post("/api/planer/meetings", json=_body(
        end_at=(PLANER - dt.timedelta(minutes=5)).isoformat()))
    assert r.status_code == 422


def test_create_retry_deduplicates(client, rooms):
    first = client.post("/api/planer/meetings", json=_body()).json()
    again = client.post("/api/planer/meetings", json=_body()).json()
    assert again["deduplicated"] is True
    assert again["id"] == first["id"]
    jobs = [j for j in client.get("/api/jobs").json() if j["topic"] == "Planerka"]
    assert len(jobs) == 1


def test_create_retry_after_launch_deduplicates(client, rooms):
    # set of dedup - zHivaya vstrecha: retry portala, dognavshiy zapusk, ne sodает dubl
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    assert client.post(f"/api/jobs/{jid}/status",
                       json={"status": "launching"}).status_code == 200
    again = client.post("/api/planer/meetings", json=_body()).json()
    assert again["deduplicated"] is True
    assert again["id"] == jid


def test_concurrent_create_no_twins(file_client):
    # parallel'nyye retry portala: SELECT dedupa + INSERT pod odnim lokom
    import threading
    from mnema.core.presets_api import add_preset
    add_preset(title="Gold", meeting_link="https://us02web.zoom.us/j/111111111?pwd=goldpw")
    add_preset(title="Silver", meeting_link="https://us02web.zoom.us/j/222222222?pwd=silvpw")
    add_preset(title="VIP", meeting_link="https://us06web.zoom.us/j/333333333?pwd=vippw")

    ids, errors = [], []

    def post():
        try:
            r = file_client.post("/api/planer/meetings", json=_body())
            if r.status_code != 200:
                errors.append(AssertionError(f"HTTP {r.status_code}: {r.text}"))
            else:
                ids.append(r.json()["id"])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=post) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(set(ids)) == 1
    jobs = [j for j in file_client.get("/api/jobs").json() if j["topic"] == "Planerka"]
    assert len(jobs) == 1


# ------------------------------------------------------------------ izmenenie

def test_update_by_title_changes_time(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body(
        end_at=(PLANER + dt.timedelta(hours=1)).isoformat())).json()["id"]
    new_start = PLANER + dt.timedelta(hours=2)
    r = client.patch("/api/planer/meetings", json={
        "title": "Planerka", "start_at": new_start.isoformat(),
        "end_at": (new_start + dt.timedelta(hours=1)).isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["id"] == jid
    assert as_utc(r.json()["start_at"]) == dt.datetime(2026, 11, 20, 9, 0, tzinfo=dt.timezone.utc)


def test_update_with_new_title(client, rooms):
    client.post("/api/planer/meetings", json=_body())
    r = client.patch("/api/planer/meetings", json={
        "title": "Planerka", "start_at": PLANER.isoformat(),
        "new_title": "Planerka (perenesena)"})
    assert r.status_code == 200
    assert r.json()["topic"] == "Planerka (perenesena)"


def test_update_not_found_404(client, rooms):
    r = client.patch("/api/planer/meetings", json={
        "title": "Net takoy", "start_at": PLANER.isoformat()})
    assert r.status_code == 404


def test_update_by_job_id(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    r = client.patch("/api/planer/meetings", json={
        "title": "lyuboe", "start_at": (PLANER + dt.timedelta(hours=3)).isoformat(),
        "job_id": jid})
    assert r.status_code == 200
    assert r.json()["id"] == jid


def test_update_started_meeting_422(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.patch("/api/planer/meetings", json={
        "title": "Planerka", "start_at": PLANER.isoformat()})
    assert r.status_code == 422


def test_update_end_before_start_422(client, rooms):
    client.post("/api/planer/meetings", json=_body())
    r = client.patch("/api/planer/meetings", json={
        "title": "Planerka", "start_at": PLANER.isoformat(),
        "end_at": (PLANER - dt.timedelta(minutes=1)).isoformat()})
    assert r.status_code == 422


# ------------------------------------------------------------------ udalenie

def test_delete_by_title_cancels(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    r = client.delete("/api/planer/meetings", params={"title": "Planerka"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert r.json()["already_cancelled"] is False
    assert client.get(f"/api/jobs/{jid}").json()["status"] == "cancelled"


def test_delete_retry_idempotent(client, rooms):
    client.post("/api/planer/meetings", json=_body())
    client.delete("/api/planer/meetings", params={"title": "Planerka"})
    r = client.delete("/api/planer/meetings", params={"title": "Planerka"})
    assert r.status_code == 200
    assert r.json()["already_cancelled"] is True


def test_delete_not_found_404(client, rooms):
    r = client.delete("/api/planer/meetings", params={"title": "Net takoy"})
    assert r.status_code == 404


def test_delete_disambiguates_by_date(client, rooms):
    d2 = PLANER + dt.timedelta(days=1)
    id1 = client.post("/api/planer/meetings", json=_body()).json()["id"]
    id2 = client.post("/api/planer/meetings", json=_body(start_at=d2.isoformat())).json()["id"]
    ambiguous = client.delete("/api/planer/meetings", params={"title": "Planerka"})
    assert ambiguous.status_code == 409
    r = client.delete("/api/planer/meetings", params={"title": "Planerka", "date": "2026-11-21"})
    assert r.status_code == 200
    assert r.json()["id"] == id2
    assert client.get(f"/api/jobs/{id1}").json()["status"] == "scheduled"


def test_date_filter_deeper_than_limit(client, rooms):
    # date is a SQL predicate: target found even when it is not in the freshest
    # 10 rows of the title (the limit is only the ambiguity guard)
    oldest = None
    for n in range(14):  # 14 future meetings with the same title
        jid = client.post("/api/planer/meetings", json=_body(
            start_at=(PLANER + dt.timedelta(days=n + 1)).isoformat())).json()["id"]
        oldest = jid if n == 0 else oldest
    r = client.delete("/api/planer/meetings",
                      params={"title": "Planerka", "date": "2026-11-21"})
    assert r.status_code == 200, r.text
    assert r.json()["id"] == oldest


def test_delete_uploading_cancels_via_title(client, rooms):
    # uploading — otsenyaemый status (cancel_job ego podderzhlivaet): otkaz
    # po title i po job_id dolzhny sovpadat
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    assert client.post(f"/api/jobs/{jid}/status",
                       json={"status": "uploading"}).status_code == 200
    r = client.delete("/api/planer/meetings", params={"title": "Planerka"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"


def test_delete_uploading_by_job_id_matches_title_path(client, rooms):
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "uploading"})
    r = client.delete("/api/planer/meetings", params={"title": "x", "job_id": jid})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"


def test_patch_planer_error_status_shapes(client, rooms):
    # exception_handler: PlanerError -> HTTP code v tom zhe formate, chto HTTPException
    r = client.patch("/api/planer/meetings",
                     json={"title": "", "start_at": PLANER.isoformat()})
    assert r.status_code == 422
    assert r.json() == {"detail": "Название встречи не может быть пустым"}


# -------------------------------------------------- vneshniy fayl komnat

ROOMS_JSON = '{"Room Platinum": "Platinum"}'


def test_custom_rooms_file_room_resolves(client, tmp_path, monkeypatch):
    rooms_file = tmp_path / "planer_rooms.json"
    rooms_file.write_text(ROOMS_JSON, encoding="utf-8")
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    from mnema.core.presets_api import add_preset
    add_preset(title="Platinum", meeting_link="https://us02web.zoom.us/j/999999999?pwd=pltpw")
    r = client.post("/api/planer/meetings", json=_body(room="Room Platinum"))
    assert r.status_code == 200, r.text
    info = client.get(f"/api/jobs/{r.json()['id']}/join-info").json()
    assert info["meeting_id"] == "999999999"
    # default rooms are gone when the external file is active
    gone = client.post("/api/planer/meetings", json=_body(room="Room Gold", title="G"))
    assert gone.status_code == 400
    assert "Room Platinum" in gone.json()["detail"]


def test_rooms_file_hot_reload(client, rooms, tmp_path, monkeypatch):
    # pravka fil' podhvatyvaetsya bez restarta (kesh po mtime/size)
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text(ROOMS_JSON, encoding="utf-8")
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    assert client.post("/api/planer/meetings",
                       json=_body(room="Room Gold", title="G")).status_code == 400
    rooms_file.write_text('{"Room Gold": "Gold", "Room Platinum": "Platinum"}',
                          encoding="utf-8")
    r = client.post("/api/planer/meetings", json=_body(room="Room Gold", title="G"))
    assert r.status_code == 200, r.text


def test_rooms_file_case_insensitive(client, rooms, tmp_path, monkeypatch):
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text('{"  Room VIP  ": "VIP"}', encoding="utf-8")
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    r = client.post("/api/planer/meetings", json=_body(room="Room vip"))
    assert r.status_code == 200, r.text


def test_rooms_file_broken_json_falls_back(client, rooms, tmp_path, monkeypatch):
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text("{ not json", encoding="utf-8")
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    r = client.post("/api/planer/meetings", json=_body())  # default karta: Room Gold
    assert r.status_code == 200, r.text


def test_rooms_file_invalid_content_falls_back(client, rooms, tmp_path, monkeypatch):
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text('{"Zoom X": "  "}', encoding="utf-8")  # pustyj preset
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    r = client.post("/api/planer/meetings", json=_body())
    assert r.status_code == 200, r.text


def test_rooms_file_missing_falls_back(client, rooms, tmp_path, monkeypatch):
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(tmp_path / "nope.json"))
    r = client.post("/api/planer/meetings", json=_body())
    assert r.status_code == 200, r.text


def test_missing_room_presets_uses_file(client, tmp_path, monkeypatch):
    rooms_file = tmp_path / "rooms.json"
    rooms_file.write_text('{"Room Platinum": "Platinum", "Room Gold": "Gold"}',
                          encoding="utf-8")
    monkeypatch.setenv("PLANER_ROOMS_FILE", str(rooms_file))
    from mnema.core.planer_sync import missing_room_presets
    assert missing_room_presets() == ["Platinum", "Gold"]
    from mnema.core.presets_api import add_preset
    add_preset(title="Gold", meeting_link="https://us02web.zoom.us/j/111111111")
    assert missing_room_presets() == ["Platinum"]


def test_delete_started_recording_allowed(client, rooms):
    # udalenie iz portala nachavsheysya zapisi = otkaz s ostanovkoy web-bot
    jid = client.post("/api/planer/meetings", json=_body()).json()["id"]
    client.post(f"/api/jobs/{jid}/status", json={"status": "launching"})
    client.post(f"/api/jobs/{jid}/status", json={"status": "recording"})
    r = client.delete("/api/planer/meetings", params={"title": "Planerka"})
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled"
