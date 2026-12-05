"use strict";

const $ = (id) => document.getElementById(id);
const ui = {
  state: null, tab: "live", selectedId: null, selectedClip: null, analysis: null,
  plan: null, previewMode: "source", seenJobs: new Set(), planRequest: 0,
  signatures: {}, frameRequest: null, lastMomentId: null,
};
const video = $("source-video");
const audio = $("preview-audio");
const reelCanvas = $("reel-canvas");
const reelContext = reelCanvas.getContext("2d");
let planTimer;
let settingsTimer;

function node(tag, className, text) {
  const value = document.createElement(tag);
  if (className) value.className = className;
  if (text !== undefined) value.textContent = text;
  return value;
}

function seconds(value) {
  const total = Math.max(0, Math.floor(value || 0));
  const minutes = Math.floor(total / 60);
  return minutes + ":" + String(total % 60).padStart(2, "0");
}

function sizeLabel(value) {
  if (value >= 1e9) return (value / 1e9).toFixed(2) + " GB";
  if (value >= 1e6) return (value / 1e6).toFixed(1) + " MB";
  if (value >= 1e3) return (value / 1e3).toFixed(1) + " KB";
  return value + " B";
}

function timeLabel(value) {
  if (!value) return "";
  return new Date(value).toLocaleString(undefined, {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"});
}

function delayLabel(value) {
  return (Number(value) >= 0 ? "+" : "") + Number(value).toFixed(2) + "s";
}

function showError(message, id = "request-error") {
  const target = $(id);
  target.textContent = message || "";
  target.hidden = !message;
}

async function api(path, body) {
  const options = {signal: AbortSignal.timeout(120000)};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || "The local request failed.");
  return value;
}

function setTab(tab) {
  ui.tab = tab;
  for (const name of ["live", "editor"]) {
    const active = name === tab;
    $(name + "-tab").setAttribute("aria-selected", String(active));
    $(name + "-tab").tabIndex = active ? 0 : -1;
    $(name + "-panel").hidden = !active;
  }
  if (tab !== "editor") {
    video.pause();
    audio.pause();
  } else {
    drawPreview();
  }
}

for (const name of ["live", "editor"]) {
  $(name + "-tab").addEventListener("click", () => setTab(name));
  $(name + "-tab").addEventListener("keydown", (event) => {
    if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const target = event.key === "Home" ? "live" : event.key === "End" ? "editor" : name === "live" ? "editor" : "live";
      setTab(target);
      $(target + "-tab").focus();
    }
  });
}

$("stream-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  showError("");
  $("start-button").disabled = true;
  try {
    await api("/api/start", {url: $("stream-url").value});
    await refreshState();
  } catch (error) {
    showError(error.message);
    $("start-button").disabled = Boolean(ui.state?.clipper.active);
  }
});

$("stop-button").addEventListener("click", async () => {
  $("stop-button").disabled = true;
  try {
    await api("/api/stop", {});
    await refreshState();
  } catch (error) {
    showError(error.message);
  }
});

$("clip-button").addEventListener("click", async () => {
  const button = $("clip-button");
  button.disabled = true;
  try {
    clearTimeout(settingsTimer);
    const result = await api("/api/clip", {
      audio_delay: Number($("audio-delay").value), landscape_mode: $("landscape-mode").value,
    });
    ui.lastMomentId = result.moment.id;
    $("moment-feedback").textContent = "Moment saved. Waiting for the next 40s of video.";
    button.classList.add("saved");
    setTimeout(() => button.classList.remove("saved"), 700);
    await refreshState();
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = !ui.state?.clipper.active || !ui.state.clipper.streamer;
  }
});

function saveSettings() {
  clearTimeout(settingsTimer);
  settingsTimer = setTimeout(async () => {
    try {
      await api("/api/settings", {
        audio_delay: Number($("audio-delay").value), landscape_mode: $("landscape-mode").value,
      });
    } catch (error) {
      showError(error.message);
    }
  }, 200);
}

$("audio-delay").addEventListener("input", () => {
  $("audio-delay-value").value = delayLabel($("audio-delay").value);
  saveSettings();
});
$("landscape-mode").addEventListener("change", saveSettings);

