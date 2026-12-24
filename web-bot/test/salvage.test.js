// Тесты salvage.js: сборка финальной записи по сырым сегментам на диске
// (сценарии убитого/перезапущенного web-bot). Нужны ffmpeg/ffprobe.
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { execFileSync } from "node:child_process";
import { rawSegsFromDisk, salvageFromDisk, salvageFailure } from "../src/salvage.js";

function haveFfmpeg() {
  try { execFileSync("ffmpeg", ["-version"], { stdio: "ignore" }); return true; }
  catch { return false; }
}

test("salvageFailure: no_output завершает job, а не молчит", () => {
  const failure = salvageFailure({ ok: false, fail_reason: "no_output" });
  assert.equal(failure.status, "failed");
  assert.equal(failure.fail_reason, "no_output");
  assert.ok(failure.error);
});

test("salvageFailure: no_raw_segments даёт recording_lost", () => {
  const failure = salvageFailure({ ok: false, fail_reason: "no_raw_segments" });
  assert.equal(failure.status, "failed");
  assert.equal(failure.fail_reason, "recording_lost");
});

test("salvageFailure: успешный salvage не даёт failure", () => {
  assert.equal(salvageFailure({ ok: true }), null);
});

// webm как у MediaRecorder: без cues/duration (streamed), чтобы пройти
// весь путь finalize с валидацией.
function streamedWebm(p, seconds) {
  const data = execFileSync("ffmpeg", ["-v", "error", "-f", "lavfi",
    "-i", `sine=frequency=440:duration=${seconds}`, "-c:a", "libopus",
    "-b:a", "64k", "-ar", "48000", "-f", "webm", "pipe:1"]);
  fs.writeFileSync(p, data);
  return p;
}

function fileWebm(p, seconds) {
  execFileSync("ffmpeg", ["-v", "error", "-f", "lavfi",
    "-i", `sine=frequency=440:duration=${seconds}`, "-c:a", "libopus",
    "-b:a", "64k", "-ar", "48000", "-f", "webm", p]);
  return p;
}

test("rawSegsFromDisk: последовательные сегменты — эпоха со сдвигом на байты, прочие файлы игнор", async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  // <256b сегменты filterUsableSegs отбрасывает — делаем >1KiB каждому
  fs.writeFileSync(path.join(d, "raw.0_w1.webm"), Buffer.alloc(8000));
  fs.writeFileSync(path.join(d, "raw.2_w2.webm"), Buffer.alloc(16000));
  fs.writeFileSync(path.join(d, "raw.1_w2.webm.p0.webm"), Buffer.alloc(100));
  fs.writeFileSync(path.join(d, "meeting.wav"), Buffer.alloc(50));
  fs.writeFileSync(path.join(d, "raw.webm"), Buffer.alloc(999));
  // последовательная запись (reload/revive): интервалы не должны перекрываться
  const T = 1_700_000_000_000;
  fs.utimesSync(path.join(d, "raw.0_w1.webm"), new Date(T), new Date(T));
  fs.utimesSync(path.join(d, "raw.2_w2.webm"), new Date(T + 60_000), new Date(T + 60_000));
  const segs = rawSegsFromDisk(d);
  assert.deepEqual(segs.map((s) => s.n), [0, 2], "только сырые сегменты без нарезки/результата");
  assert.equal(segs[0].bytes, 8000);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, Math.round(8000 / 8), "оценка эпох: +bytes/8 ms");
});

test("rawSegsFromDisk: параллельные окна (перекрывающиеся mtime) делят эпоху кластера", async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  // два фрейма пишут одно время: интервалы [T-1с, T] и [T-2с, T] перекрываются
  fs.writeFileSync(path.join(d, "raw.0_w1.webm"), Buffer.alloc(8000));
  fs.writeFileSync(path.join(d, "raw.1_w2.webm"), Buffer.alloc(16000));
  const T = 1_700_000_000_000;
  fs.utimesSync(path.join(d, "raw.0_w1.webm"), new Date(T), new Date(T));
  fs.utimesSync(path.join(d, "raw.1_w2.webm"), new Date(T), new Date(T));
  const segs = rawSegsFromDisk(d);
  assert.deepEqual(segs.map((s) => s.n), [0, 1]);
  assert.equal(segs[0].epochMs, 0);
  assert.equal(segs[1].epochMs, 0, "параллельная ветка не уезжает на байты первой");
});

test("rawSegsFromDisk: один сегмент — эпоха 0", async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  fs.writeFileSync(path.join(d, "raw.0_w1.webm"), Buffer.alloc(8000));
  const segs = rawSegsFromDisk(d);
  assert.equal(segs.length, 1);
  assert.equal(segs[0].epochMs, 0);
});

