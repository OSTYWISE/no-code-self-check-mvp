"use strict";

const state = {
  user: null,
  tickets: [],
  currentAttempt: null,
  startRequestId: null,
  completeRequestId: null,
  toastTimer: null,
  recordings: { initial: null, followup: null },
  recorders: { initial: null, followup: null },
  answerModes: { initial: "text", followup: "text" },
};

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

function requestId() {
  return globalThis.crypto?.randomUUID?.() || `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
  })[char]);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    method: options.method || "GET",
    headers: options.body ? { "Content-Type": "application/json" } : {},
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error?.message || `Ошибка запроса (${response.status})`);
    error.status = response.status;
    error.code = data.error?.code;
    throw error;
  }
  return data;
}

function showToast(message, type = "error") {
  clearTimeout(state.toastTimer);
  const toast = $("#toast");
  toast.textContent = message;
  toast.className = `toast${type === "success" ? " success" : ""}`;
  toast.hidden = false;
  state.toastTimer = setTimeout(() => { toast.hidden = true; }, 6500);
}

function clearToast() {
  clearTimeout(state.toastTimer);
  $("#toast").hidden = true;
}

async function withBusy(button, work) {
  if (!button) return work();
  const original = button.disabled;
  button.disabled = true;
  try {
    return await work();
  } finally {
    button.disabled = original;
  }
}

function setAuthTab(mode) {
  const login = mode === "login";
  $("#login-form").hidden = !login;
  $("#register-form").hidden = login;
  $("#login-tab").classList.toggle("active", login);
  $("#register-tab").classList.toggle("active", !login);
  $("#login-tab").setAttribute("aria-selected", String(login));
  $("#register-tab").setAttribute("aria-selected", String(!login));
}

function showAuth() {
  state.user = null;
  state.currentAttempt = null;
  $("#auth-view").hidden = false;
  $("#app-view").hidden = true;
}

async function afterAuth(user) {
  state.user = user;
  state.currentAttempt = null;
  $("#auth-view").hidden = true;
  $("#app-view").hidden = false;
  $("#user-label").textContent = user.is_guest ? "Гостевой доступ" : user.email;
  $("#demo-choice").hidden = Boolean(user.is_guest);
  $("#is-demo").checked = false;
  $("#metrics-scope").value = user.is_guest ? "demo" : "actual";
  clearToast();
  showView("trainer");
  resetAttempt();
  await Promise.all([loadTickets(), loadHistory(), loadMetrics()]);
}

function showView(name) {
  $$(".view-section").forEach((section) => { section.hidden = section.id !== `view-${name}`; });
  $$(".nav-link").forEach((button) => button.classList.toggle("active", button.dataset.view === name));
  if (name === "history") loadHistory().catch((error) => showToast(error.message));
  if (name === "metrics") loadMetrics().catch((error) => showToast(error.message));
}

async function loadTickets() {
  const data = await api("/api/tickets");
  state.tickets = data.tickets;
  const list = $("#ticket-list");
  list.innerHTML = state.tickets.map((ticket, index) => `
    <label class="ticket-option" data-ticket="${escapeHtml(ticket.id)}">
      <input type="radio" name="ticket" value="${escapeHtml(ticket.id)}">
      <span>
        <h3>${escapeHtml(ticket.question)}</h3>
        <p>${escapeHtml(ticket.course)} · ${ticket.key_points.length} пунктов рубрики</p>
      </span>
      <span class="ticket-number">0${index + 1}</span>
    </label>
  `).join("");
  $$(".ticket-option").forEach((option) => {
    option.addEventListener("click", () => {
      $$(".ticket-option").forEach((item) => item.classList.remove("selected"));
      option.classList.add("selected");
      option.querySelector("input").checked = true;
      $("#start-attempt").disabled = false;
    });
  });
}

function recorderParts(stage) {
  const root = document.querySelector(`[data-recorder="${stage}"]`);
  return {
    root,
    modes: [...root.querySelectorAll("[data-mode]")],
    voicePanel: root.querySelector(".voice-panel"),
    record: root.querySelector("[data-record]"),
    stop: root.querySelector("[data-stop]"),
    status: root.querySelector("[data-record-status]"),
    review: root.querySelector("[data-audio-review]"),
    playback: root.querySelector("[data-playback]"),
    rerecord: root.querySelector("[data-rerecord]"),
  };
}

function setAnswerMode(stage, mode) {
  state.answerModes[stage] = mode;
  const parts = recorderParts(stage);
  parts.modes.forEach((button) => button.classList.toggle("active", button.dataset.mode === mode));
  parts.voicePanel.hidden = mode !== "voice";
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 1)[1]);
    reader.onerror = () => reject(reader.error || new Error("Не удалось прочитать аудио"));
    reader.readAsDataURL(blob);
  });
}

function showRecording(stage, recording) {
  const parts = recorderParts(stage);
  parts.review.hidden = !recording;
  parts.record.hidden = Boolean(recording);
  parts.stop.hidden = true;
  if (recording) {
    parts.playback.src = recording.url;
    parts.status.textContent = `Записано ${Math.round(recording.duration)} с`;
    parts.status.classList.remove("recording");
  } else {
    parts.playback.removeAttribute("src");
    parts.playback.load();
    parts.status.textContent = "Микрофон пока выключен";
    parts.status.classList.remove("recording");
  }
}

async function startRecording(stage) {
  if (!navigator.mediaDevices?.getUserMedia || !globalThis.MediaRecorder) {
    showToast("В этом браузере запись недоступна. Выбери ответ текстом.");
    setAnswerMode(stage, "text");
    return;
  }
  try {
    const previous = state.recorders[stage];
    if (previous?.recorder?.state === "recording") return;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
    const mime = candidates.find((candidate) => MediaRecorder.isTypeSupported(candidate));
    const recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    const chunks = [];
    const startedAt = Date.now();
    const runtime = { recorder, stream, chunks, startedAt, timer: null };
    state.recorders[stage] = runtime;
    state.recordings[stage] = null;
    showRecording(stage, null);
    const parts = recorderParts(stage);
    parts.record.hidden = true;
    parts.stop.hidden = false;
    parts.status.textContent = "Идёт запись · 0 с";
    parts.status.classList.add("recording");

    recorder.addEventListener("dataavailable", (event) => {
      if (event.data.size) chunks.push(event.data);
    });
    recorder.addEventListener("error", (event) => {
      showToast(event.error?.message || "Ошибка записи");
      stopTracks(stage);
    });
    recorder.addEventListener("stop", async () => {
      clearInterval(runtime.timer);
      parts.stop.hidden = true;
      try {
        const blob = new Blob(chunks, { type: recorder.mimeType || mime || "audio/webm" });
        const dataBase64 = await blobToBase64(blob);
        const url = URL.createObjectURL(blob);
        state.recordings[stage] = {
          blob, data_base64: dataBase64, url,
          mime: blob.type.split(";", 1)[0],
          duration: Math.max(0.1, (Date.now() - startedAt) / 1000),
        };
        showRecording(stage, state.recordings[stage]);
      } catch (error) {
        showToast(error.message || "Не удалось подготовить аудио");
      } finally {
        stopTracks(stage);
      }
    });
    recorder.start(250);
    runtime.timer = setInterval(() => {
      const elapsed = Math.floor((Date.now() - startedAt) / 1000);
      parts.status.textContent = `Идёт запись · ${elapsed} с`;
      if (elapsed >= 180) stopRecording(stage);
    }, 500);
  } catch (error) {
    showToast(error.name === "NotAllowedError" ? "Доступ к микрофону не разрешён. Можно ответить текстом." : error.message);
    stopTracks(stage);
  }
}

function stopTracks(stage) {
  const runtime = state.recorders[stage];
  if (runtime) {
    clearInterval(runtime.timer);
    runtime.stream.getTracks().forEach((track) => track.stop());
  }
  state.recorders[stage] = null;
}

function stopRecording(stage) {
  const runtime = state.recorders[stage];
  if (runtime?.recorder?.state === "recording") runtime.recorder.stop();
  else stopTracks(stage);
}

function resetRecording(stage) {
  stopTracks(stage);
  state.recordings[stage] = null;
  showRecording(stage, null);
  recorderParts(stage).record.hidden = false;
}

function speakQuestion(stage) {
  if (!globalThis.speechSynthesis || !globalThis.SpeechSynthesisUtterance) {
    showToast("Озвучка в этом браузере недоступна");
    return;
  }
  const text = stage === "initial" ? $("#initial-question").textContent : $("#followup-question").textContent;
  const button = document.querySelector(`[data-speak="${stage}"]`);
  speechSynthesis.cancel();
  const utterance = new SpeechSynthesisUtterance(text);
  utterance.lang = "ru-RU";
  utterance.rate = 1;
  button.classList.add("speaking");
  utterance.onend = utterance.onerror = () => button.classList.remove("speaking");
  speechSynthesis.speak(utterance);
}

function renderSavedAudio(stage, metadata) {
  if (!metadata?.has_audio) return;
  showRecording(stage, {
    url: metadata.url,
    mime: metadata.mime,
    duration: metadata.duration || 0,
    saved: true,
  });
}

function renderResultAudio(attempt) {
  const container = $("#result-audio");
  const rows = [
    ["initial", "Первый ответ"],
    ["followup", "После уточнения"],
  ].filter(([stage]) => attempt.audio?.[stage]?.has_audio);
  container.hidden = !rows.length;
  container.innerHTML = rows.length ? `<h3>Голосовые ответы</h3>${rows.map(([stage, label]) => `
    <div class="result-audio-row"><span>${label} · ${Math.round(attempt.audio[stage].duration || 0)} с</span>
      <audio controls preload="metadata" src="${escapeHtml(attempt.audio[stage].url)}"></audio>
    </div>`).join("")}` : "";
}

function resetAttempt() {
  state.currentAttempt = null;
  state.startRequestId = null;
  state.completeRequestId = null;
  $("#initial-form").reset();
  $("#followup-form").reset();
  $("#rubric-form").reset();
  resetRecording("initial");
  resetRecording("followup");
  setAnswerMode("initial", "text");
  setAnswerMode("followup", "text");
  globalThis.speechSynthesis?.cancel();
  $("#initial-count").textContent = "0 / 5000";
  $("#followup-count").textContent = "0 / 5000";
  $("#attempt-badge").hidden = true;
  setStep("tickets");
}

function setStep(name) {
  ["tickets", "initial", "followup", "rubric", "result"].forEach((step) => {
    $(`#step-${step}`).hidden = step !== name;
  });
  const order = ["tickets", "initial", "followup", "rubric"];
  const currentIndex = name === "result" ? order.length : order.indexOf(name);
  $$(".stepper li").forEach((item) => {
    const index = order.indexOf(item.dataset.step);
    item.classList.toggle("active", index === currentIndex);
    item.classList.toggle("done", index < currentIndex);
  });
}