function badge(text, status) {
  return node("span", "kind-label " + status, text);
}

function updateStreamerFilter(clips) {
  const streamers = [...new Set(clips.map((clip) => clip.streamer))].sort();
  const signature = JSON.stringify(streamers);
  if (ui.signatures.streamers === signature) return;
  ui.signatures.streamers = signature;
  const selected = $("live-streamer-filter").value;
  $("live-streamer-filter").replaceChildren(new Option("All streamers", ""));
  for (const streamer of streamers) $("live-streamer-filter").add(new Option(streamer, streamer));
  $("live-streamer-filter").value = streamers.includes(selected) ? selected : "";
}

function renderClips() {
  if (!ui.state) return;
  const allClips = ui.state.clipper.clips;
  updateStreamerFilter(allClips);
  const clips = allClips.filter((clip) =>
    (!$("live-kind-filter").value || clip.kind === $("live-kind-filter").value) &&
    (!$("live-streamer-filter").value || clip.streamer === $("live-streamer-filter").value)
  );
  const signature = JSON.stringify(clips) + ui.state.clipper.indexing;
  if (ui.signatures.table !== signature) {
    ui.signatures.table = signature;
    const rows = [];
    for (const clip of clips) {
      const row = node("tr");
      const name = node("td");
      const title = node("div", "clip-name", clip.filename);
      title.title = clip.filename;
      name.append(title);
      if (clip.note || clip.error) name.append(node("span", "clip-time", clip.note || clip.error));
      const streamer = node("td", "", clip.streamer);
      streamer.append(node("time", "clip-time", timeLabel(clip.created_at)));
      const type = node("td");
      type.append(badge(clip.kind === "manual" ? "Manual" : clip.kind + (clip.spike_ratio ? " · " + clip.spike_ratio.toFixed(1) + "×" : ""), clip.kind));
      const action = node("td");
      const button = node("button", "edit-clip", "Edit");
      button.type = "button";
      button.dataset.clipId = clip.id;
      button.disabled = Boolean(clip.error);
      action.append(button);
      row.append(name, streamer, type, node("td", "", seconds(clip.duration)), node("td", "", sizeLabel(clip.size)), action);
      rows.push(row);
    }
    if (!rows.length) {
      const row = node("tr");
      const cell = node("td", "empty-table", ui.state.clipper.indexing ? "Loading the clip inbox…" : allClips.length ? "No clips match these filters." : "Clips appear after a saved moment has enough recorded video.");
      cell.colSpan = 6;
      row.append(cell);
      rows.push(row);
    }
    $("clip-table-body").replaceChildren(...rows);
  }
  renderInbox();
}

function renderInbox() {
  if (!ui.state) return;
  const search = $("inbox-search").value.toLowerCase().trim();
  const clips = ui.state.clipper.clips.filter((clip) =>
    (!$("inbox-kind-filter").value || clip.kind === $("inbox-kind-filter").value) &&
    (!search || (clip.streamer + " " + clip.filename).toLowerCase().includes(search))
  );
  $("inbox-count").textContent = String(clips.length);
  const signature = JSON.stringify(clips) + ui.selectedId;
  if (ui.signatures.inbox === signature) return;
  ui.signatures.inbox = signature;
  const items = clips.map((clip) => {
    const button = node("button", "inbox-item");
    button.type = "button";
    button.dataset.clipId = clip.id;
    button.setAttribute("aria-pressed", String(ui.selectedId === clip.id));
    button.disabled = Boolean(clip.error);
    button.append(node("span", "inbox-item-title", clip.streamer));
    const name = node("span", "inbox-item-name", clip.filename);
    name.title = clip.filename;
    button.append(name);
    const metadata = node("span", "inbox-item-meta");
    metadata.append(badge(clip.kind, clip.kind), node("span", "", seconds(clip.duration) + " · " + sizeLabel(clip.size)));
    button.append(metadata);
    return button;
  });
  if (!items.length) items.push(node("p", "empty-copy", search || $("inbox-kind-filter").value ? "No clips match these filters." : "Record a stream and save a clip to start editing."));
  $("clip-inbox").replaceChildren(...items);
}

