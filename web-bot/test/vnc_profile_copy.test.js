// Тест freshProfileCopy (vnc_manager.js): async cp без блокировки event-loop,
// зачистка Login Data/кэшей и остаточных блокировок. vnc_manager.js нельзя
// импортировать (тянет playwright), поэтому функции вырезаются из исходника
// и исполняются в vm-контексте с реальными fs/path/execFile (тот же подход,
// что dispatch.test.js для index.js).
import { test } from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import { execFile } from "node:child_process";
import { promisify } from "node:util";

const SRC = fs.readFileSync(new URL("../src/vnc_manager.js", import.meta.url), "utf8");
const execFileP = promisify(execFile);

function extractFn(name) {
  const m = SRC.match(new RegExp(`\\nexport (?:async )?function ${name}\\b`));
  assert.ok(m, `function ${name} не найдена в vnc_manager.js`);
  const start = m.index + 1;
  const open = SRC.indexOf("{", SRC.indexOf("(", start));
  let depth = 0;
  for (let i = open; i < SRC.length; i++) {
    const c = SRC[i];
    if (c === "{") depth++;
    else if (c === "}") {
      depth--;
      if (depth === 0) return SRC.slice(start, i + 1).replace(/^export /, "");
    }
  }
  throw new Error(`не найдена закрывающая скобка ${name}`);
}

function makeSandbox() {
  const cpCalls = [];
  const sandbox = {
    fs, path,
    // считаем вызовы cp и пускаем их через настоящий async execFile
    execFileP: (cmd, args, opts) => { cpCalls.push([cmd, args]); return execFileP(cmd, args, opts); },
  };
  vm.createContext(sandbox);
  for (const n of ["cleanSingletonLocks", "freshProfileCopy"]) {
    vm.runInContext(extractFn(n), sandbox, { filename: `${n}.js` });
  }
  sandbox.freshProfileCopy = vm.runInContext("freshProfileCopy", sandbox);
  sandbox.cpCalls = cpCalls;
  return sandbox;
}

test("freshProfileCopy: копирует профиль, чистит Login Data/Cache и не блокирует event-loop", async () => {
  const sb = makeSandbox();
  const srcDir = fs.mkdtempSync(path.join(os.tmpdir(), "vncpc-src-"));
  const dstDir = fs.mkdtempSync(path.join(os.tmpdir(), "vncpc-dst-"));
  fs.writeFileSync(path.join(srcDir, "Local State"), "{}");
  fs.mkdirSync(path.join(srcDir, "Default"));
  fs.writeFileSync(path.join(srcDir, "Default", "Login Data"), "secret");
  fs.writeFileSync(path.join(srcDir, "Default", "Login Data-journal"), "j");
  fs.mkdirSync(path.join(srcDir, "Default", "Cache"));
  fs.writeFileSync(path.join(srcDir, "Default", "Cache", "f"), "x");
  fs.writeFileSync(path.join(srcDir, "big.bin"), Buffer.alloc(8 * 1024 * 1024, 7));
  fs.writeFileSync(path.join(dstDir, "stale.bin"), "old");

  let ticks = 0;
  const timer = setInterval(() => { ticks++; }, 1);
  try {
    await sb.freshProfileCopy(srcDir, dstDir);
  } finally {
    clearInterval(timer);
  }
  assert.ok(ticks > 0,
    "event-loop должен тикать во время копирования (синхронный execFileSync его блокирует)");
  assert.ok(fs.existsSync(path.join(dstDir, "Local State")));
  assert.ok(fs.existsSync(path.join(dstDir, "big.bin")));
  assert.ok(!fs.existsSync(path.join(dstDir, "Default", "Login Data")), "Login Data удалён");
  assert.ok(!fs.existsSync(path.join(dstDir, "Default", "Login Data-journal")), "journal удалён");
  assert.ok(!fs.existsSync(path.join(dstDir, "Default", "Cache")), "Cache удалён");
  assert.ok(!fs.existsSync(path.join(dstDir, "stale.bin")), "старый dst сносится до копии");
  // массивы из vm-контекста — другой realm: сравниваем содержимое поэлементно
  assert.equal(sb.cpCalls.length, 1, "cp вызван один раз");
  assert.equal(sb.cpCalls[0][0], "cp");
  assert.equal(sb.cpCalls[0][1].join("|"), `-a|${srcDir}/.|${dstDir}`);
});

test("freshProfileCopy: src === dst — без cp, только чистка блокировок", async () => {
  const sb = makeSandbox();
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "vncpc-same-"));
  fs.writeFileSync(path.join(dir, "SingletonLock"), "x");
  await sb.freshProfileCopy(dir, dir);
  assert.equal(sb.cpCalls.length, 0);
  assert.ok(!fs.existsSync(path.join(dir, "SingletonLock")));
});

test("freshProfileCopy: нет исходного каталога — dst создан пустым, без cp", async () => {
  const sb = makeSandbox();
  const srcDir = path.join(os.tmpdir(), `vncpc-nosrc-${process.pid}-${Date.now()}`);
  const dstDir = fs.mkdtempSync(path.join(os.tmpdir(), "vncpc-dst2-"));
  await sb.freshProfileCopy(srcDir, dstDir);
  assert.equal(sb.cpCalls.length, 0);
  assert.deepEqual(fs.readdirSync(dstDir), []);
});