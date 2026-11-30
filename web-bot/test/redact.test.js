// Diagnostika ne dolzhna utaskivat' pwd iz URL vhoda v sozvon.
import { test } from "node:test";
import assert from "node:assert/strict";
import { redactUrl, redactText } from "../src/redact.js";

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

test("redactText masks pwd inside Playwright goto error", () => {
  const msg = "page.goto: net::ERR_NAME_NOT_RESOLVED at " +
    "https://app.zoom.us/wc/123456789/join?pwd=SuperSecret123\n" +
    "Call log:\n  - navigating to \"https://app.zoom.us/wc/123456789/join?pwd=SuperSecret123\", waiting until \"domcontentloaded\"";
  const out = redactText(msg);
  assert.ok(!out.includes("SuperSecret123"));
  assert.ok(out.includes("pwd=<redacted>"));
  assert.ok(out.includes("net::ERR_NAME_NOT_RESOLVED"));
  assert.ok(out.includes("https://app.zoom.us/wc/123456789/join"));
});

test("redactText masks passcode and keeps other params", () => {
  assert.equal(
    redactText("navigating to \"https://zoom.us/j/123?passcode=abc.&x=1\""),
    "navigating to \"https://zoom.us/j/123?passcode=<redacted>&x=1\"");
});

test("redactText masks every occurrence", () => {
  const out = redactText("?pwd=a1 then ?pwd=a2 and &pwd=a3#frag");
  assert.ok(!out.includes("a1") && !out.includes("a2") && !out.includes("a3"));
  assert.ok(out.includes("#frag"));
});

test("redactText leaves pwd-free text untouched", () => {
  assert.equal(redactText("timeout 45000ms exceeded"), "timeout 45000ms exceeded");
  assert.equal(redactText(null), "");
  assert.equal(redactText(undefined), "");
});
