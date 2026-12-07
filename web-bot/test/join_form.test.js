// Вход в встречу: пароль из join-info должен попасть в URL, а поле
// passcode не путаться с полем имени. Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  joinUrlFromMeta, classifyTextInput,
} from "../src/join_form.js";

const CFG = { urlTemplate: "https://app.zoom.us/wc/{meeting_id}/join?pwd={pwd}" };

test("joinUrlFromMeta добавляет pwd к прямой invite-ссылке", () => {
  const url = joinUrlFromMeta(CFG, {
    join_link: "https://us06web.zoom.us/j/9814832357",
    meeting_id: "9814832357",
    pwd: "NgnQC50jFcy0",
  });
  assert.equal(
    url, "https://us06web.zoom.us/j/9814832357?pwd=NgnQC50jFcy0");
});

test("joinUrlFromMeta не дублирует уже готовый pwd/passcode", () => {
  assert.equal(
    joinUrlFromMeta(CFG, {
      join_link: "https://zoom.us/j/1?pwd=old", pwd: "new",
    }),
    "https://zoom.us/j/1?pwd=old");
  assert.equal(
    joinUrlFromMeta(CFG, {
      join_link: "https://zoom.us/j/1?passcode=old", pwd: "new",
    }),
    "https://zoom.us/j/1?passcode=old");
});

test("joinUrlFromMeta без URL строит ссылку из шаблона", () => {
  assert.equal(
    joinUrlFromMeta(CFG, { join_link: null, meeting_id: "123", pwd: "p" }),
    "https://app.zoom.us/wc/123/join?pwd=p");
});

test("classifyTextInput узнаёт поле кода доступа", () => {
  for (const attrs of [
    { name: "passcode" },
    { id: "meeting-passcode" },
    { placeholder: "Enter meeting passcode" },
    { placeholder: "Код доступа" },
    { ariaLabel: "Пароль" },
    { type: "password" },
    { name: "pwd" },
  ]) {
    assert.equal(classifyTextInput(attrs), "passcode");
  }
});

test("classifyTextInput узнаёт поле имени", () => {
  for (const attrs of [
    { name: "name" },
    { placeholder: "Your Name" },
    { ariaLabel: "Ваше имя" },
    { id: "display-name" },
  ]) {
    assert.equal(classifyTextInput(attrs), "name");
  }
});

test("classifyTextInput без признаков — other (fallback имени)", () => {
  assert.equal(classifyTextInput({ type: "text" }), "other");
});
