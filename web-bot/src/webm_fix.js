// ffmpeg-helpers ремонту записи (finalize в salvage.js). Отдельно от recorder.js,
// чтобы тесты (node --test) не тянули playwright.
//
// Главная проблема job 16/17: оборванный MediaRecorder-без-cues контейнер имеет
// duration=N/A, probe=0. Amix без ignore_err умирает на шве, а mkvmerge
// «ремонтируя» такой, съедает payload (34 MB -> 973 KB). Лечение: всегда
// валидировать ПОЛНЫМ ДЕКОДОМ и пересобирать ffmpeg-реэнкодом с ignore_err.
//
// Все внешние процессы — ASYNC (execFile): синхронный execFileSync на финальном
// ffmpeg/ffprobe блокировал event-loop web-bot до 10 минут, останавливая polling
// mnema:launch/mnema:stop (stop-других-задач и запуск новых просто не выполнялся).
import fs from "node:fs";
import { execFile } from "node:child_process";
import { promisify } from "node:util";

const execFileP = promisify(execFile);

// Длительность ПО ПОЛНОМУ ДЕКОДУ (-progress pipe:1 / out_time_ms), не по
// container-метаданным, которых у обрыва нет. 0 если файл совсем не читается.
export async function decodedAudioSeconds(p, timeoutMs = 600000) {
  try {
    const { stdout: out } = await execFileP("ffmpeg", ["-nostdin", "-nostats", "-v", "error",
      "-err_detect", "ignore_err", "-progress", "pipe:1", "-i", p, "-f", "null", "-"],
    { encoding: "utf8", timeout: timeoutMs, maxBuffer: 8 * 1024 * 1024 });
    let last = 0;
    for (const line of out.split(/[\r\n]+/)) {
      const m = /^out_time_ms=(\d+)/.exec(line.trim());
      if (m) last = Math.max(last, parseInt(m[1], 10) / 1e6);
    }
    return last;
  } catch { return 0; }
}

// Перекод в перекодированный webm: читает сквозь повреждения (ignore_err) и пишет
// контейнер с полным индексом — duration/probe после этого работают.
export async function reencodeWebm(src, dst, timeoutMs = 600000) {
  try {
    await execFileP("ffmpeg", ["-y", "-v", "error", "-err_detect", "ignore_err",
      "-i", src, "-map", "0:a:0", "-c:a", "libopus", "-b:a", "64k",
      "-ar", "48000", "-ac", "1", dst], { timeout: timeoutMs });
    return fs.existsSync(dst) && fs.statSync(dst).size > 0;
  } catch { return false; }
}
