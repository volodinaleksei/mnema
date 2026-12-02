// Чистые помощники защиты записи от потери аудио.
// Запуск тестов: node --test web-bot/test/
//
// Логика выехала сюда из recorder.js для тестов без playwright:
//  1) Идемпотентная запись чанка по absolute-offset: страничка отдаёт
//     каждый chunk с накопительным смещением (off) в окне; Node пишет
//     чанк на диск в его точное место. Ошибка записи (ENOSPC/IO) больше
//     не теряет данные — нет ack, повторный drain запишет то же самое
//     (пропуски заливаются нулями, таймлайн сохраняется).
//  2) Решение о revive MediaRecorder/AudioContext по данным статуса страницы.
//  3) Имена сырых сегментов оконного рекорда для salvage.
import fs from "node:fs";

// Дописывает buffer до конца начиная с position: write(2) на регулярном
// файле может вернуть короткое число байт (часть записана, затем ENOSPC)
// без исключения. Без цикла ack обгонял фактически записанное, и
// страница удаляла из памяти ещё не записанный хвост чанка —
// безвозвратная потеря аудио. При исключении ack не движется, повторный
// drain перезапишет те же байты в те же позиции (идемпотентно).
// writeSync передаётся параметром для тестов (stub коротких записей).
export function writeAllSync(fd, buffer, position, writeSync = fs.writeSync) {
  let done = 0;
  while (done < buffer.length) {
    const n = writeSync(fd, buffer, done, buffer.length - done, position + done);
    if (!(n > 0)) throw new Error("writeAllSync: zero progress (disk full?)");
    done += n;
  }
  return done;
}

// План дописи чанка длиной len со смещением off, если на диске уже
// лежит existing байт записанного впереди континуально.
// Возврат null — chunk уже полностью на диске (повторный после не-ack drain).
// Иначе {zeros, sliceFrom}: перед чанком дописать zeros нулями (пропуск —
// страница сбросила с памяти чанки с часа отказов записи; время не
// съезжает), а из чего есть писать с индекса sliceFrom.
export function chunkWritePlan(existing, off, len) {
  if (!(len > 0) || !(off >= 0) || !Number.isFinite(off) || !Number.isFinite(len)) {
    return null;
  }
  if (off + len <= existing) return null;
  return { zeros: Math.max(0, off - existing), sliceFrom: Math.max(0, existing - off) };
}

// Нужен ли revive пайплайна: окно вооружено (arm), но запись не идёт —
// MediaRecorder умер (inactive) или AudioContext заснул (suspended).
// closed AudioContext не разбудится в этом же контексте (новые дорожки
// пересоздадут пайплайн через ensurePipeline) — не ловить.
export function needsRevive({ armed, win, recording, ctxState }) {
  if (!armed) return false;
  if (!(win >= 1)) return false;
  if (ctxState === "closed") return false;
  if (recording && ctxState === "running") return false;
  return true;
}

// Разобрать имя сырого сегмента: raw.<n>_w<W>.webm -> {n, w} | null.
export function shouldAbortWait(stopRequested, nowMs, deadlineMs) {
  return stopRequested === true || nowMs >= deadlineMs;
}

export function parseRawSegName(name) {
  const m = /^raw\.(\d+)_w(\d+)\.webm$/.exec(name);
  if (!m) return null;
  return { n: parseInt(m[1], 10), w: parseInt(m[2], 10) };
}