for (const id of ["live-kind-filter", "live-streamer-filter"]) $(id).addEventListener("change", renderClips);
$("inbox-kind-filter").addEventListener("change", renderInbox);
$("inbox-search").addEventListener("input", renderInbox);
for (const id of ["clip-table-body", "clip-inbox"]) {
  $(id).addEventListener("click", (event) => {
    const button = event.target.closest("button[data-clip-id]");
    if (button) selectClip(button.dataset.clipId);
  });
}

async function selectClip(identifier) {
  video.pause();
  audio.pause();
  ui.selectedId = identifier;
  ui.selectedClip = ui.state.clipper.clips.find((clip) => clip.id === identifier);
  ui.analysis = null;
  ui.plan = null;
  ui.planRequest += 1;
  showError("", "editor-error");
  $("edit-fields").disabled = true;
  $("export-button").disabled = true;
  $("analyse-button").disabled = false;
  $("analyse-button").textContent = "Analyse clip";
  $("plan-details").hidden = true;
  $("transcript-section").hidden = true;
  $("preview-empty").hidden = true;
  $("selected-filename").textContent = ui.selectedClip.filename;
  $("clip-details").textContent = seconds(ui.selectedClip.duration) + " · " + sizeLabel(ui.selectedClip.size) + " · " + ui.selectedClip.width + " × " + ui.selectedClip.height;
  $("preview-resolution").textContent = ui.selectedClip.width + " × " + ui.selectedClip.height;
  $("editor-audio-delay").value = ui.state.clipper.settings.audio_delay;
  $("editor-delay-value").value = delayLabel($("editor-audio-delay").value);
  video.src = "/preview/" + encodeURIComponent(identifier);
  audio.src = video.src;
  setPreviewMode(ui.previewMode);
  setTab("editor");
  renderInbox();
  try {
    const result = await api("/api/analysis?id=" + encodeURIComponent(identifier));
    if (ui.selectedId === identifier && result.analysis) applyAnalysis(result.analysis);
  } catch (error) {
    showError(error.message, "editor-error");
  }
}

function editorOptions() {
  return {
    start: Number($("segment-start").value), duration: Number($("segment-duration").value),
    audio_delay: Number($("editor-audio-delay").value), hook: $("hook-text").value.trim(),
    motion: $("reaction-motion").checked,
  };
}

function applyAnalysis(analysis) {
  ui.analysis = analysis;
  $("edit-fields").disabled = false;
  $("hook-text").value = analysis.hook;
  $("segment-start").value = analysis.segment.start;
  $("segment-duration").value = analysis.segment.duration;
  $("segment-start").max = Math.max(0, ui.selectedClip.duration - 45);
  $("segment-duration").max = Math.min(60, ui.selectedClip.duration);
  $("analyse-button").textContent = "Analyse again";
  $("analysis-description").textContent = analysis.engine + " · " + analysis.words.length + " timed words" + (analysis.spike ? " · chat spike " + analysis.spike.ratio.toFixed(1) + "×" : "");
  $("transcript-language").textContent = (analysis.language || "").toUpperCase();
  $("transcript-words").replaceChildren(...analysis.words.map((word) => {
    const button = node("button", "transcript-word", word.text + " ");
    button.type = "button";
    button.dataset.second = String(word.start);
    button.title = word.start.toFixed(2) + "s";
    return button;
  }));
  $("transcript-section").hidden = false;
  refreshPlan();
}

$("transcript-words").addEventListener("click", (event) => {
  const button = event.target.closest("[data-second]");
  if (button) video.currentTime = Number(button.dataset.second);
});

async function refreshPlan() {
  if (!ui.analysis || !$("edit-form").checkValidity()) {
    $("export-button").disabled = true;
    return;
  }
  const request = ++ui.planRequest;
  try {
    const result = await api("/api/plan", {clip_id: ui.selectedId, options: editorOptions()});
    if (request !== ui.planRequest) return;
    ui.plan = result.plan;
    $("plan-json").textContent = JSON.stringify(result.plan, null, 2);
    $("plan-details").hidden = false;
    showError("", "editor-error");
    updateJobControls();
    drawPreview();
  } catch (error) {
    if (request === ui.planRequest) {
      $("export-button").disabled = true;
      showError(error.message, "editor-error");
    }
  }
}

