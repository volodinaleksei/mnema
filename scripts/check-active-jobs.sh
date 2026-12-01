#!/usr/bin/env bash
# Проверка активных записей (живых встреч web-bot) по ответу GET /api/jobs.
#
# Вход: JSON-список job — файлом аргументом или со stdin ("-").
# Выход: 0 — активных нет; 1 — есть активные (печатает их в stdout);
#         2 — ввод не читается / не списком (API не отвечал).
#
# Активные статусы: launching, recording, uploading — в них web-bot держит
# живой браузер, а `compose up -d --force-recreate web-bot` убьёт его посреди
# встречи (обрыв записи посреди встречи).
# P1-2: + processing — `--force-recreate worker` рвёт ASR/диаризацию на GPU
# посреди конвейера; job зависал в processing без восстановления.
set -euo pipefail

src="${1:--}"
if [ "$src" = "-" ]; then
    json="$(cat)"
else
    json="$(cat "$src")"
fi

PY='import json, sys

try:
    jobs = json.load(sys.stdin)
except Exception:
    sys.exit(2)
if not isinstance(jobs, list):
    sys.exit(2)

ACTIVE = {"launching", "recording", "uploading", "processing"}
bad = [j for j in jobs if isinstance(j, dict) and j.get("status") in ACTIVE]
for j in bad:
    print("  #{} {}: {} (start {})".format(
        j.get("id"), j.get("status"), j.get("topic") or "", j.get("start_at") or "?"))
sys.exit(1 if bad else 0)'

printf '%s' "$json" | python3 -c "$PY"
