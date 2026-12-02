import assert from "node:assert/strict";
import test from "node:test";
import { cooldownAllowed } from "../src/alert_cooldown.js";

test("cooldown блокирует повтор в пределах окна", () => {
  const store = new Map();
  assert.equal(cooldownAllowed(store, 1, 60000, 1000), true);
  assert.equal(cooldownAllowed(store, 1, 60000, 2000), false);
  assert.equal(cooldownAllowed(store, 1, 60000, 62000), true);
});

test("cooldown изолирован по job_id", () => {
  const store = new Map();
  assert.equal(cooldownAllowed(store, 1, 60000, 1000), true);
  assert.equal(cooldownAllowed(store, 2, 60000, 2000), true);
});
