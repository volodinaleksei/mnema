// P2-7: повтор подтверждения статуса launching (web-bot/src/launch_retry.js).
// Запуск: node --test web-bot/test/
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  LAUNCH_RETRY_DELAYS_MS, LAUNCH_RETRY_WINDOW_MS, confirmLaunch,
  isRetryableLaunchStatus, launchGiveUpDetail, launchRetryDelayMs,
} from "../src/launch_retry.js";

// Часы без реальных задержек: sleep сдвигает время, паузы записываются.
function fakeClock() {
  let t = 0;
  const sleeps = [];
  return {
    now: () => t,
    sleep: async (ms) => { sleeps.push(ms); t += ms; },
    sleeps,
    elapsed: () => t,
  };
}

// postStatus-заглушка: ответы по очереди (последний повторяется).
function responder(seq, calls = []) {
  let i = 0;
  const fn = async (jobId, status, failReason, error, attempts) => {
    calls.push({ jobId, status, failReason, error, attempts });
    const next = seq[Math.min(i, seq.length - 1)];
    i += 1;
    return typeof next === "function" ? next() : next;
  };
  fn.calls = calls;
  return fn;
}

test("launchRetryDelayMs: расписание 5s/15s/45s/2m/5m и потолок", () => {
  assert.deepEqual(LAUNCH_RETRY_DELAYS_MS, [5000, 15000, 45000, 120000, 300000]);
  assert.equal(launchRetryDelayMs(0), 5000);
  assert.equal(launchRetryDelayMs(1), 15000);
  assert.equal(launchRetryDelayMs(4), 300000);
  assert.equal(launchRetryDelayMs(99), 300000, "после расписания — потолок");
});

test("launchRetryDelayMs: мусор и пустое расписание не ломают вызов", () => {
  assert.equal(launchRetryDelayMs(-3), 5000);
  assert.equal(launchRetryDelayMs("abc"), 5000);
  assert.equal(launchRetryDelayMs(0, []), 0);
});

test("окно повторов меньше watchdog-а launching (30 мин)", () => {
  assert.equal(LAUNCH_RETRY_WINDOW_MS, 15 * 60 * 1000);
  assert.ok(LAUNCH_RETRY_WINDOW_MS < 30 * 60 * 1000);
});

test("isRetryableLaunchStatus: транспорт/5xx повторяем, 4xx — нет", () => {
  for (const s of [0, 408, 429, 500, 502, 503]) {
    assert.equal(isRetryableLaunchStatus(s), true, `status ${s}`);
  }
  for (const s of [400, 401, 404, 409, 422]) {
    assert.equal(isRetryableLaunchStatus(s), false, `status ${s}`);
  }
});

test("isRetryableLaunchStatus: отсутствие статуса = транспорт", () => {
  assert.equal(isRetryableLaunchStatus(undefined), true);
  assert.equal(isRetryableLaunchStatus(NaN), true);
});

test("confirmLaunch: первая же попытка ok — без пауз", async () => {
  const c = fakeClock();
  const post = responder([{ ok: true, status: 200, already: true }]);
  const res = await confirmLaunch({
    jobId: 7, postStatus: post, now: c.now, sleep: c.sleep,
  });
  assert.deepEqual(res, { ok: true, attempts: 1 });
  assert.deepEqual(c.sleeps, []);
  assert.equal(post.calls.length, 1);
  assert.equal(post.calls[0].status, "launching");
  assert.equal(post.calls[0].attempts, 1, "join_attempts=1 на старте");
});

test("confirmLaunch: повторяет 5xx и входит в запись после успеха", async () => {
  const c = fakeClock();
  const retries = [];
  const post = responder([
    { ok: false, status: 0, text: "ECONNREFUSED" },
    { ok: false, status: 503, text: "unavailable" },
    { ok: true, status: 200 },
  ]);
  const res = await confirmLaunch({
    jobId: 11, postStatus: post, now: c.now, sleep: c.sleep,
    stopCheckMs: Infinity, onRetry: (r) => retries.push(r),
  });
  assert.equal(res.ok, true);
  assert.equal(res.attempts, 3);
  assert.deepEqual(c.sleeps, [5000, 15000]);
  assert.equal(retries.length, 2);
  assert.equal(retries[0].attempt, 1);
  assert.equal(retries[0].status, 0);
  assert.equal(retries[0].text, "ECONNREFUSED");
  assert.equal(retries[0].delayMs, 5000);
  assert.equal(retries[1].delayMs, 15000);
});

test("confirmLaunch: 409 (отмена/недопустимый переход) не повторяется", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 409, text: "cancelled" }]);
  const res = await confirmLaunch({
    jobId: 12, postStatus: post, now: c.now, sleep: c.sleep,
  });
  assert.equal(res.ok, false);
  assert.equal(res.terminal, true);
  assert.equal(res.status, 409);
  assert.equal(res.attempts, 1);
  assert.deepEqual(c.sleeps, []);
});

test("confirmLaunch: 404 (задача удалена) не повторяется", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 404, text: "not found" }]);
  const res = await confirmLaunch({
    jobId: 13, postStatus: post, now: c.now, sleep: c.sleep,
  });
  assert.equal(res.terminal, true);
  assert.equal(res.status, 404);
});

