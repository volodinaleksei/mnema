// Чистые предикаты и regex-строки меток кнопок Zoom веб-клиента.
// Строковые источники передаются в page.evaluate, предикаты — для тестов
// (node --test web-bot/test/).
//
// Важно: в персональной комнате (PMN, /my/...) красная кнопка зовётся
// "End" / "End meeting", а НЕ "Leave" (встреча 39: "кнопка Leave не найдена").

const norm = (t) => String(t || "").trim().toLowerCase();
const re = (src) => new RegExp(src, "i");

// --- кнопка микрофона -------------------------------------------------------
export const MIC_CANDIDATE_SRC = "microphone|unmute|\\bmic\\b|микрофон|audio";
// Надписи, означающие "клик — включим", т.е. микрофон УЖЕ выключен.
export const MIC_MUTED_SRC = "unmute|start audio|включить микрофон|подключить микрофон";
// Надписи активного микрофона: клик по ним выключает.
export const MIC_ACTIVE_SRC = "\\bmute\\b|stop audio|выключить микрофон|отключить микрофон";
// Иконка с перечёркиванием/outline = выключенный (microphone-muted и т.п.).
export const MIC_MUTED_ICON_SRC = "muted|slash";

export function isMicCandidate(label) {
  return re(MIC_CANDIDATE_SRC).test(norm(label));
}

// true = выключен, false = включён, null = состояние не определяется
// по одной только надписи (чтобы не кликать вслепую).
export function micMutedFromLabel(label) {
  const t = norm(label);
  const muted = re(MIC_MUTED_SRC).test(t);
  const active = re(MIC_ACTIVE_SRC).test(t);
  if (muted && !active) return true;
  if (active && !muted) return false;
  return null;
}

// --- кнопка выхода из созвона (Leave в обычной встрече, End в PMN) --------
export const LEAVE_SRCS = [
  "leave meeting", "leave this meeting", "выйти (с|из) (встречи|созвона)",
  "оставить встречу", "покинуть встречу",
  "^leave$", "^выйти$", "^покинуть$", "^оставить$", // встреча 41: aria-label "Leave" голяком
  "end meeting", "end for all", "end all meetings", "end call", "^end$",
  "завершить (встреч|созвон)", "закончить (встреч|созвон)",
];

// Диалог подтверждения после Leave/End.
export const LEAVE_DIALOG_SRCS = [
  "leave meeting", "leave this meeting", "выйти (с|из) (встречи|созвона)",
  "disconnect", "отцепиться",
  "end meeting", "end for all", "end all meetings", "end your meeting",
  "завершить (встреч|созвон)", "закончить (встреч|созвон)",
];

// Один режим для классификатора страницы: признак "я в зале".
export const END_CONTROL_SRC = LEAVE_SRCS.join("|");

function matchesAny(label, srcs) {
  const t = norm(label);
  if (!t) return false;
  return srcs.some((s) => re(s).test(t));
}

export function isLeaveMeetingLabel(label) {
  return matchesAny(label, [
    "leave meeting", "leave this meeting", "выйти (с|из) (встречи|созвона)",
    "оставить встречу", "покинуть встречу", "^leave$",
  ]);
}

// "End", "End meeting (for all)", "End all meetings…" — НЕ "recommend" "send":
// варианты с голым "end" требуют границы слова.
export function isEndMeetingLabel(label) {
  return matchesAny(label, [
    "^end$", "^end\\s", "end meeting", "end for all", "end all meetings",
    "end your meeting", "end call",
    "завершить (встреч|созвон)", "закончить (встреч|созвон)",
  ]);
}

export function isJoinedControlLabel(label) {
  return isLeaveMeetingLabel(label) || isEndMeetingLabel(label);
}

// --- структурные признаки DOM (встреча 40: тулбар Zoom скрыт без мыши, ---
// --- innerText пуст, но кнопка Leave есть в DOM как #leave_button) --------
export const JOINED_DOM_SEL =
  '#leave_button, [data-tid="leave_button"], [data-tid="leave_meeting"], ' +
  '#disconnect_call_button, #meetingControlBtnsLeave';
// Баннер "нет аудио" (пускается после входа без подключения звука).
export const NO_AUDIO_SEL =
  '#join_with_audio_link, [data-tid="join_with_audio_link"]';

// Признак зала БЕЗ Leave-кнопки (встреча 43: Leave не совпал ни с одним
// паттерном, но aria-label "mute my microphone"/"unmute my microphone"
// бывает ТОЛЬКО в зале — на pre-join preview тот называется просто "mute").
export const IN_MEETING_LABELS = [
  "^mute my microphone$", "^unmute my microphone$",
  "^open the participants list",
];