test("rawSegsFromDisk: пустой/отсутствующий каталог — [], не падение", async () => {
  assert.deepEqual(rawSegsFromDisk("/nonexistent/xyz"), []);
});

test("salvage: уже finalize (raw.webm есть) — отдай пути, не пересобирай",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "77");
  fs.mkdirSync(jobDir, { recursive: true });
  fileWebm(path.join(jobDir, "raw.webm"), 3);
  const cfg = { dataDir: d };
  const res = await salvageFromDisk(77, cfg);
  assert.equal(res.ok, true);
  assert.equal(res.already_finalized, true);
  assert.equal(res.end_reason, "already_finalized");
  assert.ok(res.sizes.webm > 0);
});

test("salvage: сырые без финальных и не больше MIN_SEGMENT_BYTES — no_raw_segments", async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "78");
  fs.mkdirSync(jobDir, { recursive: true });
  fs.writeFileSync(path.join(jobDir, "raw.0_w1.webm"), Buffer.alloc(10));
  const res = await salvageFromDisk(78, { dataDir: d });
  assert.equal(res.ok, false);
  assert.equal(res.fail_reason, "no_raw_segments");
});

test("salvage: сырые сегменты -> finalize создаёт raw.webm/meeting.mp3",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "42");
  fs.mkdirSync(jobDir, { recursive: true });
  streamedWebm(path.join(jobDir, "raw.0_w1.webm"), 4);
  const res = await salvageFromDisk(42, { dataDir: d });
  assert.equal(res.ok, true, `salvage даёт ok; fail=${res.fail_reason}`);
  assert.ok(fs.existsSync(path.join(jobDir, "raw.webm")));
  assert.ok(res.duration_s >= 2, `длительность из декода: ${res.duration_s}`);
  assert.ok(res.sizes.webm > 1000);
});

test("salvage: пустой каталог job — no_raw_segments", async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  fs.mkdirSync(path.join(d, "jobs", "79"), { recursive: true });
  const res = await salvageFromDisk(79, { dataDir: d });
  assert.equal(res.ok, false);
  assert.equal(res.fail_reason, "no_raw_segments");
});

test("salvage: итог-тишина при больших сырых фрагментах — suspect, сырые СОХРАНЯЮТСЯ (регрессия job 24)",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "24");
  fs.mkdirSync(jobDir, { recursive: true });
  // молчаливый читаемый сегмент + большой нечитаемый фрагмент с реальным аудио
  streamedWebm(path.join(jobDir, "raw.0_w1.webm"), 2);
  fs.writeFileSync(path.join(jobDir, "raw.1_w1.webm"), Buffer.alloc(2_000_000, 0x41));
  const events = [];
  const res = await salvageFromDisk(24, { dataDir: d }, (e, det) => events.push([e, det]));
  assert.equal(res.ok, true);
  assert.ok(fs.existsSync(path.join(jobDir, "raw.webm")), "финальный webm на месте");
  assert.ok(fs.existsSync(path.join(jobDir, "raw.1_w1.webm")),
    "подозрительный сырой сегмент не удалён");
  assert.ok(fs.existsSync(path.join(jobDir, "raw.0_w1.webm")),
    "молчаливый сырой сегмент не удалён");
  assert.ok(events.some(([e, det]) => e === "error" && /под вопросом/.test(det)),
    `events: ${JSON.stringify(events)}`);
});

test("salvage: два читаемых сегмента — микс жив, сырые удаляются", { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "43");
  fs.mkdirSync(jobDir, { recursive: true });
  streamedWebm(path.join(jobDir, "raw.0_w1.webm"), 2);
  streamedWebm(path.join(jobDir, "raw.1_w1.webm"), 2);
  const res = await salvageFromDisk(43, { dataDir: d });
  assert.equal(res.ok, true);
  assert.ok(fs.existsSync(path.join(jobDir, "raw.webm")));
  assert.ok(!fs.existsSync(path.join(jobDir, "raw.0_w1.webm")), "сырые после успешного микса удалены");
});