test("confirmLaunch: окно вышло — exhausted с числом попыток", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 0, text: "timeout" }]);
  const res = await confirmLaunch({
    jobId: 14, postStatus: post, now: c.now, sleep: c.sleep,
    stopCheckMs: Infinity, windowMs: 10000, delays: [5000, 60000],
  });
  assert.equal(res.ok, false);
  assert.equal(res.exhausted, true);
  assert.equal(res.attempts, 3);
  assert.equal(res.status, 0);
  assert.equal(res.text, "timeout");
  assert.equal(res.windowMs, 10000);
  assert.deepEqual(c.sleeps, [5000, 5000], "задержка режется остатком окна");
  assert.equal(c.elapsed(), 10000, "суммарное ожидание не больше окна");
});

test("confirmLaunch: на последней попытке задержка не уходит за окно", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 503 }]);
  const res = await confirmLaunch({
    jobId: 15, postStatus: post, now: c.now, sleep: c.sleep,
    stopCheckMs: Infinity, windowMs: 20000, delays: [50000],
  });
  assert.equal(res.exhausted, true);
  assert.equal(res.attempts, 2);
  assert.deepEqual(c.sleeps, [20000]);
});

test("confirmLaunch: stop до первой попытки — ни одного POST launching", async () => {
  const c = fakeClock();
  const post = responder([{ ok: true, status: 200 }]);
  const res = await confirmLaunch({
    jobId: 16, postStatus: post, now: c.now, sleep: c.sleep,
    isCancelled: () => true,
  });
  assert.equal(res.ok, false);
  assert.equal(res.cancelled, true);
  assert.equal(res.attempts, 0);
  assert.equal(post.calls.length, 0, "launching не отправляется после stop");
  assert.deepEqual(c.sleeps, [], "ожидание не начинается после stop");
});

test("confirmLaunch: stop, пришедший после первого POST, прерывает повтор", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 500, text: "boom" }]);
  let cancelled = false;
  const res = await confirmLaunch({
    jobId: 18, postStatus: post, now: c.now, sleep: c.sleep,
    isCancelled: () => cancelled,
    onRetry: () => { cancelled = true; },
  });
  assert.equal(res.cancelled, true);
  assert.equal(res.attempts, 1);
  assert.equal(post.calls.length, 1);
});

test("confirmLaunch: stop во время backoff прерывает ожидание", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 0 }]);
  const res = await confirmLaunch({
    jobId: 17, postStatus: post, now: c.now, sleep: c.sleep,
    delays: [60000], stopCheckMs: 1000,
    isCancelled: () => c.now() >= 3000,
  });
  assert.equal(res.cancelled, true);
  assert.equal(c.elapsed(), 3000, "проверка stop каждую секунду");
  assert.equal(post.calls.length, 1);
});

test("confirmLaunch: нулевая задержка не превращается в hot loop", async () => {
  const c = fakeClock();
  const post = responder([{ ok: false, status: 0 }]);
  const res = await confirmLaunch({
    jobId: 19, postStatus: post, now: c.now, sleep: c.sleep,
    stopCheckMs: Infinity, windowMs: 1500, delays: [0],
  });
  assert.equal(res.exhausted, true);
  assert.equal(res.attempts, 3);
  assert.deepEqual(c.sleeps, [1000, 1000]);
});

test("confirmLaunch: onRetry получает текст ошибки для журнала", async () => {
  const c = fakeClock();
  const seen = [];
  const post = responder([{ ok: false, status: 502, text: "bad gateway" },
                          { ok: true }]);
  await confirmLaunch({
    jobId: 18, postStatus: post, now: c.now, sleep: c.sleep,
    stopCheckMs: Infinity, onRetry: (r) => seen.push(r),
  });
  assert.equal(seen[0].status, 502);
  assert.equal(seen[0].text, "bad gateway");
  assert.equal(seen[0].windowMs, LAUNCH_RETRY_WINDOW_MS);
});

test("launchGiveUpDetail: минуты, попытки, статус и ошибка", () => {
  const detail = launchGiveUpDetail({
    attempts: 5, status: 503, text: "unavailable", windowMs: 15 * 60 * 1000,
  });
  assert.match(detail, /15 мин/);
  assert.match(detail, /5 попыток/);
  assert.match(detail, /HTTP 503/);
  assert.match(detail, /unavailable/);
});

test("launchGiveUpDetail: без ответа API — «нет ответа»", () => {
  const detail = launchGiveUpDetail({ attempts: 2, status: 0, text: "" });
  assert.match(detail, /нет ответа/);
});

test("index.js: запуск идёт через confirmLaunch и сигналит launch_failed", () => {
  const src = readFileSync(new URL("../src/index.js", import.meta.url), "utf8");
  assert.ok(src.includes('from "./launch_retry.js"'));
  assert.ok(src.includes("await confirmLaunch("),
    "запуск должен подтверждаться с повторами");
  assert.ok(src.includes("launchGiveUpDetail(launch)"));
  assert.ok(src.includes('await postStatus(job_id, "failed", "launch_failed"'),
    "исчерпание окна должно переводить job в failed(launch_failed)");
  assert.ok(src.includes('"launch_retry"'),
    "каждый повтор пишется событием в журнал встречи");
});
