// rfbauth-файл для x11vnc — без пароля в argv.
//
// `x11vnc -storepasswd <password> <file>` светит пароль в `ps` и
// `/proc/<pid>/cmdline` соседям по контейнеру. Prompt-режим
// `x11vnc -storepasswd <file>` (без аргумента-пароля) читает его из stdin —
// ровно его мы и используем; в argv остаётся только путь к файлу.
//
// Диалог x11vnc 0.9.16 (Debian bookworm):
//   Enter VNC password:               <password>\n
//   Verify password:                  <password>\n
//   Write password to <file>?  [y]/n  y\n
// Более старые сборки спрашивают только пароль и подтверждение; лишняя строка
// "y" для них безвредна — останется в stdin и не будет прочитана.
//
// Пароль никогда не попадает в сообщение об ошибке: наружу уходит только
// вычищенный текст, который вызывающий пишет в лог.
import childProcess from "node:child_process";
import fs from "node:fs";

export const STOREPASSWD_TIMEOUT_MS = 10000;
// Сколько байт stderr/stdout держим для диагностики (там только prompt'ы).
const OUTPUT_CAP = 4096;

// Убираем секрет из произвольного текста (подстраховка на случай, если
// x11vnc или ОС что-то эхо-вернут в stderr).
export function scrubSecret(text, secret) {
  const s = String(text ?? "");
  if (!secret) return s;
  return s.split(String(secret)).join("***");
}

// Пишет rfbauth-файл `file` из пароля `password` через prompt-режим x11vnc.
// Резолвится только после успешного выхода x11vnc и проверки, что файл
// непустой; при любой ошибке файл удаляется и промис реджектится.
export async function storeVncPassword(password, file, opts = {}) {
  const timeoutMs = opts.timeoutMs || STOREPASSWD_TIMEOUT_MS;
  if (typeof password !== "string" || password === "") {
    throw new Error("VNC password is empty");
  }
  // Перевод строки сломал бы построчный протокол prompt'ов.
  if (/[\r\n]/.test(password)) {
    throw new Error("VNC password must not contain newlines");
  }
  // Файл создаём сразу с 0600: x11vnc открывает его на запись (fopen "w" не
  // меняет режим), поэтому мир-читаемого окна до chmod не остаётся.
  try {
    fs.rmSync(file, { force: true });
    fs.writeFileSync(file, "", { mode: 0o600 });
  } catch (e) {
    throw new Error(`cannot create ${file}: ${scrubSecret(e.message, password)}`);
  }

  try {
    await runStorepasswd(password, file, timeoutMs);
    fs.chmodSync(file, 0o600);
    if (fs.statSync(file).size === 0) {
      throw new Error("x11vnc -storepasswd wrote no password file");
    }
  } catch (e) {
    try { fs.rmSync(file, { force: true }); } catch { /* нечего удалять */ }
    throw new Error(scrubSecret(e.message, password));
  }
}

function runStorepasswd(password, file, timeoutMs) {
  return new Promise((resolve, reject) => {
    let child;
    try {
      // Пароль — только в stdin; argv виден соседям, pipe — нет.
      child = childProcess.spawn("x11vnc", ["-storepasswd", file],
        { stdio: ["pipe", "pipe", "pipe"] });
    } catch (e) {
      reject(new Error(`cannot start x11vnc: ${e.message}`));
      return;
    }

    let done = false;
    let output = "";
    const collect = (chunk) => {
      if (output.length >= OUTPUT_CAP) return;
      output += String(chunk).slice(0, OUTPUT_CAP - output.length);
    };
    let timer = null;
    const finish = (err) => {
      if (done) return;
      done = true;
      if (timer) clearTimeout(timer);
      if (err) reject(err); else resolve();
    };

    timer = setTimeout(() => {
      try { child.kill("SIGKILL"); } catch { /* уже завершился */ }
      finish(new Error(`x11vnc -storepasswd timed out after ${timeoutMs} ms`));
    }, timeoutMs);

    if (child.stdout) child.stdout.on("data", collect);
    if (child.stderr) child.stderr.on("data", collect);
    child.on("error", (e) => finish(
      new Error(`cannot run x11vnc: ${e.message}`)));
    child.on("close", (code, signal) => {
      if (code === 0) {
        finish(null);
        return;
      }
      const why = signal ? `signal ${signal}` : `code ${code}`;
      const tail = output.trim().split("\n").pop() || "";
      finish(new Error(`x11vnc -storepasswd failed (${why})` +
        (tail ? `: ${tail}` : "")));
    });

    if (child.stdin) {
      // Ранний выход x11vnc даёт EPIPE — причину скажет код выхода.
      child.stdin.on("error", () => { /* см. обработчик close */ });
      try {
        // Пароль, подтверждение и ответ на «Write password to ...? [y]/n».
        child.stdin.write(`${password}\n${password}\ny\n`);
        child.stdin.end();
      } catch (e) {
        finish(new Error(`cannot feed x11vnc stdin: ${e.message}`));
      }
    }
  });
}