test("salvage: два последовательных сегмента — микс со сдвигом adelay, а не наложение в t=0",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "51");
  fs.mkdirSync(jobDir, { recursive: true });
  const a = path.join(jobDir, "raw.0_w1.webm");
  const b = path.join(jobDir, "raw.1_w1.webm");
  streamedWebm(a, 4);
  streamedWebm(b, 4);
  // последовательная запись (revive/reload): интервалы записи не перекрываются
  const T = Date.now() - 120_000;
  fs.utimesSync(a, new Date(T), new Date(T));
  fs.utimesSync(b, new Date(T + 20_000), new Date(T + 20_000));
  const expectedDelayS = Math.round(fs.statSync(a).size / 8) / 1000;
  const res = await salvageFromDisk(51, { dataDir: d });
  assert.equal(res.ok, true, `fail=${res.fail_reason}`);
  // сдвиг второй ветки применён: итог ≈ длине первой + задержка, а не наложение
  // в t=0 (база через || Date.now() обнуляла все adelay — регрессия аудита)
  assert.ok(res.duration_s >= 4 + expectedDelayS * 0.7,
    `adelay применён: ${res.duration_s} с при ожидании ` +
    `>= ${(4 + expectedDelayS * 0.7).toFixed(1)} с`);
});

test("salvage: два параллельных окна — общая эпоха, итог ≈ длине одной ветки",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "52");
  fs.mkdirSync(jobDir, { recursive: true });
  const a = path.join(jobDir, "raw.0_w1.webm");
  const b = path.join(jobDir, "raw.1_w2.webm");
  streamedWebm(a, 4);
  streamedWebm(b, 4);
  // параллельные фреймы пишут одно время: mtime в пределах полусекунды
  const T = Date.now() - 60_000;
  fs.utimesSync(a, new Date(T), new Date(T));
  fs.utimesSync(b, new Date(T + 500), new Date(T + 500));
  const res = await salvageFromDisk(52, { dataDir: d });
  assert.equal(res.ok, true, `fail=${res.fail_reason}`);
  assert.ok(res.duration_s >= 3 && res.duration_s <= 5.5,
    `параллельные ветки в одной шкале (итог ≈ 4 с, а не сумма ~8 с): ${res.duration_s}`);
});

test("salvage: старые leftover-ы прошлого проц-а не включаются в сборку (audit 28ac08e)",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "44");
  fs.mkdirSync(jobDir, { recursive: true });
  // leftover suspect-проц-а двухдневной давности (30 с читаемого аудио)
  const oldP = path.join(jobDir, "raw.0_w1.webm");
  streamedWebm(oldP, 30);
  const OLD = (Date.now() - 2 * 86_400_000) / 1000;
  fs.utimesSync(oldP, OLD, OLD);
  // текущий проц: 2 с
  const fresh = path.join(jobDir, "raw.1_w1.webm");
  streamedWebm(fresh, 2);
  const res = await salvageFromDisk(44, { dataDir: d }, () => {});
  assert.equal(res.ok, true, `fail=${res.fail_reason}`);
  assert.ok(fs.existsSync(oldP), "старый leftover остался на диске нетронутым");
  assert.ok(!fs.existsSync(fresh), "сырые текущего проц-а удалены после успешного микса");
  assert.ok(res.duration_s >= 1.5 && res.duration_s < 5,
    `в микс только текущий проц (2 с), а не 32: ${res.duration_s}`);
});

test("salvage: crash посреди реэнкода — tmp не «уже finalize», raw.webm пересобирается",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "45");
  fs.mkdirSync(jobDir, { recursive: true });
  streamedWebm(path.join(jobDir, "raw.0_w1.webm"), 3);
  // обрывок реэнкода донора, оставленный crash-ем: до фикса ffmpeg писал
  // прямо в raw.webm, и такой обрывок признавался готовым результатом
  fs.writeFileSync(path.join(jobDir, `raw.webm.donor.${process.pid}.webm`),
    Buffer.alloc(500, 0x42));
  const res = await salvageFromDisk(45, { dataDir: d });
  assert.equal(res.ok, true, `fail=${res.fail_reason}`);
  assert.notEqual(res.already_finalized, true, "tmp не должен считаться finalize");
  assert.ok(res.duration_s >= 2, `пересборка из сырых: ${res.duration_s}`);
  assert.ok(!fs.readdirSync(jobDir).some((f) => f.includes(".donor.")),
    "tmp реэнкода убран");
});

test("salvage: битый raw.webm не считается already_finalized",
  { skip: !haveFfmpeg() }, async () => {
  const d = fs.mkdtempSync(path.join(os.tmpdir(), "salv-"));
  const jobDir = path.join(d, "jobs", "46");
  fs.mkdirSync(jobDir, { recursive: true });
  fs.writeFileSync(path.join(jobDir, "raw.webm"), Buffer.alloc(5000, 0x42));
  streamedWebm(path.join(jobDir, "raw.0_w1.webm"), 3);
  const res = await salvageFromDisk(46, { dataDir: d });
  assert.notEqual(res.already_finalized, true);
  assert.equal(res.ok, true, `fail=${res.fail_reason}`);
});
