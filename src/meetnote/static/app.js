/* MeetNote Web GUI — talks to the exact same daemon API used by CLI & MCP */

const state = {
  config: null,
  providers: [],
  sttModels: null,
  devices: [],
  meetings: [],
  recording: { is_recording: false, is_paused: false, elapsed_seconds: 0 },
  detector: { state: "IDLE", provider: null, prompt_pending: false },
  recordingTimerHandle: null,
  selectedId: null,
  detail: null,
  activeTrack: "mixed",
};

const $ = (id) => document.getElementById(id);

function toast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.style.borderColor = isError ? "var(--danger)" : "var(--accent)";
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), 3500);
}

function fmtTime(sec) {
  const total = Math.max(0, Math.round(sec || 0));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function parseTimestampToSeconds(ts) {
  if (!ts) return 0;
  const clean = String(ts).replace(/[\[\]]/g, "").trim().split("-")[0].trim();
  const parts = clean.split(":").map((p) => parseFloat(p));
  if (parts.some((n) => Number.isNaN(n))) return 0;
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  return parts[0] || 0;
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail || JSON.stringify(body);
    } catch {}
    throw new Error(detail);
  }
  const ctype = res.headers.get("content-type") || "";
  return ctype.includes("application/json") ? res.json() : res.text();
}