export function isInMeetingLabel(label) {
  const t = norm(label);
  if (!t) return false;
  return IN_MEETING_LABELS.some((s) => re(s).test(t));
}

export const IN_MEETING_SRC = IN_MEETING_LABELS.join("|");

// --- встреча завершена хостом (job 17) ------------------------------------
// Zoom показывает модалку "This meeting has been ended by host" — НЕ "the
// meeting has ended". При этом (screenshot job 17) нижний тулбар с Leave
// остаётся в DOM, так что обычный порядок leaveBtn>ended не срабатывает:
// для модалки введён отдельный сигнал endedDialog, идущий перед leaveBtn.
// Чтобы не ложных срабатываний по textContent всего фрейма (чат кого угодно),
// dialog-тексты в evaluate ограничены короткими узлами-диалогами.
export const ENDED_MEETING_SRC =
  "meeting has\\s+(been\\s+)?ended" +
  "|встреча (завершена|окончена)" +
  "|совещание (завершено|окончено)";

export function meetingEndedInText(text) {
  return re(ENDED_MEETING_SRC).test(String(text || ""));
}

// --- вынесение участника хостом (job 40) --------------------------------------
// Модаль "You have been removed / You have been removed from this meeting by
// the host." с кнопкой Exit. Тулбар с Leave при этом остаётся в DOM, а
// ENDED_MEETING_SRC фразу "removed" не ловит — без отдельного сигнала бот
// живёт до таймера тишины (job 40: ~8.5 min после удаления).
export const REMOVED_SRC =
  "you have\\s+been\\s+removed|removed\\s+from\\s+this\\s+meeting" +
  "|вас\\s+удалили|вы\\s+были\\s+удалены";

export function removedInText(text) {
  return re(REMOVED_SRC).test(String(text || ""));
}

// --- неверный пароль встречи (job 63) ----------------------------------------
// Zoom на pre-join показывает красный "Incorrect Password" под полем passcode.
// Без отдельного сигнала бот продолжал жать Join до дедлайна и падал как
// not_started, не позвав оператора. Сигнал вычисляется только в том же
// фрейме, где есть поле passcode, чтобы чат/посторонний текст не давал ложных
// срабатываний.
export const WRONG_PASSWORD_SRC =
  "incorrect\\s+password|invalid\\s+password|wrong\\s+password" +
  "|неверный\\s+пароль|неправильный\\s+пароль|ошибочный\\s+пароль";

export function passwordErrorInText(text) {
  return re(WRONG_PASSWORD_SRC).test(String(text || ""));
}

// --- экран запроса пароля встречи без известного пароля ----------------------
// Zoom показывает поле passcode на pre-join, если встреча защищена паролем, а
// в ссылке его нет. Без отдельного сигнала бот жал Join с пустым полем до
// дедлайна и падал как not_started, не позвав оператора. Сигнал вычисляется
// по видимому полю passcode (а не по тексту ошибки, как wrong_password).
export function passcodePromptFromInput(hasVisiblePassInput) {
  return !!hasVisiblePassInput;
}

// Кнопка в диалоге удаления.
export const EXIT_DIALOG_SRCS = ["^exit$", "^выйти$", "^выход$"];

// Чистый verdict по агрегированным сигналам (для тестов).
// Порядок важен (встреча 45/46): структурный признак зала (leaveBtn)
// идёт ПЕРЕД bot_wall — на живой записи текст встроенных фреймов (team-chat,
// whiteboard) случайно содержал фразы антибот-стены, а кнопки зала при этом
// были на месте. На настоящей стене кнопок зала НЕТ, так что порядок
// безопасен.
// Порядок изменён (job 17): endedDialog (модаль "has been ended by host")
// идёт ПЕРЕД leaveBtn — при такой модалке тулбар с Leave ещё в DOM.
export function verdictFromSignals(s) {
  if (s.signRequired) return "login_required";
  if (s.endedDialog) return "meeting_ended";
  if (s.removedDialog) return "removed";
  if (s.leaveBtn) return "joined";
  if (s.botWall && !s.captcha) return "bot_wall";
  if (s.ended) return "meeting_ended";
  if (s.badPassword) return "wrong_password";
  if (s.passcodePrompt) return "passcode_required";
  if (s.captcha) return "captcha";
  if (s.waitingRoom) return "waiting_room";
  if (s.joinBrowser || s.join || s.micJoin) return "prejoin";
  return "pending";
}