function renderAttempt(attempt) {
  state.currentAttempt = attempt;
  resetRecording("initial");
  resetRecording("followup");
  const badge = $("#attempt-badge");
  badge.textContent = attempt.is_demo ? "Учебная попытка" : "Фактическая попытка";
  badge.hidden = false;
  $("#initial-question").textContent = attempt.ticket.question;
  $("#followup-question").textContent = attempt.ticket.followup_question;
  $("#reference-answer").textContent = attempt.ticket.reference_answer;
  $("#initial-answer").value = attempt.answer_initial || "";
  $("#followup-answer").value = attempt.answer_followup || "";
  const initialAudio = attempt.audio?.initial;
  $("#initial-recap").innerHTML = `${escapeHtml(attempt.answer_initial || (initialAudio?.has_audio ? `Голосовой ответ · ${Math.round(initialAudio.duration || 0)} с` : ""))}${initialAudio?.has_audio ? `<audio controls preload="metadata" src="${escapeHtml(initialAudio.url)}"></audio>` : ""}`;
  renderSavedAudio("initial", initialAudio);
  renderSavedAudio("followup", attempt.audio?.followup);
  updateCount("initial");
  updateCount("followup");

  if (attempt.status === "started") setStep("initial");
  if (attempt.status === "initial_answered") setStep("followup");
  if (attempt.status === "followup_answered") {
    renderRubric(attempt);
    setStep("rubric");
  }
  if (attempt.status === "completed") {
    renderRubric(attempt);
    renderResult(attempt);
    setStep("result");
  }
}