for (const id of ["hook-text", "segment-start", "segment-duration", "editor-audio-delay", "reaction-motion"]) {
  $(id).addEventListener("input", () => {
    $("editor-delay-value").value = delayLabel($("editor-audio-delay").value);
    clearTimeout(planTimer);
    planTimer = setTimeout(refreshPlan, 180);
  });
}

$("analyse-button").addEventListener("click", async () => {
  if (!ui.selectedId) return;
  showError("", "editor-error");
  $("analyse-button").disabled = true;
  try {
    await api("/api/analyse", {clip_id: ui.selectedId, force: Boolean(ui.analysis)});
    await refreshState();
  } catch (error) {
    $("analyse-button").disabled = false;
    showError(error.message, "editor-error");
  }
});

$("edit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!ui.selectedId || !ui.plan) return;
  $("export-button").disabled = true;
  showError("", "editor-error");
  try {
    await api("/api/export", {clip_id: ui.selectedId, options: editorOptions()});
    await refreshState();
  } catch (error) {
    $("export-button").disabled = false;
    showError(error.message, "editor-error");
  }
});

function setPreviewMode(mode) {
  ui.previewMode = mode;
  $("source-mode").setAttribute("aria-pressed", String(mode === "source"));
  $("reel-mode").setAttribute("aria-pressed", String(mode === "reel"));
  video.hidden = !ui.selectedId || mode !== "source";
  reelCanvas.hidden = !ui.selectedId || mode !== "reel";
  $("custom-player").hidden = !ui.selectedId || mode !== "reel";
  video.muted = mode === "reel";
  if (mode === "source") audio.pause();
  if (mode === "reel" && ui.selectedClip) $("preview-resolution").textContent = "1080 × 1920";
  if (mode === "source" && ui.selectedClip) $("preview-resolution").textContent = ui.selectedClip.width + " × " + ui.selectedClip.height;
  syncAudio();
  drawPreview();
}

$("source-mode").addEventListener("click", () => setPreviewMode("source"));
$("reel-mode").addEventListener("click", () => setPreviewMode("reel"));
$("play-preview").addEventListener("click", () => {
  if (!video.paused) {
    video.pause();
    return;
  }
  if (ui.plan) {
    const segment = ui.plan.whatdaclip.segment;
    if (video.currentTime < segment.start || video.currentTime >= segment.start + segment.duration) video.currentTime = segment.start;
  }
  video.play().catch((error) => showError(error.message, "editor-error"));
});
$("playhead").addEventListener("input", () => { video.currentTime = Number($("playhead").value); });

function syncAudio() {
  if (ui.previewMode !== "reel" || video.paused || !ui.selectedClip?.has_audio) {
    audio.pause();
    return;
  }
  const correction = Number($("editor-audio-delay").value) - (ui.selectedClip.audio_delay_applied || 0);
  const desired = video.currentTime - correction;
  const start = ui.plan?.whatdaclip.segment.start || 0;
  if (desired < start || desired >= (audio.duration || Infinity)) {
    audio.pause();
    return;
  }
  if (Math.abs(audio.currentTime - desired) > 0.16) audio.currentTime = desired;
  if (audio.paused) audio.play().catch(() => {});
}

function drawText(text, x, y, fontSize, pop = 1) {
  reelContext.save();
  reelContext.font = "900 " + fontSize + "px " + (ui.plan?.whatdaclip.font || "Arial");
  reelContext.textAlign = "center";
  reelContext.textBaseline = "middle";
  reelContext.lineJoin = "round";
  reelContext.strokeStyle = "#000000";
  reelContext.lineWidth = 10;
  reelContext.fillStyle = "#ffffff";
  reelContext.translate(x, y);
  reelContext.scale(pop, pop);
  reelContext.strokeText(text, 0, 0, 880);
  reelContext.fillText(text, 0, 0, 880);
  reelContext.restore();
}

function wrappedText(text, limit) {
  const words = text.split(/\s+/);
  const lines = [];
  let line = "";
  for (const word of words) {
    if (line && (line + " " + word).length > limit) {
      lines.push(line);
      line = word;
    } else {
      line = line ? line + " " + word : word;
    }
  }
  if (line) lines.push(line);
  return lines;
}

