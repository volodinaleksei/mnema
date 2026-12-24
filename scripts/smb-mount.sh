#!/usr/bin/env bash
# Один раз на GPU-хосте: подготовить CIFS-маунт самба-шары для выгрузки.
# Скрипт НЕ вносит правки fstab молча — выводит готовую инструкцию
# и выполняет только установку cifs-utils и (после подтверждения) mount -a.
#
# Использование:
#   SERVER=//fileserver/mnema SHARE-не-важно, см. полный путь ниже
#   SMB_PATH='//fileserver/mnema-export' SMB_USER=mnema SMB_DOMAIN=WORKGROUP ./scripts/smb-mount.sh
#
# Пароли в git НЕ попадают: только /etc/samba/creds.mnema на хосте и .env (untracked).
set -euo pipefail

MOUNT_POINT="${MOUNT_POINT:-/mnt/mnema-export}"
CREDS_FILE="${CREDS_FILE:-/etc/samba/creds.mnema}"
SMB_PATH="${SMB_PATH:?УКАЖИТЕ SMB_PATH, напр. //fileserver/share}"
SMB_USER="${SMB_USER:?УКАЖИТЕ SMB_USER}"
SMB_DOMAIN="${SMB_DOMAIN:-}"

if [[ $EUID -ne 0 ]]; then
  echo "Запустите от root (скрипт трогает /etc): sudo $0" >&2
  exit 1
fi

echo "==> 1. cifs-utils"
if ! command -v mount.cifs >/dev/null 2>&1; then
  apt-get update -qq && apt-get install -y cifs-utils
else
  echo "уже установлен"
fi

echo "==> 2. credentials: $CREDS_FILE (интерактивно, без параметров командной строки)"
if [[ ! -f "$CREDS_FILE" ]]; then
  mkdir -p "$(dirname "$CREDS_FILE")"
  umask 077
  {
    echo "username=$SMB_USER"
    read -rs -p "Password: " pw && echo "password=$pw"
    [[ -n "$SMB_DOMAIN" ]] && echo "domain=$SMB_DOMAIN"
  } > "$CREDS_FILE"
  chmod 600 "$CREDS_FILE"
  echo "создан $CREDS_FILE (chmod 600)"
else
  echo "уже есть — пропускаю (правьте вручную при необходимости)"
fi

SMB_UID="${SMB_UID:-10001}"
SMB_GID="${SMB_GID:-10001}"
FSTAB_LINE="$SMB_PATH $MOUNT_POINT cifs credentials=$CREDS_FILE,vers=3.0,iocharset=utf8,uid=$SMB_UID,gid=$SMB_GID,file_mode=0664,dir_mode=0775,_netdev,noserverino 0 0"

echo
echo "==> 3. Добавьте в /etc/fstab (скрипт НЕ правит fstab автоматически):"
echo "    $FSTAB_LINE"
echo
read -r -p "Выполнить mkdir + mount -a сейчас? [y/N] " ans
if [[ "${ans,,}" == "y" ]]; then
  mkdir -p "$MOUNT_POINT"
  mount -a
  # Аудит 12.2026: без проверки mountpoint маркер .mnema-export ложно
  # подтверждал бы «шара смонтирована», даже если fstab не отредактирован
  # (mount -a no-op) и точка монтирования осталась обычным локальным
  # каталогом — retention тогда удалял бы исходники, «выгруженные» на диск.
  if ! mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
    echo "ОШИБКА: $MOUNT_POINT НЕ является точкой монтирования — fstab не" >&2
    echo "отредактирован или mount -a не примонтировал запись). Маркер" >&2
    echo ".mnema-export не создаю: retention должен остаться fail-closed." >&2
    echo "Добавьте строку в /etc/fstab и выполните: sudo mount $MOUNT_POINT" >&2
    exit 1
  fi
  # fstype cifs: findmnt есть в util-linux (обычно на хосте); если его нет —
  # пропускаем проверку типа (mountpoint уже исключил локальный каталог).
  if command -v findmnt >/dev/null 2>&1; then
    FSTYPE="$(findmnt -n -o FSTYPE --mount-point "$MOUNT_POINT" 2>/dev/null || true)"
    if [[ -n "$FSTYPE" && "$FSTYPE" != "cifs" ]]; then
      echo "ОШИБКА: $MOUNT_POINT смонтирована как '$FSTYPE', а не cifs —" >&2
      echo "маркер .mnema-export не создаю (fail-closed retention)." >&2
      exit 1
    fi
  else
    echo "ВНИМАНИЕ: findmnt не найден — тип ФС не проверен (только mountpoint)" >&2
  fi
  TEST_FILE="$MOUNT_POINT/.mnema-write-test.$$"
  MARKER="$MOUNT_POINT/.mnema-export"
  if command -v setpriv >/dev/null 2>&1; then
    if setpriv --reuid="$SMB_UID" --regid="$SMB_GID" --clear-groups \
        touch "$TEST_FILE" 2>/dev/null; then
      rm -f "$TEST_FILE"
      # Маркер цели выгрузки: retention удаляет исходники только при его
      # наличии (в контейнере виден как /export/.mnema-export).
      setpriv --reuid="$SMB_UID" --regid="$SMB_GID" --clear-groups \
        touch "$MARKER" 2>/dev/null || echo "не удалось создать $MARKER" >&2
      echo "OK: $MOUNT_POINT доступен на запись от uid $SMB_UID"
    else
      echo "НАСТОРОЖЕННОСТЬ: $MOUNT_POINT НЕ доступен на запись от uid $SMB_UID" >&2
      echo "Проверьте uid=/gid= в fstab (сейчас uid=$SMB_UID,gid=$SMB_GID)" >&2
      exit 1
    fi
  elif touch "$TEST_FILE" 2>/dev/null; then
    rm -f "$TEST_FILE"
    touch "$MARKER" 2>/dev/null || echo "не удалось создать $MARKER" >&2
    echo "OK: $MOUNT_POINT доступен на запись (проверено от root; setpriv не найден)" >&2
  else
    echo "НАСТОРОЖЕННОСТЬ: $MOUNT_POINT НЕ доступен на запись" >&2
    exit 1
  fi
else
  echo "Настройка fstab остановлена вручную; после правки — sudo mount -a"
fi

echo
echo "==> 4. .env docker compose (на сервере, untracked) — добавить: "
echo "    EXPORT_HOST_DIR=$MOUNT_POINT"
echo "    EXPORT_DIR=/export"
echo "    заново: docker compose -f docker-compose.yml -f docker-compose.gpu.yml -f docker-compose.override.yml up -d"
