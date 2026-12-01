// Тесты ffmpeg-helpers ремонта (webm_fix.js) на реальном ffmpeg.
// Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { decodedAudioSeconds, reencodeWebm } from "../src/webm_fix.js";

const hasFfmpeg = spawnSync("ffmpeg", ["-version"]).status === 0;

function streamedWebm(dir, seconds = 6) {
  // webm без cues/duration (как у Chrome MediaRecorder): probe=N/A, декод живой
  const r = spawnSync("ffmpeg", ["-v", "error", "-f", "lavfi",
    `-i`, `sine=frequency=440:duration=${seconds}`,
    "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", "-f", "webm", "pipe:1"]);
  const p = path.join(dir, `s${seconds}.webm`);
  fs.writeFileSync(p, r.stdout);
  return p;
}

test("decodedAudioSeconds: streamed webm без probe-метаданных считывается",
  { skip: !hasFfmpeg && "нужен ffmpeg" }, async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "webmfix-"));
    const p = streamedWebm(dir, 6);
    const d = await decodedAudioSeconds(p);
    assert.ok(d >= 4.5 && d <= 7.5, `декод ${d} с, ожидалось 6 с`);
  });

test("decodedAudioSeconds: garbage и несуществующий файл дают 0",
  { skip: !hasFfmpeg && "нужен ffmpeg" }, async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "webmfix-"));
    const bad = path.join(dir, "bad.webm");
    fs.writeFileSync(bad, Buffer.concat(Array(50).fill(Buffer.from("garbage!!"))));
    assert.equal(await decodedAudioSeconds(bad), 0);
    assert.equal(await decodedAudioSeconds(path.join(dir, "net.webm")), 0);
  });

test("reencodeWebm: из пострадавшего контейнера делает чистый с probe",
  { skip: !hasFfmpeg && "нужен ffmpeg" }, async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "webmfix-"));
    const src = streamedWebm(dir, 6);
    const dst = path.join(dir, "fixed.webm");
    assert.equal(await reencodeWebm(src, dst), true);
    const probe = spawnSync("ffprobe", ["-v", "error", "-show_entries",
      "format=duration", "-of", "default=nw=1:nk=1", dst], { encoding: "utf8" });
    const dur = parseFloat(probe.stdout);
    assert.ok(dur >= 4.5 && dur <= 7.5, `probe после reencode: ${dur}`);
  });

test("reencodeWebm: garbage — False без создания выхода",
  { skip: !hasFfmpeg && "нужен ffmpeg" }, async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "webmfix-"));
    const bad = path.join(dir, "bad.webm");
    fs.writeFileSync(bad, Buffer.concat(Array(50).fill(Buffer.from("garbage!!"))));
    const dst = path.join(dir, "fixed.webm");
    assert.equal(await reencodeWebm(bad, dst), false);
  });