function drawPreview() {
  if (ui.frameRequest) cancelAnimationFrame(ui.frameRequest);
  ui.frameRequest = null;
  if (!ui.selectedId || ui.tab !== "editor" || ui.previewMode !== "reel" || video.readyState < 2) return;
  const settings = ui.plan?.whatdaclip;
  const relative = video.currentTime - (settings?.segment.start || 0);
  if (settings && relative > settings.segment.duration && !video.paused) video.pause();
  const sourceWidth = video.videoWidth;
  const sourceHeight = video.videoHeight;
  reelContext.clearRect(0, 0, 1080, 1920);
  reelContext.fillStyle = "#152440";
  reelContext.fillRect(0, 0, 1080, 1920);
  const backgroundScale = Math.max(1080 / sourceWidth, 1920 / sourceHeight);
  reelContext.save();
  reelContext.filter = "blur(40px) brightness(0.65) saturate(0.7)";
  reelContext.drawImage(video, (1080 - sourceWidth * backgroundScale) / 2, (1920 - sourceHeight * backgroundScale) / 2, sourceWidth * backgroundScale, sourceHeight * backgroundScale);
  reelContext.restore();
  const baseWidth = settings?.base_width || Math.min(1080 / 1.15, 1000 * sourceWidth / sourceHeight / 1.15);
  let zoom = 1;
  if (settings?.motion && relative >= 0) {
    const punch = relative >= settings.reaction_start && relative <= settings.reaction_start + 3 ? 0.15 * Math.sin(Math.PI * (relative - settings.reaction_start) / 3) : 0;
    zoom = Math.min(1.15, 1 + 0.04 * relative / settings.segment.duration + punch);
  }
  const width = baseWidth * zoom;
  const height = width * sourceHeight / sourceWidth;
  reelContext.drawImage(video, (1080 - width) / 2, (1920 - height) / 2, width, height);
  if (settings && relative >= 0 && relative <= 3.5) {
    const lines = wrappedText(settings.hook, 20);
    const fontSize = Math.min(92, Math.max(30, 820 / Math.max(...lines.map((line) => line.length))));
    lines.forEach((line, index) => drawText(line, 540, 315 + (index - (lines.length - 1) / 2) * fontSize * 1.2, fontSize));
  }
  if (settings) {
    const group = settings.caption_groups.find((words) => words[0].start <= relative && words[words.length - 1].end + 0.18 >= relative);
    if (group) {
      const text = group.map((word) => word.text).join(" ");
      const lines = wrappedText(text, 16);
      const fontSize = Math.min(70, Math.max(28, 820 / Math.max(...lines.map((line) => line.length))));
      const active = group.find((word) => word.start <= relative && word.end >= relative);
      const pop = active ? 1 + 0.08 * Math.max(0, 1 - (relative - active.start) / 0.11) : 1;
      lines.forEach((line, index) => drawText(line, 540, 1540 + (index - (lines.length - 1) / 2) * fontSize * 1.2, fontSize, pop));
    }
  }
  syncAudio();
  if (!video.paused) ui.frameRequest = requestAnimationFrame(drawPreview);
}

video.addEventListener("loadedmetadata", () => { $("playhead").max = video.duration || 60; });
for (const event of ["loadeddata", "seeked"]) video.addEventListener(event, () => { syncAudio(); drawPreview(); });
video.addEventListener("timeupdate", () => {
  if (document.activeElement !== $("playhead")) $("playhead").value = video.currentTime;
  $("playhead-time").value = seconds(video.currentTime);
  syncAudio();
});
video.addEventListener("play", () => { $("play-preview").textContent = "Pause"; syncAudio(); drawPreview(); });
video.addEventListener("pause", () => { $("play-preview").textContent = "Play"; audio.pause(); drawPreview(); });
video.addEventListener("error", () => showError("The source preview could not load. Check that the clip is readable by ffmpeg.", "editor-error"));
audio.addEventListener("loadedmetadata", syncAudio);
document.fonts.ready.then(drawPreview);