function renderRubric(attempt) {
  const coverage = attempt.key_point_coverage || {};
  $("#rubric-rows").innerHTML = attempt.ticket.key_points.map((point) => {
    const saved = coverage[point.id] || {};
    return `<tr data-point="${escapeHtml(point.id)}">
      <td>${escapeHtml(point.label)}</td>
      <td><input type="checkbox" data-kind="initial" aria-label="До: ${escapeHtml(point.label)}" ${saved.covered_initial ? "checked" : ""}></td>
      <td><input type="checkbox" data-kind="final" aria-label="После: ${escapeHtml(point.label)}" ${saved.covered_final ? "checked" : ""}></td>
    </tr>`;
  }).join("");
  $$("#rubric-rows input").forEach((input) => input.addEventListener("change", updateScorePreview));
  updateScorePreview();
}

function coverageFromForm() {
  return $$("#rubric-rows tr").map((row) => ({
    id: row.dataset.point,
    covered_initial: row.querySelector('[data-kind="initial"]').checked,
    covered_final: row.querySelector('[data-kind="final"]').checked,
  }));
}

function updateScorePreview() {
  const coverage = coverageFromForm();
  const total = coverage.length || 1;
  const initial = Math.round(1000 * coverage.filter((item) => item.covered_initial).length / total) / 100;
  const final = Math.round(1000 * coverage.filter((item) => item.covered_final).length / total) / 100;
  $("#score-preview").textContent = `${initial} → ${final} из 10`;
}

