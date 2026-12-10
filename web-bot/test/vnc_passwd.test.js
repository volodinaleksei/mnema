// P3-4: пароль VNC не должен попадать в argv x11vnc (`ps` видят соседи по
// контейнеру) — prompt-режим x11vnc читает его из stdin. Запуск:
// node --test web-bot/test/
import test, { mock } from "node:test";
import assert from "node:assert/strict";
import childProcess from "node:child_process";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { storeVncPassword, scrubSecret } from "../src/vnc_passwd.js";

const PASS = "s3cret";

function tmpFile(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mnema-vnc-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return path.join(dir, "passwd");
}

function fakeChild() {
  const child = new EventEmitter();
  const stdin = new EventEmitter();
  stdin.written = "";
  stdin.ended = false;
  stdin.write = (chunk) => { stdin.written += String(chunk); return true; };
  stdin.end = () => { stdin.ended = true; };
  child.stdin = stdin;
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.killed = null;
  child.kill = (sig) => { child.killed = sig; };
  return child;
}

function mockSpawn(t, child) {
  const m = mock.method(childProcess, "spawn", () => child);
  t.after(() => m.mock.restore());
  return m;
}

test("пароль передаётся в stdin, а не в argv", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  const m = mockSpawn(t, child);

  const done = storeVncPassword(PASS, file);
  fs.writeFileSync(file, "12345678");
  child.emit("close", 0, null);
  await done;

  const [cmd, args, opts] = m.mock.calls[0].arguments;
  assert.equal(cmd, "x11vnc");
  assert.deepEqual(args, ["-storepasswd", file]);
  assert.ok(!args.join(" ").includes(PASS));
  assert.equal(opts.stdio[0], "pipe");
  // ввод, подтверждение и ответ на «Write password to ...? [y]/n»
  assert.equal(child.stdin.written, `${PASS}\n${PASS}\ny\n`);
  assert.equal(child.stdin.ended, true);
});

test("успешный exit: файл на месте и режим 0600", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);

  const done = storeVncPassword(PASS, file);
  fs.writeFileSync(file, "12345678");
  child.emit("close", 0, null);
  await done;

  assert.equal(fs.statSync(file).size, 8);
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
});

test("ненулевой exit: reject, пароля нет в сообщении, файл удалён", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);

  const done = storeVncPassword(PASS, file);
  child.stderr.emit("data", `** passwords differ. (${PASS})\n`);
  child.emit("close", 1, null);

  await assert.rejects(done, (e) => {
    assert.match(e.message, /code 1/);
    assert.ok(!e.message.includes(PASS), "пароль попал в сообщение");
    assert.ok(e.message.includes("passwords differ"));
    return true;
  });
  assert.equal(fs.existsSync(file), false);
});

test("ошибка запуска spawn: reject без пароля", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);

  const done = storeVncPassword(PASS, file);
  child.emit("error", new Error("spawn x11vnc ENOENT"));

  await assert.rejects(done, (e) => {
    assert.match(e.message, /ENOENT/);
    assert.ok(!e.message.includes(PASS));
    return true;
  });
  assert.equal(fs.existsSync(file), false);
});

test("таймаут: процесс убивается, промис реджектится", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);

  await assert.rejects(storeVncPassword(PASS, file, { timeoutMs: 5 }),
    /timed out after 5 ms/);
  assert.equal(child.killed, "SIGKILL");
  assert.equal(fs.existsSync(file), false);
});

test("exit 0 без записанного пароля — ошибка", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);

  const done = storeVncPassword(PASS, file);
  child.emit("close", 0, null);

  await assert.rejects(done, /wrote no password file/);
  assert.equal(fs.existsSync(file), false);
});

test("пустой пароль и перевод строки отсекаются до spawn", async (t) => {
  const file = tmpFile(t);
  const m = mockSpawn(t, fakeChild());

  await assert.rejects(storeVncPassword("", file), /empty/);
  await assert.rejects(storeVncPassword("a\nb", file), /newlines/);
  assert.equal(m.mock.calls.length, 0);
});

test("провал storepasswd не выводит пароль в лог", async (t) => {
  const file = tmpFile(t);
  const child = fakeChild();
  mockSpawn(t, child);
  const logged = [];
  const errMock = mock.method(console, "error",
    (...a) => logged.push(a.map(String).join(" ")));
  const logMock = mock.method(console, "log",
    (...a) => logged.push(a.map(String).join(" ")));
  t.after(() => { errMock.mock.restore(); logMock.mock.restore(); });

  const done = storeVncPassword(PASS, file);
  child.stderr.emit("data", `password ${PASS} rejected\n`);
  child.emit("close", 2, null);
  try {
    await done;
    assert.fail("ожидалась ошибка");
  } catch (e) {
    // vnc_manager логирует только e.message — он уже вычищен
    console.error("failed to save password:", e.message);
  }

  assert.ok(logged.length > 0);
  assert.ok(logged.every((line) => !line.includes(PASS)));
  assert.ok(logged.some((line) => line.includes("failed to save password")));
});

test("реальный процесс: заглушка x11vnc читает пароль из stdin", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mnema-vnc-stub-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "passwd");
  const stub = path.join(dir, "x11vnc");
  // Повторяет prompt-режим 0.9.16: пароль, подтверждение, ответ на запись.
  fs.writeFileSync(stub, `#!/bin/sh
file=""
for a in "$@"; do file="$a"; done
IFS= read -r p1 || exit 3
IFS= read -r p2 || exit 4
IFS= read -r ans || exit 5
[ "$p1" = "$p2" ] || exit 6
case "$ans" in n*|N*) exit 7 ;; esac
printf '%s' "$p1" > "$file"
`, { mode: 0o755 });
  const oldPath = process.env.PATH;
  process.env.PATH = `${dir}:${oldPath}`;
  t.after(() => { process.env.PATH = oldPath; });

  // без закрытия stdin заглушка зависла бы и сработал таймаут
  await storeVncPassword("s3cret", file, { timeoutMs: 5000 });
  assert.equal(fs.readFileSync(file, "utf8"), "s3cret");
});

test("scrubSecret вырезает все вхождения", () => {
  assert.equal(scrubSecret(`a ${PASS} b ${PASS}`, PASS), "a *** b ***");
  assert.equal(scrubSecret("no secret", PASS), "no secret");
  assert.equal(scrubSecret(null, PASS), "");
  assert.equal(scrubSecret("x", ""), "x");
});