function drawChat(history) {
  const canvas = $("chat-chart");
  const context = canvas.getContext("2d");
  const width = canvas.width;
  const height = canvas.height;
  context.clearRect(0, 0, width, height);
  context.strokeStyle = "#d2dcee";
  context.beginPath();
  context.moveTo(0, height - 22);
  context.lineTo(width, height - 22);
  context.stroke();
  context.font = "17px Barlow, Segoe UI, sans-serif";
  context.fillStyle = "#526788";
  if (!history.length) {
    context.fillText("Waiting for chat history", 0, 65);
    return;
  }
  const max = Math.max(50, ...history.map((window) => window.count));
  const barWidth = width / 30;
  const offset = 30 - history.length;
  history.forEach((window, index) => {
    const barHeight = window.count / max * (height - 44);
    context.fillStyle = window.strength === "strong" ? "#166348" : window.strength === "medium" ? "#a36b11" : "#527dce";
    context.fillRect((offset + index) * barWidth + 2, height - 22 - barHeight, barWidth - 4, Math.max(1, barHeight));
  });
  context.fillStyle = "#526788";
  context.fillText("−5 min", 0, height - 2);
  context.textAlign = "right";
  context.fillText("now", width, height - 2);
  context.textAlign = "left";
  canvas.setAttribute("aria-label", "Last five minutes of chat. Latest window " + history[history.length - 1].count + " messages. Maximum " + max + ".");
}

function renderExports() {
  const exports = ui.state.editor.exports;
  const signature = JSON.stringify(exports);
  if (ui.signatures.exports === signature) return;
  ui.signatures.exports = signature;
  const rows = exports.map((item) => {
    const row = node("div", "export-row");
    const details = node("div");
    details.append(node("p", "export-title", item.filename));
    details.append(node("p", "export-meta", seconds(item.duration) + " · " + sizeLabel(item.size) + " · " + item.width + " × " + item.height + " · " + item.fps + "fps"));
    const actions = node("div", "export-actions");
    const preview = node("a", "", "Open reel");
    preview.href = "/media/" + encodeURIComponent(item.id);
    preview.target = "_blank";
    preview.rel = "noopener";
    const download = node("a", "", "Save reel");
    download.href = preview.href;
    download.download = item.filename;
    const timeline = node("a", "", "JSON timeline");
    timeline.href = "/api/timeline?id=" + encodeURIComponent(item.id);
    timeline.download = item.filename.replace(/\.mp4$/, ".json");
    actions.append(preview, download, timeline);
    row.append(details, actions);
    return row;
  });
  if (!rows.length) rows.push(node("p", "empty-copy", "Finished reels and their JSON timelines appear here."));
  $("export-list").replaceChildren(...rows);
}

function updateJobControls() {
  if (!ui.state) return;
  const jobs = ui.state.editor.jobs.filter((job) => job.clip_id === ui.selectedId);
  const active = jobs.find((job) => job.status === "running") || jobs.find((job) => job.status === "queued");
  $("analyse-button").disabled = !ui.selectedId || Boolean(active);
  $("export-button").disabled = !ui.plan || Boolean(active) || !$("edit-form").checkValidity();
  $("job-progress").hidden = !active;
  if (active) {
    $("job-message").textContent = active.message;
    $("job-percent").textContent = active.status === "queued" ? "" : Math.round(active.progress) + "%";
    $("job-progress-bar").value = active.progress;
  }
  for (const job of jobs) {
    const key = job.id + ":" + job.status;
    if (ui.seenJobs.has(key)) continue;
    ui.seenJobs.add(key);
    if (job.status === "failed") showError(job.error, "editor-error");
    if (job.status === "done" && job.kind === "analyse") {
      const identifier = ui.selectedId;
      api("/api/analysis?id=" + encodeURIComponent(identifier)).then((result) => {
        if (ui.selectedId === identifier && result.analysis) applyAnalysis(result.analysis);
      }).catch((error) => showError(error.message, "editor-error"));
    }
    if (job.status === "done" && job.kind === "export") {
      $("analysis-description").textContent = "Reel saved · " + sizeLabel(job.result.size) + " · " + seconds(job.result.duration);
    }
  }
}