function renderNotification(notification) {
  const card = $("#result-notification");
  if (!notification || notification.status === "not_created") {
    card.hidden = true;
    return;
  }
  const content = {
    delivered: ["Уведомление доставлено", `ntfy ID: ${notification.external_message_id || "—"} · HTTP ${notification.http_status || "—"} · внешних запросов: ${notification.attempt_count}`],
    failed: ["Ошибка интеграции", `${notification.error_message || "ntfy отклонил запрос"}. Результат самопроверки сохранён; можно повторить отправку.`],
    unknown: ["Доставка не подтверждена", `${notification.error_message || "Нет подтверждения от ntfy"}. Повтор использует тот же sequence ID; результат сохранён.`],
    pending: ["Отправка уже выполняется", "Повторный запуск не создаёт параллельную внешнюю операцию."],
    not_configured: ["Интеграция не настроена", "Результат сохранён. Для внешнего уведомления задайте NTFY_TOPIC при запуске; ответы и email наружу не передаются."],
  }[notification.status] || ["Статус интеграции", notification.status];
  card.hidden = false;
  card.dataset.status = notification.status;
  $("#notification-status").textContent = content[0];
  $("#notification-detail").textContent = content[1];
  const retry = $("#retry-notification");
  retry.hidden = !["delivered", "failed", "unknown"].includes(notification.status);
  retry.textContent = notification.status === "delivered" ? "Проверить повтор" : "Повторить отправку";
  const names = {
    integration_not_configured: "Интеграция не настроена",
    delivery_started: "Запрос внешнему сервису",
    delivered: "Подтверждение и ID получены",
    delivery_failed: "Подтверждённая ошибка внешнего сервиса",
    delivery_unconfirmed: "Статус не подтверждён",
    repeat_suppressed: "Повтор обработан без нового внешнего запроса",
  };
  $("#notification-log").innerHTML = (notification.events || []).map((event) => `
    <div class="integration-event"><b>${escapeHtml(names[event.event_name] || event.event_name)}</b><span>${escapeHtml(new Date(event.created_at).toLocaleString("ru-RU"))}</span><code>${escapeHtml(JSON.stringify(event.payload))}</code></div>
  `).join("");
}

function renderResult(attempt) {
  renderResultAudio(attempt);
  renderNotification(attempt.notification);
  $("#result-id").textContent = `ID записи: ${attempt.id}`;
  $("#result-initial").textContent = `${attempt.score_initial} / 10`;
  $("#result-final").textContent = `${attempt.score_final} / 10`;
  const gain = Math.round((attempt.score_final - attempt.score_initial) * 10) / 10;
  $("#result-gain").textContent = `${gain > 0 ? "+" : ""}${gain}`;
  const weak = attempt.ticket.key_points.filter((point) => !attempt.key_point_coverage[point.id]?.covered_final);
  const container = $("#result-weak");
  container.innerHTML = "";
  const title = document.createElement("h3");
  title.textContent = weak.length ? "Осталось повторить" : "Все пункты отмечены как раскрытые";
  container.append(title);
  if (weak.length) {
    const list = document.createElement("ul");
    weak.forEach((point) => {
      const item = document.createElement("li");
      item.textContent = point.label;
      list.append(item);
    });
    container.append(list);
  } else {
    const note = document.createElement("p");
    note.className = "muted";
    note.textContent = "Попробуй пройти другой билет или повторить этот через некоторое время.";
    container.append(note);
  }
}

