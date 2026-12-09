// Тесты предикатов меток кнопок Zoom (zoom_labels.js). Запуск: node --test web-bot/test/
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  isMicCandidate, micMutedFromLabel,
  isLeaveMeetingLabel, isEndMeetingLabel, isJoinedControlLabel,
} from "../src/zoom_labels.js";

// --- микрофон ---------------------------------------------------------------
test("микрофон-кандидат: английские и русские метки", () => {
  assert.equal(isMicCandidate("Mute my microphone"), true);
  assert.equal(isMicCandidate("Unmute"), true);
  assert.equal(isMicCandidate("Выключить микрофон"), true);
  assert.equal(isMicCandidate("Stop audio"), true);
});

test("микрофон-кандидат: чужие кнопки не подходят", () => {
  assert.equal(isMicCandidate("Participants"), false);
  assert.equal(isMicCandidate("End meeting"), false);
  assert.equal(isMicCandidate("Share screen"), false);
});

test("активный микрофон (клик выключит) — muted false", () => {
  assert.equal(micMutedFromLabel("Mute my microphone"), false);
  assert.equal(micMutedFromLabel("MUTE"), false);
  assert.equal(micMutedFromLabel("Stop audio"), false);
  assert.equal(micMutedFromLabel("Выключить микрофон"), false);
});

test("выключенный микрофон — muted true", () => {
  assert.equal(micMutedFromLabel("Unmute"), true);
  assert.equal(micMutedFromLabel("Unmute microphone"), true);
  assert.equal(micMutedFromLabel("Start audio"), true);
  assert.equal(micMutedFromLabel("Включить микрофон"), true);
});

test("неопределённая надпись — null (не кликать вслепую)", () => {
  assert.equal(micMutedFromLabel("Audio"), null);
  assert.equal(micMutedFromLabel(""), null);
  assert.equal(micMutedFromLabel(null), null);
});

// --- Leave / End -------------------------------------------------------------
test("Leave-варианты в обычной встрече", () => {
  assert.equal(isLeaveMeetingLabel("Leave meeting"), true);
  assert.equal(isLeaveMeetingLabel("Leave"), true);
  assert.equal(isLeaveMeetingLabel("Выйти из встречи"), true);
  assert.equal(isLeaveMeetingLabel("Оставить встречу"), true);
});

test("End-варианты в персональной комнате (PMN, встреча 39)", () => {
  assert.equal(isEndMeetingLabel("End"), true);
  assert.equal(isEndMeetingLabel("end"), true);
  assert.equal(isEndMeetingLabel("End meeting"), true);
  assert.equal(isEndMeetingLabel("End meeting for all"), true);
  assert.equal(isEndMeetingLabel("End for all"), true);
  assert.equal(isEndMeetingLabel("Завершить встречу"), true);
});

test("End не ловит ложные совмещения", () => {
  assert.equal(isEndMeetingLabel("Recommend"), false);
  assert.equal(isEndMeetingLabel("Send"), false);
  assert.equal(isEndMeetingLabel("Attendee list"), false);
  assert.equal(isEndMeetingLabel("Calendar"), false);
  assert.equal(isLeaveMeetingLabel("Leaving soon"), false);
});

test("признак зала (joined): Leave или End", () => {
  assert.equal(isJoinedControlLabel("Leave"), true);
  assert.equal(isJoinedControlLabel("End"), true);
  assert.equal(isJoinedControlLabel("Mute my microphone"), false);
  assert.equal(isJoinedControlLabel("Share screen"), false);
});

// --- verdict классификатора (встреча 40: скрытый туслияр) --------------------
import { verdictFromSignals, JOINED_DOM_SEL, NO_AUDIO_SEL,
         passwordErrorInText, passcodePromptFromInput } from "../src/zoom_labels.js";

const base = { signRequired: false, botWall: false, ended: false, leaveBtn: false,
               captcha: false, waitingRoom: false, joinBrowser: false,
               join: false, micJoin: false, badPassword: false,
               passcodePrompt: false };

test("verdict: приоритеты страниц прежние", () => {
  assert.equal(verdictFromSignals({ ...base, signRequired: true }), "login_required");
  assert.equal(verdictFromSignals({ ...base, botWall: true }), "bot_wall");
  assert.equal(verdictFromSignals({ ...base, botWall: true, captcha: true }), "captcha");
  assert.equal(verdictFromSignals({ ...base, ended: true }), "meeting_ended");
  assert.equal(verdictFromSignals({ ...base, leaveBtn: true }), "joined");
  assert.equal(verdictFromSignals({ ...base, waitingRoom: true }), "waiting_room");
  assert.equal(verdictFromSignals({ ...base, join: true }), "prejoin");
  assert.equal(verdictFromSignals({ ...base }), "pending");
});

test("verdict: leaveBtn (вместе с dom-признаком зала) побеждает captcha/ocr", () => {
  assert.equal(verdictFromSignals({ ...base, leaveBtn: true, captcha: true }), "joined");
});

// --- неверный пароль встречи (job 63) -----------------------------------------
test("passwordErrorInText: английские и русские варианты", () => {
  assert.equal(passwordErrorInText("Incorrect Password"), true);
  assert.equal(passwordErrorInText("Incorrect  Password"), true);
  assert.equal(passwordErrorInText("Неверный пароль"), true);
  assert.equal(passwordErrorInText("Неправильный пароль"), true);
});

test("passwordErrorInText: не ложные фразы", () => {
  assert.equal(passwordErrorInText("Enter Meeting Password"), false);
  assert.equal(passwordErrorInText("no password required"), false);
  assert.equal(passwordErrorInText(""), false);
  assert.equal(passwordErrorInText(null), false);
});