function renderState() {
  const state = ui.state.clipper;
  const labels = {idle: "Idle", resolving: "Resolving", recording: "Recording", reconnecting: "Reconnecting", stopped: "Stopped", stopping: "Stopping", error: "Needs attention"};
  $("recording-status").textContent = labels[state.status] || state.status;
  $("recording-status").className = "status-pill " + state.status;
  $("streamer-name").textContent = state.streamer || "Start a livestream";
  $("recording-detail").textContent = state.recording_file ? seconds(state.recording_seconds) + " recorded · " + sizeLabel(state.recording_size) + (state.restart_count ? " · restart " + state.restart_count + "/10" : "") : state.status === "resolving" ? "Resolving the stream with yt-dlp…" : "Recording status will appear here.";
  $("start-button").disabled = state.active;
  $("stop-button").disabled = !state.active;
  $("clip-button").disabled = !state.active || !state.streamer;
  showError(state.error, "recording-error");
  $("recording-note").hidden = !state.note;
  $("recording-note").textContent = state.note;
  if (state.url && !$("stream-url").value) $("stream-url").value = state.url;
  if (document.activeElement !== $("audio-delay")) {
    $("audio-delay").value = state.settings.audio_delay;
    $("audio-delay-value").value = delayLabel(state.settings.audio_delay);
  }
  if (document.activeElement !== $("landscape-mode")) $("landscape-mode").value = state.settings.landscape_mode;
  $("chat-count").textContent = state.chat_count;
  $("chat-status").textContent = state.chat_status;
  $("chat-status").className = "status-pill " + state.chat_status;
  $("baseline-status").textContent = !state.active && !state.chat_history.length ? "Five-minute baseline starts with recording." : state.warmup_remaining ? "Baseline warming up · " + state.warmup_remaining * 10 + "s remaining" : "Spikes require 50+ messages and 1.5× the median.";
  $("last-spike").textContent = state.last_spike ? "Last spike · " + state.last_spike.strength + " · " + state.last_spike.ratio.toFixed(1) + "× · " + timeLabel(state.last_spike.at) : "Last spike —";
  $("chat-error").hidden = !state.chat_error;
  $("chat-error").textContent = state.chat_error;
  drawChat(state.chat_history);
  const chatSignature = JSON.stringify(state.messages);
  if (ui.signatures.chat !== chatSignature) {
    ui.signatures.chat = chatSignature;
    const messages = state.messages.map((message) => {
      const row = node("p", "chat-message");
      row.append(node("strong", "", message.author), document.createTextNode(message.text));
      return row;
    });
    if (!messages.length) messages.push(node("p", "empty-copy", state.active ? "Waiting for live chat messages." : "Chat messages appear when the stream connects."));
    $("chat-messages").replaceChildren(...messages);
    $("chat-messages").scrollTop = $("chat-messages").scrollHeight;
  }
  const latest = state.moments.find((moment) => moment.id === ui.lastMomentId);
  if (latest) {
    $("moment-feedback").textContent = latest.cut_status === "done" ? "Clip saved. Open it from the table below." : latest.cut_status === "failed" ? latest.cut_note : latest.cut_status === "cutting" ? "Moment saved. Cutting the recorded window…" : "Moment saved. Waiting for the next 40s of video.";
  } else if (!state.active) {
    $("moment-feedback").textContent = "Start recording to save a moment.";
  }
  const pending = state.moments.filter((moment) => ["pending", "cutting", "failed"].includes(moment.cut_status));
  $("pending-moments").hidden = !pending.length;
  $("pending-moments").textContent = pending.slice(-3).map((moment) => moment.streamer + " · " + moment.kind + " · " + (moment.cut_status === "failed" ? moment.cut_note : moment.cut_status === "cutting" ? "Cutting" : "Waiting for recorded video")).join("\n");
  $("storage-location").textContent = "Video storage · " + state.data_dir;
  renderClips();
  renderExports();
  updateJobControls();
}

async function refreshState() {
  ui.state = await api("/api/state");
  renderState();
}

async function poll() {
  try {
    await refreshState();
    if ($("request-error").textContent.startsWith("Cannot reach")) showError("");
  } catch (error) {
    showError("Cannot reach the local app. Keep start.bat running. " + error.message);
  } finally {
    setTimeout(poll, 2000);
  }
}
poll();