async function loadHistory() {
  if (!state.user) return;
  const data = await api("/api/attempts");
  const list = $("#history-list");
  if (!data.attempts.length) {
    list.innerHTML = '<div class="empty-state">Попыток пока нет. Выбери первый билет в тренажёре.</div>';
    return;
  }
  list.innerHTML = data.attempts.map((attempt) => {
    const completed = attempt.status === "completed";
    return `<article class="history-item">
      <div><h3>${escapeHtml(attempt.ticket.question)}</h3><p>${new Date(attempt.started_at).toLocaleString("ru-RU")} · ${attempt.is_demo ? "учебная" : "фактическая"} · ${completed ? "завершена" : "в работе"}</p></div>
      <div class="history-score"><b>${completed ? `${attempt.score_final}/10` : "—"}</b><span>${completed ? `до: ${attempt.score_initial}/10` : "нет результата"}</span></div>
      <button class="button button-secondary" data-open-attempt="${escapeHtml(attempt.id)}" type="button">${completed ? "Открыть" : "Продолжить"}</button>
    </article>`;
  }).join("");
  $$('[data-open-attempt]').forEach((button) => button.addEventListener("click", async () => {
    try {
      const data = await api(`/api/attempts/${button.dataset.openAttempt}`);
      showView("trainer");
      renderAttempt(data.attempt);
    } catch (error) { showToast(error.message); }
  }));
}

function fmt(value, suffix = "") {
  return value === null || value === undefined ? "—" : `${Number(value).toLocaleString("ru-RU", { maximumFractionDigits: 1 })}${suffix}`;
}

function fmtTime(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${seconds} с`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return rest ? `${minutes} мин ${rest} с` : `${minutes} мин`;
}

async function loadMetrics() {
  if (!state.user) return;
  const scope = $("#metrics-scope").value;
  const data = await api(`/api/metrics?scope=${encodeURIComponent(scope)}`);
  $("#metric-completion").textContent = fmt(data.completion_rate, "%");
  $("#metric-attempts").textContent = `${data.completed} из ${data.started} попыток`;
  $("#metric-final").textContent = fmt(data.average_final);
  $("#metric-gain").textContent = data.average_gain === null ? "—" : `${data.average_gain > 0 ? "+" : ""}${fmt(data.average_gain)}`;
  $("#metric-time").textContent = fmtTime(data.median_seconds);
  const top = data.weak_points[0];
  $("#metric-weak").textContent = top ? fmt(top.share, "%") : "—";
  $("#metric-weak-label").textContent = top ? top.label : "нет завершённых попыток";
  const chart = $("#weak-chart");
  if (!data.weak_points.length) {
    chart.innerHTML = '<div class="empty-state">Нет данных для этого фильтра.</div>';
    return;
  }
  chart.innerHTML = data.weak_points.slice(0, 6).map((point) => `
    <div class="weak-row" title="${escapeHtml(point.label)}">
      <span class="weak-label">${escapeHtml(point.label)}</span>
      <progress class="weak-progress" max="100" value="${Math.max(0, Math.min(100, point.share))}" aria-label="${escapeHtml(point.label)}: ${fmt(point.share, "%")}"></progress>
      <span class="weak-value">${fmt(point.share, "%")}</span>
    </div>
  `).join("");
}

function updateCount(stage) {
  const value = $(`#${stage}-answer`).value.length;
  $(`#${stage}-count`).textContent = `${value} / 5000`;
}

// Voice recording and spoken questions
["initial", "followup"].forEach((stage) => {
  const parts = recorderParts(stage);
  parts.modes.forEach((button) => button.addEventListener("click", () => setAnswerMode(stage, button.dataset.mode)));
  parts.record.addEventListener("click", () => startRecording(stage));
  parts.stop.addEventListener("click", () => stopRecording(stage));
  parts.rerecord.addEventListener("click", () => resetRecording(stage));
  setAnswerMode(stage, "text");
});
$$("[data-speak]").forEach((button) => button.addEventListener("click", () => speakQuestion(button.dataset.speak)));

// Authentication events
$("#login-tab").addEventListener("click", () => setAuthTab("login"));
$("#register-tab").addEventListener("click", () => setAuthTab("register"));

$("#guest-button").addEventListener("click", (event) => withBusy(event.currentTarget, async () => {
  try {
    const data = await api("/api/auth/guest", { method: "POST", body: {} });
    await afterAuth(data.user);
  } catch (error) { showToast(error.message); }
}));

$("#login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const button = event.submitter;
  withBusy(button, async () => {
    try {
      const form = new FormData(event.target);
      const data = await api("/api/auth/login", { method: "POST", body: { email: form.get("email"), password: form.get("password") } });
      await afterAuth(data.user);
    } catch (error) { showToast(error.message); }
  });
});

