"""Секреты приложения, заданные через web-UI (SMTP/IMAP/LLM/ASR/HF).

Отдельный файл на общем /data, а не таблица БД: значения не попадают в
дампы/бэкапы БД и не отдаются в API. Формат и защита — как у
secrets_store.py: 0600 при создании, atomic replace, flock на конкурентов.
Шифрование at-rest — следующий шаг; пока файл защищён правами и volume.
"""
from __future__ import annotations

import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path


def _store_path() -> Path:
    base = os.environ.get("DATA_DIR", "/data")
    return Path(base) / "secrets" / "app_secrets.json"


@contextmanager
def _locked(path: Path):
    """Кросс-процессный advisory-lock над соседним .lock файлом."""
    import fcntl
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read(path: Path, strict: bool = False) -> dict:
    if not path.exists():
        return {}
    if not path.is_symlink():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        if strict:
            raise RuntimeError(
                f"secret store {path} повреждён; не перезаписываю его — "
                "восстановите файл из бэкапа") from None
        return {}


def _fsync_dir(path: Path) -> None:
    """fsync каталога: без него os.replace может пережить падение лишь как
    запись в journal, и после потери питания файл останется пустым."""
    try:
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _stage_file(path: Path, data: dict) -> Path:
    """Пишет снапшот в новый temp-файл рядом с рабочим (не трогая его)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
            # содержимое и мета должны попасть на носитель ДО атомарной
            # подмены: иначе потеря питания оставляет рабочий файл
            # переименованным, но пустым/обрезанным (strict-чтение затем
            # блокирует секреты)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(path)
    return tmp


def _write_locked(path: Path, data: dict) -> None:
    tmp = _stage_file(path, data)
    os.replace(tmp, path)
    _fsync_dir(path)  # сам rename тоже должен пережить потерю питания


class Edit:
    """Изменяемый снапшот секретов под flock.

    Применение двухфазное: stage() пишет новый снапшот в temp-файл, commit()
    подменяет рабочий файл атомарно. Это позволяет вызывающему коду (настройки
    в БД) откатить свои изменения, если запись секретов не удалась: до commit()
    рабочий файл не тронут, а при исключении temp удаляется в edit().
    """

    def __init__(self, path: Path, data: dict) -> None:
        self._path = path
        self.data = data
        self._tmp: Path | None = None

    def stage(self) -> None:
        self.discard()
        self._tmp = _stage_file(self._path, self.data)

    def commit(self) -> None:
        if self._tmp is None:
            return
        os.replace(self._tmp, self._path)
        _fsync_dir(self._path)
        self._tmp = None

    def discard(self) -> None:
        if self._tmp is not None:
            self._tmp.unlink(missing_ok=True)
            self._tmp = None


@contextmanager
def edit():
    """Держит flock и отдаёт Edit; незакоммиченный temp чистится сам."""
    path = _store_path()
    with _locked(path):
        tx = Edit(path, _read(path, strict=True))
        try:
            yield tx
        finally:
            tx.discard()


def get_secret(name: str) -> str | None:
    path = _store_path()
    if not path.exists():
        return None
    value = _read(path).get(name)
    return value if isinstance(value, str) else None


def set_secret(name: str, value: str) -> None:
    """Пустое значение = удалить секрет (как «очистить» в UI)."""
    path = _store_path()
    if not value:
        delete_secret(name)
        return
    with _locked(path):
        data = _read(path, strict=True)
        data[name] = value
        _write_locked(path, data)


def delete_secret(name: str) -> None:
    path = _store_path()
    if not path.exists():
        return
    with _locked(path):
        data = _read(path, strict=True)
        if name in data:
            del data[name]
            _write_locked(path, data)