test("verdict: wrong_password важнее prejoin, но не важнее joined", () => {
  assert.equal(verdictFromSignals({ ...base, badPassword: true, join: true }),
               "wrong_password");
  assert.equal(verdictFromSignals({ ...base, badPassword: true, leaveBtn: true }),
               "joined");
  assert.equal(verdictFromSignals({ ...base, badPassword: true }), "wrong_password");
});

// --- экран запроса пароля встречи без известного пароля (job 65) --------------
test("passcodePromptFromInput: только видимое поле даёт сигнал", () => {
  assert.equal(passcodePromptFromInput(true), true);
  assert.equal(passcodePromptFromInput(false), false);
  assert.equal(passcodePromptFromInput(undefined), false);
});

test("verdict: passcode_required важнее prejoin, но не joined/ошибки", () => {
  assert.equal(verdictFromSignals({ ...base, passcodePrompt: true, join: true }),
               "passcode_required");
  assert.equal(verdictFromSignals({ ...base, passcodePrompt: true, leaveBtn: true }),
               "joined");
  assert.equal(verdictFromSignals({ ...base, passcodePrompt: true, badPassword: true }),
               "wrong_password");
});

// --- dialog "ended by host" (job 17) -------------------------------------------
import { meetingEndedInText } from "../src/zoom_labels.js";

test("meetingEndedInText: вариант 'has been ended by host' (job 17)", () => {
  assert.equal(meetingEndedInText("This meeting has been ended by host"), true);
  assert.equal(meetingEndedInText("this meeting has ended"), true);
  assert.equal(meetingEndedInText("The meeting has ended."), true);
  assert.equal(meetingEndedInText("MEETING HAS  BEEN  ENDED"), true);
});

test("meetingEndedInText: русские варианты", () => {
  assert.equal(meetingEndedInText("Встреча завершена"), true);
  assert.equal(meetingEndedInText("Встреча окончена"), true);
  assert.equal(meetingEndedInText("Совещание завершено"), true);
});

test("meetingEndedInText: не ложные фразы", () => {
  assert.equal(meetingEndedInText("When has the meeting started?"), false);
  assert.equal(meetingEndedInText("Ending soon"), false);
  assert.equal(meetingEndedInText(""), false);
  assert.equal(meetingEndedInText(null), false);
});

test("verdict: endedDialog побеждает leaveBtn (туслияр ещё в DOM)", () => {
  assert.equal(verdictFromSignals({ ...base, endedDialog: true, leaveBtn: true }), "meeting_ended");
  assert.equal(verdictFromSignals({ ...base, endedDialog: true }), "meeting_ended");
});

test("verdict: без endedDialog порядок не меняется", () => {
  assert.equal(verdictFromSignals({ ...base, leaveBtn: true, ended: false }), "joined");
});

// --- dialog "You have been removed" (job 40) ------------------------------------
import { removedInText, EXIT_DIALOG_SRCS } from "../src/zoom_labels.js";

test("removedInText: английские варианты удаления (job 40)", () => {
  assert.equal(removedInText("You have been removed"), true);
  assert.equal(removedInText("You have been removed from this meeting by the host."), true);
  assert.equal(removedInText("YOU HAVE BEEN  REMOVED"), true);
});

test("removedInText: русские варианты", () => {
  assert.equal(removedInText("Вас удалили из встречи"), true);
  assert.equal(removedInText("Вы были удалены"), true);
});

test("removedInText: не ложные фразы", () => {
  assert.equal(removedInText("Remove background noise"), false);
  assert.equal(removedInText("Participant removed a pin"), false);
  assert.equal(removedInText(""), false);
  assert.equal(removedInText(null), false);
});

test("verdict: removedDialog побеждает leaveBtn (туслияр ещё в DOM)", () => {
  assert.equal(verdictFromSignals({ ...base, removedDialog: true, leaveBtn: true }), "removed");
  assert.equal(verdictFromSignals({ ...base, removedDialog: true }), "removed");
});

test("verdict: endedDialog важнее removedDialog", () => {
  assert.equal(verdictFromSignals({ ...base, endedDialog: true, removedDialog: true }),
    "meeting_ended");
});

test("verdict: без removedDialog порядок не меняется", () => {
  assert.equal(verdictFromSignals({ ...base, leaveBtn: true }), "joined");
});

test("EXIT_DIALOG_SRCS: кнопка Exit в диалоге удаления", () => {
  const re = (s) => new RegExp(s, "i");
  assert.ok(EXIT_DIALOG_SRCS.some((s) => re(s).test("Exit")));
  assert.ok(EXIT_DIALOG_SRCS.some((s) => re(s).test("Выйти")));
  assert.ok(!EXIT_DIALOG_SRCS.some((s) => re(s).test("Exit fullscreen")));
});

test("dom-селекторы не пустые и без пробелов в селекторах", () => {
  assert.ok(JOINED_DOM_SEL.includes("#leave_button"));
  assert.ok(JOINED_DOM_SEL.includes('[data-tid="leave_button"]'));
  assert.ok(NO_AUDIO_SEL.includes("#join_with_audio_link"));
});

// --- признак зала без Leave (встреча 43) -------------------------------------
import { isInMeetingLabel } from "../src/zoom_labels.js";

test("признак зала: mute my microphone / participants list", () => {
  assert.equal(isInMeetingLabel("Mute my microphone"), true);
  assert.equal(isInMeetingLabel("Unmute my microphone"), true);
  assert.equal(isInMeetingLabel("Open the participants list panel"), true);
});

test("признак зала не ловит preview-кнопки pred-join", () => {
  assert.equal(isInMeetingLabel("Mute"), false); // preview: просто "Mute"
  assert.equal(isInMeetingLabel("Join"), false);
  assert.equal(isInMeetingLabel("Start Video"), false);
});
