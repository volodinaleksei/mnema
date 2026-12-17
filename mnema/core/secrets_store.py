"""Код для пароля встречи: pwd хранится как pwd_ref, в логи не пишется (6.2/HT-3).

v1 — простой reference-store в БД-зависимом файле (не git). При подключении
vault просто меняется этот модуль.

Запись атомарная (temp + os.replace) и под flock: параллельные store/delete
(планировщик + web API) несут все пароли вместе — без локов last-writer-wins
терял entries, а несмывшийся write мог превратить файл в пустой JSON.
"""
from __future__ import annotations

import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path


def _store_path() -> Path:
    base = os.environ.get("DATA_DIR", "/data")
    p = Path(base) / "secrets"
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p / "meeting_pwd.json"


@contextmanager
def _locked(path: Path):
    """Кросс-процессный advisory-lock над соседним .lock файлом."""
    import fcntl
    lock_path = path.with_suffix(path.suffix + ".lock")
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
        if not isinstance(data, dict):
            raise ValueError("secret store is not a JSON object")
        return data
    except (OSError, ValueError):
        if strict:
            raise RuntimeError(
                f"secret store {path} повреждён; не перезаписываю его — "
                "восстановите файл из бэкапа") from None
        return {}  # побитый/пустой файл при чтении — не падаем


def _fsync_dir(path: Path) -> None:
    """fsync каталога: dentry/temp-inode и сам rename должны пережить потерю
    питания, иначе «атомарная» запись выглядит как пустой файл (аудит 12.2026)."""
    try:
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _write_locked(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    # 0600 при создании (а не chmod после): окно читаемости паролей сводится к 0
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data))
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(path)
        os.replace(tmp, path)
        _fsync_dir(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def store_pwd(job_key: str, pwd: str) -> str:
    ref = f"pwdref:{secrets.token_hex(8)}"
    path = _store_path()
    with _locked(path):
        data = _read(path, strict=True)
        data[ref] = pwd
        _write_locked(path, data)
    return ref


def get_pwd(pwd_ref: str | None) -> str | None:
    if not pwd_ref:
        return None
    path = _store_path()
    if not path.exists():
        return None
    return _read(path).get(pwd_ref)


def delete_pwd(pwd_ref: str | None) -> None:
    if not pwd_ref:
        return
    path = _store_path()
    if not path.exists():
        return
    with _locked(path):
        data = _read(path, strict=True)
        if pwd_ref in data:
            del data[pwd_ref]
            _write_locked(path, data)