function renderDetectorStatus(det) {
  state.detector = det || { state: "IDLE" };
  const badge = $("meetingDetectedBadge");
  const banner = $("meetingPromptBanner");
  const endBanner = $("meetingEndBanner");

  if (det && det.state === "IN_MEETING") {
    const prov = det.provider || "Meeting";
    const recText = state.recording.is_recording ? "Recording" : "Not recording";
    badge.textContent = `◉ ${prov} (${recText})`;
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  if (det && det.prompt_pending && !state.recording.is_recording) {
    const prov = det.provider || "Meeting";
    $("promptBannerTitle").textContent = "Are you in a meeting?";
    $("promptBannerBody").textContent = `${prov} detected. Start recording notes? (Your keybinding always takes priority.)`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  if (det && det.stop_prompt_pending && state.recording.is_recording) {
    const prov = det.last_provider || "Meeting";
    $("endBannerBody").textContent = `${prov} has ended, but MeetNote is still recording.`;
    endBanner.classList.remove("hidden");
  } else {
    endBanner.classList.add("hidden");
  }
}

async function respondToMeetingPrompt(action) {
  try {
    const det = await api("/api/detector/respond", {
      method: "POST",
      body: JSON.stringify({ action }),
    });
    renderDetectorStatus(det);
    if (action === "confirm") {
      toast("Recording started — press your keybinding anytime to stop");
    } else if (action === "confirm_stop") {
      toast("Recording stopped and saved");
    }
  } catch (err) {
    toast(err.message, true);
  }
}

/* ---------- Recording State ---------- */
function renderRecordingStatus(rec) {
  state.recording = rec;
  const btn = $("recToggleBtn");
  const pauseBtn = $("recPauseBtn");
  const markBtn = $("recMarkBtn");
  const ind = $("recIndicator");
  clearInterval(state.recordingTimerHandle);

  if (rec.is_recording) {
    btn.textContent = "■ Stop Recording";
    btn.classList.add("recording");
    ind.classList.remove("hidden");
    pauseBtn.classList.remove("hidden");
    markBtn.classList.remove("hidden");

    let elapsed = rec.elapsed_seconds || 0;
    if (rec.is_paused) {
      ind.classList.add("paused");
      pauseBtn.textContent = "▶ Resume";
      $("recTimer").textContent = `PAUSED ${fmtTime(elapsed)}`;
    } else {
      ind.classList.remove("paused");
      pauseBtn.textContent = "⏸ Pause";
      $("recTimer").textContent = fmtTime(elapsed);
      state.recordingTimerHandle = setInterval(() => {
        elapsed += 1;
        $("recTimer").textContent = fmtTime(elapsed);
      }, 1000);
    }
  } else {
    btn.textContent = "● Start Recording";
    btn.classList.remove("recording");
    ind.classList.add("hidden");
    ind.classList.remove("paused");
    pauseBtn.classList.add("hidden");
    markBtn.classList.add("hidden");
  }
}

async function togglePauseRecording() {
  const btn = $("recPauseBtn");
  btn.disabled = true;
  try {
    const rec = await api("/api/recording/toggle-pause", { method: "POST" });
    renderRecordingStatus(rec);
    toast(rec.is_paused ? `Recording paused at ${fmtTime(rec.elapsed_seconds)}` : "Recording resumed");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function addLiveBookmark() {
  const label = prompt("Bookmark label (optional — press Enter for quick mark):", "");
  if (label === null) return;
  try {
    const bm = await api("/api/recording/bookmark", {
      method: "POST",
      body: JSON.stringify({ label: label.trim() }),
    });
    const suffix = bm.label ? `: ${bm.label}` : "";
    toast(`★ Bookmark added [${fmtTime(bm.timestamp_seconds)}]${suffix}`);
  } catch (err) {
    toast(err.message, true);
  }
}

async function importAudioFile(file) {
  if (!file) return;
  const btn = $("importAudioBtn");
  btn.disabled = true;
  toast(`Importing "${file.name}"...`);
  try {
    const fd = new FormData();
    fd.append("file", file);
    const res = await fetch("/api/meetings/import", {
      method: "POST",
      body: fd,
    });
    if (!res.ok) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        detail = body.detail || JSON.stringify(body);
      } catch {}
      throw new Error(detail);
    }
    const meeting = await res.json();
    toast(`Imported: ${meeting.title}`);
    await loadMeetings();
    await selectMeeting(meeting.id);
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    $("importFileInput").value = "";
  }
}

async function toggleRecording() {
  const btn = $("recToggleBtn");
  btn.disabled = true;
  try {
    if (state.recording.is_recording) {
      const m = await api("/api/recording/stop", { method: "POST", body: JSON.stringify({}) });
      toast(`Saved recording: ${m.title}`);
      await loadMeetings();
      await selectMeeting(m.id);
    } else {
      const title = $("newTitleInput").value.trim() || null;
      const rec = await api("/api/recording/start", {
        method: "POST",
        body: JSON.stringify({ title }),
      });
      $("newTitleInput").value = "";
      renderRecordingStatus(rec);
      toast(`Recording started: ${rec.title}`);
      await loadMeetings();
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
}

/* ---------- Meetings List ---------- */
async function loadMeetings() {
  state.meetings = await api("/api/meetings?limit=100");
  renderMeetingsList();
}

function renderMeetingsList() {
  const container = $("meetingsList");
  if (!state.meetings.length) {
    container.innerHTML = `<div class="muted" style="padding:14px;font-size:12.5px">No meetings yet.</div>`;
    return;
  }
  container.innerHTML = state.meetings
    .map((m) => {
      const dateStr = new Date(m.created_at).toLocaleString([], {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      });
      return `
        <div class="meeting-item ${m.id === state.selectedId ? "active" : ""}" data-id="${esc(m.id)}">
          <div class="meeting-item-title">${esc(m.title)}</div>
          <div class="meeting-item-meta">
            <span>${esc(dateStr)} • ${fmtTime(m.duration_seconds)}</span>
            <span class="badge badge-${esc(m.status)}">${esc(m.status)}</span>
          </div>
        </div>
      `;
    })
    .join("");

  container.querySelectorAll(".meeting-item").forEach((el) => {
    el.addEventListener("click", () => selectMeeting(el.dataset.id));
  });
}

/* ---------- Meeting Detail ---------- */
async function selectMeeting(id) {
  state.selectedId = id;
  renderMeetingsList();
  try {
    state.detail = await api(`/api/meetings/${id}`);
    renderMeetingDetail();
  } catch (err) {
    toast(err.message, true);
  }
}

function loadAudioTrack(track) {
  state.activeTrack = track;
  document.querySelectorAll(".track-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.track === track);
  });
  if (!state.selectedId) return;
  const audio = $("audioPlayer");
  const cur = audio.currentTime || 0;
  audio.src = `/api/meetings/${state.selectedId}/audio/${track}?t=${Date.now()}`;
  audio.addEventListener(
    "loadedmetadata",
    () => {
      if (cur > 0 && cur < audio.duration) audio.currentTime = cur;
    },
    { once: true }
  );
}

function seekAudio(seconds) {
  const audio = $("audioPlayer");
  if (!audio.src) return;
  audio.currentTime = Math.max(0, seconds);
  audio.play().catch(() => {});
}

function renderMeetingDetail() {
  if (!state.detail) {
    $("emptyState").classList.remove("hidden");
    $("meetingView").classList.add("hidden");
    return;
  }
  $("emptyState").classList.add("hidden");
  $("meetingView").classList.remove("hidden");

  const { meeting, transcript, notes, progress } = state.detail;
  $("meetingTitleInput").value = meeting.title;
  const created = new Date(meeting.created_at).toLocaleString();
  $("meetingMeta").innerHTML = `
    <span class="badge badge-${esc(meeting.status)}">${esc(meeting.status)}</span>
    <span>ID: <code>${esc(meeting.id)}</code></span>
    <span>${esc(created)}</span>
    <span>Duration: <strong>${fmtTime(meeting.duration_seconds)}</strong></span>
    ${meeting.stt_provider ? `<span>STT: <code>${esc(meeting.stt_provider)}</code></span>` : ""}
    ${meeting.llm_provider ? `<span>Notes: <code>${esc(meeting.llm_provider)}</code></span>` : ""}
  `;

  loadAudioTrack(state.activeTrack);
  renderBookmarks(meeting);
  renderProgress(progress);
  renderNotes(meeting, transcript, notes);
  renderTranscript(transcript);
}

function renderBookmarks(meeting) {
  const list = $("bookmarksList");
  const bookmarks = [...(meeting.bookmarks || [])].sort(
    (a, b) => (a.timestamp_seconds || 0) - (b.timestamp_seconds || 0)
  );
  if (!bookmarks.length) {
    list.innerHTML = `<span class="muted" style="font-size:12px">No bookmarks yet</span>`;
    return;
  }
  list.innerHTML = bookmarks
    .map((bm) => {
      const ts = fmtTime(bm.timestamp_seconds);
      const lbl = bm.label ? esc(bm.label) : "Marked moment";
      return `
        <span class="bookmark-pill">
          <button class="bookmark-seek" data-seek="${bm.timestamp_seconds}" title="Jump to ${ts}">
            <span class="bookmark-ts">[${ts}]</span>
            <span>${lbl}</span>
          </button>
          <button class="bookmark-del" data-bm-id="${esc(bm.id)}" title="Delete bookmark">×</button>
        </span>
      `;
    })
    .join("");

  list.querySelectorAll(".bookmark-seek").forEach((btn) => {
    btn.addEventListener("click", () => seekAudio(parseFloat(btn.dataset.seek)));
  });
  list.querySelectorAll(".bookmark-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.selectedId) return;
      try {
        await api(`/api/meetings/${state.selectedId}/bookmarks/${btn.dataset.bmId}`, {
          method: "DELETE",
        });
        state.detail = await api(`/api/meetings/${state.selectedId}`);
        renderMeetingDetail();
        toast("Bookmark removed");
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

async function addMeetingBookmarkFromBar() {
  if (!state.selectedId) return;
  const input = $("bookmarkLabelInput");
  const label = input.value.trim();
  const audio = $("audioPlayer");
  const ts = Number.isFinite(audio.currentTime) ? audio.currentTime : 0;
  try {
    const bm = await api(`/api/meetings/${state.selectedId}/bookmarks`, {
      method: "POST",
      body: JSON.stringify({ label, timestamp_seconds: ts }),
    });
    input.value = "";
    state.detail = await api(`/api/meetings/${state.selectedId}`);
    renderBookmarks(state.detail.meeting);
    toast(`★ Bookmark added at ${fmtTime(bm.timestamp_seconds)}`);
  } catch (err) {
    toast(err.message, true);
  }
}

function renderProgress(prog) {
  const wrap = $("progressWrap");
  if (!prog || prog.stage === "idle" || prog.stage === "completed") {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  $("progressFill").style.width = `${Math.round((prog.progress || 0) * 100)}%`;
  $("progressText").textContent = prog.error ? `Failed: ${prog.error}` : prog.message || prog.stage;
}

function renderNotes(meeting, transcript, notes) {
  const panel = $("notesPanel");
  if (!notes) {
    const errBanner = meeting.error_message
      ? `<div class="card" style="border-color:var(--danger);margin-bottom:12px"><h3 style="color:#ff8585">Last processing error</h3><p><code>${esc(meeting.error_message)}</code></p></div>`
      : "";
    const hasTranscript = transcript && transcript.length > 0;
    if (hasTranscript) {
      panel.innerHTML = errBanner + `
        <div class="mcp-callout">
          <h4>Timestamped transcript is ready (${transcript.length} segments) — ready for your LLM Agent or local LLM</h4>
          <p>Ask any MCP-connected agent (Claude Code, Cursor, Antigravity, Gemini CLI):</p>
          <pre class="code-block">Use MeetNote MCP to analyze meeting ${esc(meeting.id)}, extract exact timestamped decisions and action items, and save the notes back with save_notes.</pre>
          <p class="muted" style="margin-top:8px">Or pick an LLM provider above (Ollama / OpenAI-compatible / Anthropic) and click <strong>Process Meeting</strong>.</p>
        </div>
      `;
    } else {
      panel.innerHTML = errBanner + `
        <div class="card">
          <h3>Not processed yet</h3>
          <p>Click <strong>Transcribe Only (MCP)</strong> to generate the exact timestamped transcript locally, or <strong>Process Meeting</strong> to transcribe and extract notes automatically.</p>
        </div>
      `;
    }
    return;
  }

  let html = "";
  if (notes.overview) {
    html += `
      <div class="notes-section">
        <h3>Overview</h3>
        <div class="overview-box">${esc(notes.overview)}</div>
      </div>
    `;
  }

  if (notes.decisions && notes.decisions.length) {
    html += `<div class="notes-section"><h3>Decisions Made (${notes.decisions.length})</h3>`;
    for (const d of notes.decisions) {
      const who = d.decided_by?.length ? `<span class="muted"> — ${esc(d.decided_by.join(", "))}</span>` : "";
      html += `
        <div class="decision-card">
          <div style="display:flex;gap:10px;align-items:flex-start">
            <button class="ts-pill" data-seek="${parseTimestampToSeconds(d.timestamp)}">${esc(d.timestamp)}</button>
            <div>
              <strong>${esc(d.decision)}</strong>${who}
              ${d.rationale ? `<div class="muted" style="margin-top:4px">${esc(d.rationale)}</div>` : ""}
            </div>
          </div>
        </div>
      `;
    }
    html += `</div>`;
  }

  if (notes.action_items && notes.action_items.length) {
    html += `<div class="notes-section"><h3>Action Items (${notes.action_items.length})</h3>`;
    for (const a of notes.action_items) {
      html += `
        <div class="action-card">
          <div style="display:flex;gap:10px;align-items:flex-start">
            <button class="ts-pill" data-seek="${parseTimestampToSeconds(a.timestamp)}">${esc(a.timestamp)}</button>
            <div>
              <strong>${esc(a.task)}</strong>
              <div class="muted" style="margin-top:4px">
                Owner: <strong>${esc(a.owner)}</strong>
                ${a.deadline ? ` • Due: <strong>${esc(a.deadline)}</strong>` : ""}
              </div>
            </div>
          </div>
        </div>
      `;
    }
    html += `</div>`;
  }

  if (notes.topics && notes.topics.length) {
    html += `<div class="notes-section"><h3>Detailed Timestamped Breakdown</h3>`;
    for (const t of notes.topics) {
      const range = `${t.start_time} - ${t.end_time}`;
      html += `
        <div class="topic-card">
          <div class="topic-head">
            <span class="topic-title">${esc(t.title)}</span>
            <button class="ts-pill" data-seek="${parseTimestampToSeconds(t.start_time)}">${esc(range)}</button>
          </div>
          ${t.summary ? `<div class="topic-summary">${esc(t.summary)}</div>` : ""}
          ${
            t.key_points?.length
              ? `<ul class="topic-points">${t.key_points.map((p) => `<li>${esc(p)}</li>`).join("")}</ul>`
              : ""
          }
        </div>
      `;
    }
    html += `</div>`;
  }

  if (notes.open_questions && notes.open_questions.length) {
    html += `<div class="notes-section"><h3>Open Questions & Risks (${notes.open_questions.length})</h3>`;
    for (const q of notes.open_questions) {
      html += `
        <div class="question-card">
          <div style="display:flex;gap:10px;align-items:flex-start">
            <button class="ts-pill" data-seek="${parseTimestampToSeconds(q.timestamp)}">${esc(q.timestamp)}</button>
            <div>
              <strong>${esc(q.question)}</strong>
              ${q.context ? `<div class="muted" style="margin-top:4px">${esc(q.context)}</div>` : ""}
            </div>
          </div>
        </div>
      `;
    }
    html += `</div>`;
  }

  if (notes.raw_markdown) {
    html += `
      <div class="notes-section">
        <h3>${html ? "Additional Agent Notes" : "Agent Notes"}</h3>
        <div class="raw-md">${esc(notes.raw_markdown)}</div>
      </div>
    `;
  }

  panel.innerHTML = html;
  panel.querySelectorAll("[data-seek]").forEach((btn) => {
    btn.addEventListener("click", () => seekAudio(parseFloat(btn.dataset.seek)));
  });
}

function renderTranscript(segments) {
  $("segCountBadge").textContent = String(segments.length);
  const spkSelect = $("speakerFilterSelect");
  const prevSpk = spkSelect.value;
  const speakers = [...new Set(segments.map((s) => s.speaker))];
  spkSelect.innerHTML = `<option value="">All speakers (${speakers.length})</option>` +
    speakers.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
  spkSelect.value = speakers.includes(prevSpk) ? prevSpk : "";

  const filterText = $("transcriptFilterInput").value.trim().toLowerCase();
  const filterSpk = spkSelect.value;

  const filtered = segments.filter((s) => {
    if (filterSpk && s.speaker !== filterSpk) return false;
    if (filterText && !s.text.toLowerCase().includes(filterText) && !s.speaker.toLowerCase().includes(filterText)) {
      return false;
    }
    return true;
  });

  const list = $("transcriptList");
  if (!filtered.length) {
    list.innerHTML = `<div class="muted">No transcript segments yet.</div>`;
    return;
  }

  list.innerHTML = filtered
    .map((s) => {
      const cls = s.track === "mic" ? "speaker-me" : "speaker-remote";
      return `
        <div class="seg-row" data-start="${s.start}" data-end="${s.end}">
          <button class="ts-pill" data-seek="${s.start}">${fmtTime(s.start)}</button>
          <button class="speaker-badge ${cls}" data-speaker="${esc(s.speaker)}" title="Click to rename speaker">${esc(s.speaker)}</button>
          <div class="seg-text">${esc(s.text)}</div>
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-seek]").forEach((btn) => {
    btn.addEventListener("click", () => seekAudio(parseFloat(btn.dataset.seek)));
  });
  list.querySelectorAll("[data-speaker]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const oldLabel = btn.dataset.speaker;
      const newLabel = prompt(`Rename speaker "${oldLabel}" across this meeting to:`, oldLabel);
      if (!newLabel || newLabel.trim() === oldLabel) return;
      try {
        state.detail = await api(`/api/meetings/${state.selectedId}/speakers/rename`, {
          method: "POST",
          body: JSON.stringify({ old_label: oldLabel, new_label: newLabel.trim() }),
        });
        renderMeetingDetail();
        toast(`Renamed "${oldLabel}" → "${newLabel.trim()}"`);
      } catch (err) {
        toast(err.message, true);
      }
    });
  });
}

/* ---------- Providers & Settings ---------- */
async function loadProvidersAndConfig() {
  const [cfg, providers, devices, sttModels] = await Promise.all([
    api("/api/config"),
    api("/api/providers"),
    api("/api/devices"),
    api("/api/stt/models").catch(() => null),
  ]);
  state.config = cfg;
  state.providers = providers;
  state.devices = devices;
  state.sttModels = sttModels;

  const fillSelect = (el, kind, selected) => {
    el.innerHTML = providers
      .filter((p) => p.kind === kind)
      .map((p) => `<option value="${esc(p.name)}" ${p.name === selected ? "selected" : ""}>${esc(p.name)}${p.available ? "" : " (setup needed)"}</option>`)
      .join("");
  };
  fillSelect($("runSttSelect"), "stt", cfg.stt.provider);
  fillSelect($("runDiarSelect"), "diarization", cfg.diarization.provider);
  fillSelect($("runLlmSelect"), "llm", cfg.llm.provider);
  renderSttModelControls();
}

function renderSttModelControls() {
  const cfg = state.config;
  if (!cfg) return;
  const modelSel = $("runSttModelSelect");
  const langSel = $("runLangSelect");
  if (!modelSel || !langSel) return;

  const presets = state.sttModels?.models || [
    { id: cfg.stt.model, label: cfg.stt.model, cached: false, active: true },
  ];
  modelSel.innerHTML = presets
    .map((m) => {
      const tag = m.cached ? " ✓" : "";
      const multi = m.multilingual ? " (Multi)" : " (EN)";
      return `<option value="${esc(m.id)}" ${m.id === cfg.stt.model ? "selected" : ""}>${esc(m.id)}${multi}${tag}</option>`;
    })
    .join("");

  const curLang = cfg.stt.language || "";
  const langOpts = [
    { value: "", label: "Auto (Hinglish/Any)" },
    { value: "hi", label: "Hindi (hi)" },
    { value: "en", label: "English (en)" },
  ];
  if (curLang && !langOpts.some((o) => o.value === curLang)) {
    langOpts.push({ value: curLang, label: curLang });
  }
  langSel.innerHTML = langOpts
    .map((o) => `<option value="${esc(o.value)}" ${o.value === curLang ? "selected" : ""}>${esc(o.label)}</option>`)
    .join("");
}

async function onConsoleModelChange() {
  const model = $("runSttModelSelect").value;
  try {
    const info = await api("/api/stt/model", {
      method: "PUT",
      body: JSON.stringify({ model }),
    });
    state.sttModels = info;
    state.config = await api("/api/config");
    renderSttModelControls();
    const langDisp = info.active_language || "auto";
    toast(`STT model → ${info.active_model} (${langDisp})`);
  } catch (err) {
    toast(err.message, true);
  }
}

async function onConsoleLangChange() {
  const model = $("runSttModelSelect").value || state.config?.stt?.model || "large-v3-turbo";
  const langVal = $("runLangSelect").value;
  try {
    const info = await api("/api/stt/model", {
      method: "PUT",
      body: JSON.stringify({ model, language: langVal || "auto" }),
    });
    state.sttModels = info;
    state.config = await api("/api/config");
    renderSttModelControls();
    const langDisp = info.active_language || "auto";
    toast(`STT language → ${langDisp}`);
  } catch (err) {
    toast(err.message, true);
  }
}

function openSettingsModal() {
  const cfg = state.config;
  if (!cfg) return;
  const micOpts = [
    `<option value="default" ${cfg.audio.mic_device === "default" ? "selected" : ""}>Auto (Default Microphone)</option>`,
    `<option value="none" ${cfg.audio.mic_device === "none" ? "selected" : ""}>Disabled</option>`,
    ...state.devices
      .filter((d) => d.kind === "source")
      .map((d) => `<option value="${esc(d.name)}" ${cfg.audio.mic_device === d.name ? "selected" : ""}>${esc(d.description)}</option>`),
  ].join("");

  const sysOpts = [
    `<option value="default" ${cfg.audio.system_device === "default" ? "selected" : ""}>Auto (Default Speaker Monitor)</option>`,
    `<option value="none" ${cfg.audio.system_device === "none" ? "selected" : ""}>Disabled</option>`,
    ...state.devices
      .filter((d) => d.kind === "monitor")
      .map((d) => `<option value="${esc(d.name)}" ${cfg.audio.system_device === d.name ? "selected" : ""}>${esc(d.description)}</option>`),
  ].join("");

  const sttOpts = state.providers
    .filter((p) => p.kind === "stt")
    .map((p) => `<option value="${esc(p.name)}" ${cfg.stt.provider === p.name ? "selected" : ""}>${esc(p.name)} — ${p.available ? "ready" : esc(p.reason || "unavailable")}</option>`)
    .join("");
  const diarOpts = state.providers
    .filter((p) => p.kind === "diarization")
    .map((p) => `<option value="${esc(p.name)}" ${cfg.diarization.provider === p.name ? "selected" : ""}>${esc(p.name)} — ${p.available ? "ready" : esc(p.reason || "unavailable")}</option>`)
    .join("");
  const llmOpts = state.providers
    .filter((p) => p.kind === "llm")
    .map((p) => `<option value="${esc(p.name)}" ${cfg.llm.provider === p.name ? "selected" : ""}>${esc(p.name)} — ${p.available ? "ready" : esc(p.reason || "unavailable")}</option>`)
    .join("");

  $("settingsBody").innerHTML = `
    <h3>Audio Capture (PipeWire / PulseAudio)</h3>
    <div class="form-grid">
      <div class="form-field"><label>Microphone Source</label><select id="cfgMic">${micOpts}</select></div>
      <div class="form-field"><label>System Speaker Output</label><select id="cfgSys">${sysOpts}</select></div>
      <div class="form-field"><label>Your Speaker Label</label><input id="cfgUserLabel" value="${esc(cfg.audio.user_speaker_label)}" /></div>
      <div class="form-field"><label>Remote Speaker Label</label><input id="cfgRemoteLabel" value="${esc(cfg.audio.remote_speaker_label)}" /></div>
    </div>
    <label class="form-check"><input type="checkbox" id="cfgBleedDedup" ${cfg.audio.bleed_dedup ? "checked" : ""} /> Suppress speaker-to-mic echo bleed during merge</label>
    <label class="form-check"><input type="checkbox" id="cfgNotify" ${cfg.audio.notify ? "checked" : ""} /> Desktop notifications (notify-send)</label>
    <label class="form-check"><input type="checkbox" id="cfgAutoProc" ${cfg.processing.auto_process_on_stop ? "checked" : ""} /> Auto-process immediately when stopping recording</label>

    <h3>Speech-to-Text (STT)</h3>
    <datalist id="sttModelDatalist">
      ${(state.sttModels?.models || []).map((m) => `<option value="${esc(m.id)}">${esc(m.label)}</option>`).join("")}
    </datalist>
    <datalist id="sttLangDatalist">
      <option value="">Auto-detect (English / Hindi / Hinglish)</option>
      <option value="hi">Hindi (hi)</option>
      <option value="en">English (en)</option>
    </datalist>
    <div class="form-grid">
      <div class="form-field full"><label>STT Provider</label><select id="cfgSttProvider">${sttOpts}</select></div>
      <div class="form-field"><label>STT Model (e.g. large-v3-turbo, small, base.en)</label><input id="cfgSttModel" list="sttModelDatalist" value="${esc(cfg.stt.model)}" /></div>
      <div class="form-field"><label>Language (blank = auto / Hinglish, hi, en)</label><input id="cfgSttLang" list="sttLangDatalist" value="${esc(cfg.stt.language || "")}" /></div>
      <div class="form-field"><label>STT API Base URL (OpenAI / Groq / Local)</label><input id="cfgSttBase" value="${esc(cfg.stt.api_base_url)}" /></div>
      <div class="form-field"><label>STT API Key (or leave blank to use env var)</label><input id="cfgSttKey" type="password" value="${esc(cfg.stt.api_key)}" /></div>
    </div>

    <h3>Remote Speaker Diarization</h3>
    <div class="form-grid">
      <div class="form-field full"><label>Diarization Provider</label><select id="cfgDiarProvider">${diarOpts}</select></div>
    </div>

    <h3>Note Extraction (LLM — set to <code>none</code> to use any MCP Agent instead)</h3>
    <div class="form-grid">
      <div class="form-field full"><label>LLM Provider</label><select id="cfgLlmProvider">${llmOpts}</select></div>
      <div class="form-field"><label>LLM Model (e.g. qwen2.5:3b, gpt-4o-mini, gemini-2.5-flash)</label><input id="cfgLlmModel" value="${esc(cfg.llm.model)}" /></div>
      <div class="form-field"><label>Ollama Base URL</label><input id="cfgOllamaUrl" value="${esc(cfg.llm.ollama_base_url)}" /></div>
      <div class="form-field"><label>OpenAI-Compatible Base URL</label><input id="cfgLlmBase" value="${esc(cfg.llm.api_base_url)}" /></div>
      <div class="form-field"><label>OpenAI-Compatible API Key</label><input id="cfgLlmKey" type="password" value="${esc(cfg.llm.api_key)}" /></div>
    </div>

    <h3>Automatic Meeting Detector (100% Local, Keybindings Always Win)</h3>
    <div class="form-grid">
      <div class="form-field">
        <label>When Meeting Starts (IDLE → IN_MEETING)</label>
        <select id="cfgDetMode">
          <option value="prompt" ${cfg.detector?.mode === "prompt" ? "selected" : ""}>Popup confirmation ("Are you in a meeting?")</option>
          <option value="passive" ${cfg.detector?.mode === "passive" ? "selected" : ""}>Passive status badge only (no popup)</option>
          <option value="auto_record" ${cfg.detector?.mode === "auto_record" ? "selected" : ""}>Auto-record immediately</option>
          <option value="off" ${cfg.detector?.mode === "off" ? "selected" : ""}>Off</option>
        </select>
      </div>
      <div class="form-field">
        <label>When Meeting Ends (IN_MEETING → IDLE)</label>
        <select id="cfgDetEndMode">
          <option value="auto_stop" ${(cfg.detector?.on_meeting_end ?? "auto_stop") === "auto_stop" ? "selected" : ""}>Auto-stop detector recordings (prompt for manual)</option>
          <option value="prompt" ${cfg.detector?.on_meeting_end === "prompt" ? "selected" : ""}>Always prompt ("Meeting ended — stop recording?")</option>
          <option value="notify" ${cfg.detector?.on_meeting_end === "notify" ? "selected" : ""}>Reminder notification only</option>
          <option value="ignore" ${cfg.detector?.on_meeting_end === "ignore" ? "selected" : ""}>Do nothing</option>
        </select>
      </div>
      <div class="form-field"><label>Poll Interval (seconds)</label><input id="cfgDetPoll" type="number" step="0.5" min="1" value="${esc(cfg.detector?.poll_interval_seconds ?? 2.5)}" /></div>
    </div>
    <label class="form-check"><input type="checkbox" id="cfgDetEnabled" ${cfg.detector?.enabled !== false ? "checked" : ""} /> Enable deterministic meeting detector (Google Meet, Teams, Zoom, Slack, Discord)</label>
    <label class="form-check"><input type="checkbox" id="cfgDetFallback" ${cfg.detector?.enable_media_fallback !== false ? "checked" : ""} /> Enable full-duplex fallback for unlisted meeting platforms</label>
  `;
  $("settingsModal").classList.remove("hidden");
}

async function saveSettings() {
  const cfg = structuredClone(state.config);
  cfg.audio.mic_device = $("cfgMic").value;
  cfg.audio.system_device = $("cfgSys").value;
  cfg.audio.user_speaker_label = $("cfgUserLabel").value.trim() || "Me";
  cfg.audio.remote_speaker_label = $("cfgRemoteLabel").value.trim() || "Remote";
  cfg.audio.bleed_dedup = $("cfgBleedDedup").checked;
  cfg.audio.notify = $("cfgNotify").checked;
  cfg.processing.auto_process_on_stop = $("cfgAutoProc").checked;

  cfg.stt.provider = $("cfgSttProvider").value;
  cfg.stt.model = $("cfgSttModel").value.trim() || "base.en";
  cfg.stt.language = $("cfgSttLang").value.trim() || null;
  cfg.stt.api_base_url = $("cfgSttBase").value.trim();
  cfg.stt.api_key = $("cfgSttKey").value.trim();

  cfg.diarization.provider = $("cfgDiarProvider").value;

  cfg.llm.provider = $("cfgLlmProvider").value;
  cfg.llm.model = $("cfgLlmModel").value.trim();
  cfg.llm.ollama_base_url = $("cfgOllamaUrl").value.trim();
  cfg.llm.api_base_url = $("cfgLlmBase").value.trim();
  cfg.llm.api_key = $("cfgLlmKey").value.trim();

  cfg.detector = cfg.detector || {};
  cfg.detector.enabled = $("cfgDetEnabled").checked;
  cfg.detector.mode = $("cfgDetMode").value;
  cfg.detector.on_meeting_end = $("cfgDetEndMode").value;
  cfg.detector.auto_stop_on_meeting_end = cfg.detector.on_meeting_end === "auto_stop";
  cfg.detector.poll_interval_seconds = parseFloat($("cfgDetPoll").value) || 2.5;
  cfg.detector.enable_media_fallback = $("cfgDetFallback").checked;

  try {
    await api("/api/config", { method: "PUT", body: JSON.stringify(cfg) });
    await loadProvidersAndConfig();
    $("settingsModal").classList.add("hidden");
    toast("Configuration saved");
  } catch (err) {
    toast(err.message, true);
  }
}

/* ---------- Processing ---------- */
async function triggerProcess(skipLlm) {
  if (!state.selectedId) return;
  const payload = {
    stt_provider: $("runSttSelect").value,
    stt_model: $("runSttModelSelect")?.value || undefined,
    language: $("runLangSelect") ? $("runLangSelect").value : undefined,
    diarization_provider: $("runDiarSelect").value,
    llm_provider: skipLlm ? "none" : $("runLlmSelect").value,
    skip_llm: skipLlm,
  };
  try {
    const prog = await api(`/api/meetings/${state.selectedId}/process`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    renderProgress(prog);
    toast(skipLlm ? "Transcription started..." : "Processing started...");
  } catch (err) {
    toast(err.message, true);
  }
}

/* ---------- Search ---------- */
let searchTimer = null;
function setupSearch() {
  $("globalSearchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    const q = e.target.value.trim();
    const panel = $("searchResultsPanel");
    if (!q) {
      panel.classList.add("hidden");
      return;
    }
    searchTimer = setTimeout(async () => {
      try {
        const hits = await api(`/api/search?q=${encodeURIComponent(q)}&limit=20`);
        if (!hits.length) {
          panel.innerHTML = `<div class="muted" style="padding:8px;font-size:12px">No matches for "${esc(q)}"</div>`;
        } else {
          panel.innerHTML = hits
            .map(
              (h) => `
              <div class="search-hit" data-id="${esc(h.meeting_id)}" data-ts="${esc(h.timestamp || "")}">
                <div class="search-hit-title">${esc(h.meeting_title)} ${h.timestamp ? `[${esc(h.timestamp)}]` : ""}</div>
                <div class="search-hit-snippet">${h.speaker ? `<strong>${esc(h.speaker)}:</strong> ` : ""}${esc(h.snippet)}</div>
              </div>`
            )
            .join("");
          panel.querySelectorAll(".search-hit").forEach((el) => {
            el.addEventListener("click", async () => {
              await selectMeeting(el.dataset.id);
              if (el.dataset.ts) seekAudio(parseTimestampToSeconds(el.dataset.ts));
            });
          });
        }
        panel.classList.remove("hidden");
      } catch {}
    }, 220);
  });
}

/* ---------- Live SSE Sync (CLI <-> GUI <-> MCP) ---------- */
function connectEvents() {
  const es = new EventSource("/api/events");
  es.addEventListener("recording_status", (e) => {
    renderRecordingStatus(JSON.parse(e.data));
    renderDetectorStatus(state.detector);
  });
  es.addEventListener("detector_status", (e) => {
    renderDetectorStatus(JSON.parse(e.data));
  });
  es.addEventListener("meeting_prompt", (e) => {
    const data = JSON.parse(e.data);
    renderDetectorStatus({ ...state.detector, state: "IN_MEETING", provider: data.provider, prompt_pending: true });
  });
  es.addEventListener("meeting_end_prompt", (e) => {
    const data = JSON.parse(e.data);
    renderDetectorStatus({ ...state.detector, state: "IDLE", last_provider: data.provider, stop_prompt_pending: true });
  });
  es.addEventListener("meeting_ended", (e) => {
    const data = JSON.parse(e.data);
    if (data.action === "auto_stopped") {
      toast(`${data.provider} ended — recording saved automatically`);
    }
  });
  es.addEventListener("bookmark_added", async (e) => {
    const { meeting_id, bookmark } = JSON.parse(e.data);
    if (meeting_id === state.selectedId) {
      state.detail = await api(`/api/meetings/${meeting_id}`);
      renderBookmarks(state.detail.meeting);
    }
    if (bookmark) {
      const lbl = bookmark.label ? `: ${bookmark.label}` : "";
      toast(`★ Bookmarked [${fmtTime(bookmark.timestamp_seconds)}]${lbl}`);
    }
  });
  es.addEventListener("meeting_updated", async (e) => {
    const m = JSON.parse(e.data);
    await loadMeetings();
    if (m.id === state.selectedId) {
      state.detail = await api(`/api/meetings/${m.id}`);
      renderMeetingDetail();
    }
  });
  es.addEventListener("notes_updated", async (e) => {
    const { meeting_id } = JSON.parse(e.data);
    await loadMeetings();
    if (meeting_id === state.selectedId) {
      state.detail = await api(`/api/meetings/${meeting_id}`);
      renderMeetingDetail();
      toast("Notes updated (synced live)");
    }
  });
  es.addEventListener("processing_progress", (e) => {
    const prog = JSON.parse(e.data);
    if (prog.meeting_id === state.selectedId) {
      renderProgress(prog);
      if (prog.stage === "completed") {
        selectMeeting(prog.meeting_id);
      }
    }
  });
  es.addEventListener("config_updated", async () => {
    await loadProvidersAndConfig();
  });
  es.addEventListener("meeting_deleted", async (e) => {
    const { meeting_id } = JSON.parse(e.data);
    if (meeting_id === state.selectedId) {
      state.selectedId = null;
      state.detail = null;
      renderMeetingDetail();
    }
    await loadMeetings();
  });
}

/* ---------- Wire UI Events ---------- */
function initEvents() {
  $("recToggleBtn").addEventListener("click", toggleRecording);
  $("recPauseBtn").addEventListener("click", togglePauseRecording);
  $("recMarkBtn").addEventListener("click", addLiveBookmark);
  $("importAudioBtn").addEventListener("click", () => $("importFileInput").click());
  $("importFileInput").addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) importAudioFile(file);
  });
  $("addBookmarkBtn").addEventListener("click", addMeetingBookmarkFromBar);
  $("bookmarkLabelInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") addMeetingBookmarkFromBar();
  });
  $("promptConfirmBtn").addEventListener("click", () => respondToMeetingPrompt("confirm"));
  $("promptDismissBtn").addEventListener("click", () => respondToMeetingPrompt("dismiss"));
  $("endStopBtn").addEventListener("click", () => respondToMeetingPrompt("confirm_stop"));
  $("endKeepBtn").addEventListener("click", () => respondToMeetingPrompt("keep"));
  $("refreshBtn").addEventListener("click", loadMeetings);
  $("settingsBtn").addEventListener("click", openSettingsModal);
  $("saveSettingsBtn").addEventListener("click", saveSettings);
  $("runSttModelSelect").addEventListener("change", onConsoleModelChange);
  $("runLangSelect").addEventListener("change", onConsoleLangChange);
  $("transcribeOnlyBtn").addEventListener("click", () => triggerProcess(true));
  $("processFullBtn").addEventListener("click", () => triggerProcess(false));

  $("mcpHelpBtn").addEventListener("click", () => {
    const origin = window.location.origin;
    $("mcpConfigSnippet").textContent = JSON.stringify(
      {
        mcpServers: {
          meetnote: {
            command: "meetnote",
            args: ["mcp"],
          },
        },
      },
      null,
      2
    );
    $("mcpHttpSnippet").textContent = `${origin}/mcp`;
    $("mcpModal").classList.remove("hidden");
  });

  document.querySelectorAll(".close-modal").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
  });

  document.querySelectorAll(".track-btn").forEach((btn) => {
    btn.addEventListener("click", () => loadAudioTrack(btn.dataset.track));
  });

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(`${btn.dataset.tab}Panel`).classList.add("active");
    });
  });

  $("meetingTitleInput").addEventListener("change", async (e) => {
    if (!state.selectedId) return;
    const title = e.target.value.trim();
    if (!title) return;
    await api(`/api/meetings/${state.selectedId}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
    toast("Title updated");
    await loadMeetings();
  });

  $("exportMdBtn").addEventListener("click", () => {
    if (state.selectedId) window.open(`/api/meetings/${state.selectedId}/export?fmt=md`, "_blank");
  });
  $("exportSrtBtn").addEventListener("click", () => {
    if (state.selectedId) window.open(`/api/meetings/${state.selectedId}/export?fmt=srt`, "_blank");
  });
  $("deleteMeetingBtn").addEventListener("click", async () => {
    if (!state.selectedId || !confirm("Delete this meeting and its audio files?")) return;
    try {
      await api(`/api/meetings/${state.selectedId}`, { method: "DELETE" });
      toast("Meeting deleted");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("transcriptFilterInput").addEventListener("input", () => {
    if (state.detail) renderTranscript(state.detail.transcript);
  });
  $("speakerFilterSelect").addEventListener("change", () => {
    if (state.detail) renderTranscript(state.detail.transcript);
  });

  // Highlight active transcript line as audio plays
  $("audioPlayer").addEventListener("timeupdate", () => {
    const t = $("audioPlayer").currentTime;
    document.querySelectorAll(".seg-row").forEach((row) => {
      const s = parseFloat(row.dataset.start);
      const e = parseFloat(row.dataset.end);
      row.classList.toggle("playing", t >= s && t <= e + 0.25);
    });
  });

  setupSearch();
}

async function boot() {
  initEvents();
  await loadProvidersAndConfig();
  await loadMeetings();
  const [rec, det] = await Promise.all([
    api("/api/recording/status"),
    api("/api/detector/status"),
  ]);
  renderRecordingStatus(rec);
  renderDetectorStatus(det);
  connectEvents();
}

boot().catch((err) => toast(err.message, true));