$("#register-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const button = event.submitter;
  withBusy(button, async () => {
    try {
      const form = new FormData(event.target);
      const data = await api("/api/auth/register", { method: "POST", body: { email: form.get("email"), password: form.get("password") } });
      await afterAuth(data.user);
    } catch (error) { showToast(error.message); }
  });
});

$("#logout-button").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST", body: {} }); } catch (_) { /* local logout still works */ }
  showAuth();
});

// Navigation
$$(".nav-link").forEach((button) => button.addEventListener("click", () => showView(button.dataset.view)));
$$('[data-go]').forEach((button) => button.addEventListener("click", () => showView(button.dataset.go)));
$("#brand-home").addEventListener("click", (event) => { event.preventDefault(); showView("trainer"); });
$("#new-attempt").addEventListener("click", resetAttempt);
$("#refresh-history").addEventListener("click", (event) => withBusy(event.currentTarget, async () => {
  try { await loadHistory(); } catch (error) { showToast(error.message); }
}));
$("#metrics-scope").addEventListener("change", () => loadMetrics().catch((error) => showToast(error.message)));

// Main flow
$("#start-attempt").addEventListener("click", (event) => withBusy(event.currentTarget, async () => {
  const selected = $("input[name='ticket']:checked");
  if (!selected) return;
  clearToast();
  state.startRequestId ||= requestId();
  try {
    const data = await api("/api/attempts", {
      method: "POST",
      body: {
        ticket_id: selected.value,
        request_id: state.startRequestId,
        is_demo: state.user.is_guest ? true : $("#is-demo").checked,
      },
    });
    renderAttempt(data.attempt);
    await loadHistory();
  } catch (error) { showToast(error.message); }
}));

["initial", "followup"].forEach((stage) => {
  $(`#${stage}-answer`).addEventListener("input", () => updateCount(stage));
  $(`#${stage}-form`).addEventListener("submit", (event) => {
    event.preventDefault();
    const button = event.submitter;
    withBusy(button, async () => {
      clearToast();
      const answer = $(`#${stage}-answer`).value;
      const mode = state.answerModes[stage];
      const recording = state.recordings[stage];
      if (mode === "voice" && !recording?.data_base64) {
        showToast("Сначала запиши голосовой ответ или выбери режим «Текстом».");
        return;
      }
      if (mode === "text" && answer.trim().length < 20) {
        showToast("В текстовом режиме нужно не менее 20 символов.");
        return;
      }
      const payload = { answer };
      if (mode === "voice") {
        payload.audio = {
          data_base64: recording.data_base64,
          mime: recording.mime,
          duration: recording.duration,
        };
      }
      try {
        const data = await api(`/api/attempts/${state.currentAttempt.id}/${stage}`, {
          method: "PUT", body: payload,
        });
        renderAttempt(data.attempt);
        await loadHistory();
      } catch (error) {
        // Do not clear or overwrite the textarea: the user can retry after a failure.
        showToast(`${error.message} Введённый текст оставлен в форме.`);
      }
    });
  });
});

$("#rubric-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const button = event.submitter;
  withBusy(button, async () => {
    clearToast();
    state.completeRequestId ||= requestId();
    try {
      const data = await api(`/api/attempts/${state.currentAttempt.id}/complete`, {
        method: "POST",
        body: { request_id: state.completeRequestId, key_points: coverageFromForm() },
      });
      renderAttempt(data.attempt);
      $("#metrics-scope").value = data.attempt.is_demo ? "demo" : "actual";
      await Promise.all([loadHistory(), loadMetrics()]);
      showToast("Результат сохранён в базе", "success");
    } catch (error) { showToast(error.message); }
  });
});

$("#retry-notification").addEventListener("click", (event) => withBusy(event.currentTarget, async () => {
  if (!state.currentAttempt) return;
  try {
    const data = await api(`/api/attempts/${state.currentAttempt.id}/notify`, { method: "POST", body: {} });
    state.currentAttempt.notification = data.notification;
    renderNotification(data.notification);
    if (data.notification.repeat_suppressed) {
      showToast("Повтор обработан: новый внешний запрос не отправлялся", "success");
    } else if (data.notification.status === "delivered") {
      showToast("Уведомление доставлено в ntfy", "success");
    } else {
      showToast(data.notification.error_message || "Доставка не подтверждена");
    }
  } catch (error) { showToast(error.message); }
}));

// Initial session restore
(async () => {
  try {
    const data = await api("/api/auth/me");
    await afterAuth(data.user);
  } catch (error) {
    if (error.status !== 401) showToast(error.message);
    showAuth();
  }
})();
