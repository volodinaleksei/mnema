// 1 s mono 48 kHz PCM16 тишины. Chrome fake-device требует валидный WAV,
// иначе генерирует бипы, слышимые участникам. Без ffmpeg: он мог зависнуть
// на 60 с и оставить fake-device включённым без файла.
export function silenceWavBuffer(seconds = 1, rate = 48000, channels = 1) {
  const bps = 2;
  const dataLen = Math.floor(rate * seconds) * channels * bps;
  const b = Buffer.alloc(44 + dataLen); // нули = PCM-тишина
  b.write("RIFF", 0, "ascii");
  b.writeUInt32LE(36 + dataLen, 4);
  b.write("WAVE", 8, "ascii");
  b.write("fmt ", 12, "ascii");
  b.writeUInt32LE(16, 16);
  b.writeUInt16LE(1, 20);
  b.writeUInt16LE(channels, 22);
  b.writeUInt32LE(rate, 24);
  b.writeUInt32LE(rate * channels * bps, 28);
  b.writeUInt16LE(channels * bps, 32);
  b.writeUInt16LE(16, 34);
  b.write("data", 36, "ascii");
  b.writeUInt32LE(dataLen, 40);
  return b;
}
