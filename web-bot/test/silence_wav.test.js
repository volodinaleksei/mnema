import assert from "node:assert/strict";
import test from "node:test";
import { silenceWavBuffer } from "../src/silence_wav.js";

test("silenceWavBuffer builds a valid 1s 48k mono PCM16 WAV", () => {
  const b = silenceWavBuffer();
  assert.equal(b.toString("ascii", 0, 4), "RIFF");
  assert.equal(b.toString("ascii", 8, 12), "WAVE");
  assert.equal(b.toString("ascii", 12, 16), "fmt ");
  assert.equal(b.readUInt16LE(20), 1);
  assert.equal(b.readUInt16LE(22), 1);
  assert.equal(b.readUInt32LE(24), 48000);
  assert.equal(b.readUInt16LE(34), 16);
  assert.equal(b.toString("ascii", 36, 40), "data");
  assert.equal(b.readUInt32LE(40), 48000 * 2);
  assert.equal(b.length, 44 + 48000 * 2);
  assert.ok(b.subarray(44).every((x) => x === 0));
});
