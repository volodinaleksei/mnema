// Diagnostika ne dolzhna utaskivat' pwd iz URL vhoda v sozvon.
import { test } from "node:test";
import assert from "node:assert/strict";
import { redactUrl } from "../src/redact.js";

test("redactUrl strips query and fragment", () => {
  assert.equal(redactUrl("https://app.zoom.us/wc/123/join?pwd=secret#x"),
               "https://app.zoom.us/wc/123/join");
});

test("redactUrl handles scheme-less urls", () => {
  assert.equal(redactUrl("zoom.us/j/123?pwd=secret"), "zoom.us/j/123");
});

test("redactUrl handles empty and garbage", () => {
  assert.equal(redactUrl(null), "");
  assert.equal(redactUrl("hello world?pwd=secret"), "hello world");
});
