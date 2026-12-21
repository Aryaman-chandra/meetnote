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
  transcriptView: "linear",
  selectedSpeaker: "",
  timelineZoom: 1,
  timelineCollapsed: false,
  timelineTotalDur: 0,
  recordSkipMic: localStorage.getItem("meetnote_rec_skip_mic") === "1",
  processSkipMic: localStorage.getItem("meetnote_proc_skip_mic") === "1",
};

const SPEAKER_PALETTE = [
  { fg: "#7eb0ff", bg: "rgba(91, 155, 255, 0.16)", border: "rgba(91, 155, 255, 0.45)", solid: "#5b9bff" },
  { fg: "#5ce6a2", bg: "rgba(61, 214, 140, 0.16)", border: "rgba(61, 214, 140, 0.45)", solid: "#3dd68c" },
  { fg: "#ffc35c", bg: "rgba(245, 166, 35, 0.16)", border: "rgba(245, 166, 35, 0.45)", solid: "#f5a623" },
  { fg: "#cca6ff", bg: "rgba(183, 132, 255, 0.16)", border: "rgba(183, 132, 255, 0.45)", solid: "#b784ff" },
  { fg: "#ff8da6", bg: "rgba(255, 107, 139, 0.16)", border: "rgba(255, 107, 139, 0.45)", solid: "#ff6b8b" },
  { fg: "#63e6f2", bg: "rgba(56, 217, 232, 0.16)", border: "rgba(56, 217, 232, 0.45)", solid: "#38d9e8" },
  { fg: "#bdf060", bg: "rgba(163, 230, 53, 0.16)", border: "rgba(163, 230, 53, 0.45)", solid: "#a3e635" },
  { fg: "#ffad70", bg: "rgba(251, 146, 60, 0.16)", border: "rgba(251, 146, 60, 0.45)", solid: "#fb923c" },
];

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

  const recMicBtn = $("recMicToggleBtn");
  if (rec.is_recording) {
    btn.textContent = "■ Stop Recording";
    btn.classList.add("recording");
    ind.classList.remove("hidden");
    pauseBtn.classList.remove("hidden");
    markBtn.classList.remove("hidden");
    if (recMicBtn) {
      recMicBtn.disabled = true;
      const micOffNow = !rec.mic_device;
      recMicBtn.classList.toggle("mic-off", micOffNow);
      recMicBtn.textContent = micOffNow ? "🔇 Media Only" : "🎙 Mic";
    }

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
    if (recMicBtn) {
      recMicBtn.disabled = false;
      renderMicToggleButtons();
    }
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

function renderMicToggleButtons() {
  const recBtn = $("recMicToggleBtn");
  if (recBtn && !state.recording.is_recording) {
    recBtn.classList.toggle("mic-off", state.recordSkipMic);
    recBtn.textContent = state.recordSkipMic ? "🔇 Media Only" : "🎙 Mic";
    recBtn.title = state.recordSkipMic
      ? "Speaker/Media only — microphone will NOT be recorded (click to enable Mic)"
      : "Dual-track recording — click to turn OFF microphone for YouTube/media notes";
  }
  const procBtn = $("procMicToggleBtn");
  if (procBtn) {
    const hasMicTrack = Boolean(state.detail?.meeting?.audio?.mic_path);
    if (state.detail && !hasMicTrack) {
      procBtn.disabled = true;
      procBtn.classList.add("mic-off");
      procBtn.textContent = "🔇 No Mic Track";
      procBtn.title = "This recording only has speaker/media audio";
    } else {
      procBtn.disabled = false;
      procBtn.classList.toggle("mic-off", state.processSkipMic);
      procBtn.textContent = state.processSkipMic ? "🔇 Mic: OFF" : "🎙 Mic: ON";
      procBtn.title = state.processSkipMic
        ? "Microphone excluded from processing (Speaker / YouTube media only — click to re-enable Mic)"
        : "Microphone included in processing (click to exclude Mic for YouTube/media notes)";
    }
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
        body: JSON.stringify({ title, skip_mic: state.recordSkipMic }),
      });
      $("newTitleInput").value = "";
      renderRecordingStatus(rec);
      toast(
        state.recordSkipMic
          ? `Media-only recording started (mic off): ${rec.title}`
          : `Recording started: ${rec.title}`
      );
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
  renderMicToggleButtons();
  renderBookmarks(meeting);
  renderProgress(progress, meeting.status);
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

function renderProgress(prog, meetingStatus = null) {
  const wrap = $("progressWrap");
  const cancelBtn = $("cancelProcessBtn");
  const transcribeBtn = $("transcribeOnlyBtn");
  const processBtn = $("processFullBtn");
  const status = meetingStatus ?? state.detail?.meeting?.status ?? null;
  const terminalStages = new Set(["idle", "completed", "cancelled", "failed"]);
  const isActive =
    (prog && !terminalStages.has(prog.stage)) ||
    (status === "processing" && (!prog || !terminalStages.has(prog.stage)));

  if (cancelBtn) {
    cancelBtn.classList.toggle("hidden", !isActive);
    cancelBtn.disabled = false;
    cancelBtn.textContent = "■ Stop Processing";
  }
  if (transcribeBtn) transcribeBtn.disabled = isActive;
  if (processBtn) processBtn.disabled = isActive;

  if (!prog || prog.stage === "idle" || prog.stage === "completed" || prog.stage === "cancelled") {
    if (isActive) {
      wrap.classList.remove("hidden");
      $("progressFill").style.width = "10%";
      $("progressText").textContent = "Processing...";
    } else {
      wrap.classList.add("hidden");
    }
    return;
  }
  wrap.classList.remove("hidden");
  $("progressFill").style.width = `${Math.round((prog.progress || 0) * 100)}%`;
  $("progressText").textContent = prog.error ? `Failed: ${prog.error}` : prog.message || prog.stage;
}

function renderInlineMarkdown(text) {
  if (!text) return "";
  const codeSlots = [];
  // 1. Protect inline `code` spans first so formatting chars inside code stay literal
  let out = esc(String(text)).replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSlots.length;
    codeSlots.push(`<code>${code}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  // 2. Markdown links [label](url) — allow only safe schemes
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const trimmed = url.replace(/&amp;/g, "&").trim();
    if (/^(https?:\/\/|mailto:)/i.test(trimmed)) {
      return `<a href="${esc(trimmed)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    }
    return label;
  });

  // 3. Clickable inline timestamps like [12:34] or [01:12:34]
  out = out.replace(/\[(\d{1,2}:\d{2}(?::\d{2})?)\]/g, (_, ts) => {
    const secs = parseTimestampToSeconds(ts);
    return `<button type="button" class="ts-pill" data-seek="${secs}" title="Jump to ${ts}">${ts}</button>`;
  });

  // 4. Bold + italic, bold, italic, strikethrough
  out = out.replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s.,;:!?)]|$)/g, "$1<em>$2</em>");
  out = out.replace(/(^|[\s(])_([^_\n]+)_(?=[\s.,;:!?)]|$)/g, "$1<em>$2</em>");
  out = out.replace(/~~([^~]+)~~/g, "<del>$1</del>");

  // 5. Restore protected code spans
  out = out.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSlots[Number(idx)] || "");
  return out;
}

function renderMarkdown(md) {
  if (!md) return "";
  const lines = String(md).replace(/\r\n?/g, "\n").split("\n");
  const html = [];
  let i = 0;

  const isTableSep = (line) => /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
  const splitTableRow = (line) => {
    let s = line.trim();
    if (s.startsWith("|")) s = s.slice(1);
    if (s.endsWith("|")) s = s.slice(0, -1);
    return s.split("|").map((c) => c.trim());
  };

  while (i < lines.length) {
    const line = lines[i];

    // Blank line
    if (!line.trim()) {
      i += 1;
      continue;
    }

    // Fenced code block ```
    const fenceMatch = line.match(/^\s*```(.*)$/);
    if (fenceMatch) {
      const codeLines = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      html.push(`<pre class="md-code"><code>${esc(codeLines.join("\n"))}</code></pre>`);
      continue;
    }

    // Horizontal rule
    if (/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(line)) {
      html.push("<hr />");
      i += 1;
      continue;
    }

    // ATX Heading (# ... ######)
    const hMatch = line.match(/^\s*(#{1,6})\s+(.+?)\s*#*\s*$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      html.push(`<h${lvl}>${renderInlineMarkdown(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    // GFM Table
    if (line.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitTableRow(lines[i]));
        i += 1;
      }
      let tbl = "<table><thead><tr>";
      for (const h of headers) tbl += `<th>${renderInlineMarkdown(h)}</th>`;
      tbl += "</tr></thead><tbody>";
      for (const r of rows) {
        tbl += "<tr>";
        for (let c = 0; c < headers.length; c++) {
          tbl += `<td>${renderInlineMarkdown(r[c] || "")}</td>`;
        }
        tbl += "</tr>";
      }
      tbl += "</tbody></table>";
      html.push(tbl);
      continue;
    }

    // Blockquote (> ...)
    if (/^\s*>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^\s*>\s?/, ""));
        i += 1;
      }
      html.push(`<blockquote>${renderMarkdown(qLines.join("\n"))}</blockquote>`);
      continue;
    }

    // Unordered or task list (-, *, +)
    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const content = lines[i].replace(/^\s*[-*+]\s+/, "");
        const taskMatch = content.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskMatch) {
          const checked = taskMatch[1].toLowerCase() === "x";
          items.push(
            `<li class="md-task${checked ? " done" : ""}"><input type="checkbox" ${checked ? "checked" : ""} disabled /><span>${renderInlineMarkdown(taskMatch[2])}</span></li>`
          );
        } else {
          items.push(`<li>${renderInlineMarkdown(content)}</li>`);
        }
        i += 1;
      }
      html.push(`<ul>${items.join("")}</ul>`);
      continue;
    }

    // Ordered list (1. ...)
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const content = lines[i].replace(/^\s*\d+\.\s+/, "");
        items.push(`<li>${renderInlineMarkdown(content)}</li>`);
        i += 1;
      }
      html.push(`<ol>${items.join("")}</ol>`);
      continue;
    }

    // Paragraph (consume consecutive non-block lines)
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\s*```/.test(lines[i]) &&
      !/^\s*#{1,6}\s+/.test(lines[i]) &&
      !/^\s*(?:---+|___+|\*\*\*+)\s*$/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*[-*+]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))
    ) {
      para.push(lines[i].trim());
      i += 1;
    }
    html.push(`<p>${renderInlineMarkdown(para.join(" "))}</p>`);
  }

  return html.join("\n");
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
        <div class="md-body md-inline-box">${renderMarkdown(notes.overview)}</div>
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
              <strong>${renderInlineMarkdown(d.decision)}</strong>${who}
              ${d.rationale ? `<div class="muted" style="margin-top:4px">${renderInlineMarkdown(d.rationale)}</div>` : ""}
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
              <strong>${renderInlineMarkdown(a.task)}</strong>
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
            <span class="topic-title">${renderInlineMarkdown(t.title)}</span>
            <button class="ts-pill" data-seek="${parseTimestampToSeconds(t.start_time)}">${esc(range)}</button>
          </div>
          ${t.summary ? `<div class="topic-summary">${renderInlineMarkdown(t.summary)}</div>` : ""}
          ${
            t.key_points?.length
              ? `<ul class="topic-points">${t.key_points.map((p) => `<li>${renderInlineMarkdown(p)}</li>`).join("")}</ul>`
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
              <strong>${renderInlineMarkdown(q.question)}</strong>
              ${q.context ? `<div class="muted" style="margin-top:4px">${renderInlineMarkdown(q.context)}</div>` : ""}
            </div>
          </div>
        </div>
      `;
    }
    html += `</div>`;
  }

  if (notes.raw_markdown) {
    const title = html ? "Additional Agent Notes" : "Detailed Notes";
    html += `
      <div class="notes-section">
        <div class="notes-sec-head">
          <h3>${title}</h3>
          <div class="seg-toggle" id="mdViewToggle">
            <button type="button" class="seg-toggle-btn active" data-md-mode="rendered">Rendered</button>
            <button type="button" class="seg-toggle-btn" data-md-mode="raw">Raw MD</button>
          </div>
        </div>
        <div id="notesMdRendered" class="md-body">${renderMarkdown(notes.raw_markdown)}</div>
        <pre id="notesMdRaw" class="raw-md hidden">${esc(notes.raw_markdown)}</pre>
      </div>
    `;
  }

  panel.innerHTML = html;
  panel.querySelectorAll("[data-seek]").forEach((btn) => {
    btn.addEventListener("click", () => seekAudio(parseFloat(btn.dataset.seek)));
  });
  panel.querySelectorAll("#mdViewToggle [data-md-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.dataset.mdMode;
      panel.querySelectorAll("#mdViewToggle [data-md-mode]").forEach((b) =>
        b.classList.toggle("active", b.dataset.mdMode === mode)
      );
      $("notesMdRendered")?.classList.toggle("hidden", mode !== "rendered");
      $("notesMdRaw")?.classList.toggle("hidden", mode !== "raw");
    });
  });
}

function highlightMatch(text, query) {
  const safe = esc(text);
  if (!query) return safe;
  const escapedQ = query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  try {
    return safe.replace(new RegExp(`(${escapedQ})`, "gi"), `<mark class="search-mark">$1</mark>`);
  } catch {
    return safe;
  }
}

function computeSpeakerMeta(segments) {
  const stats = new Map();
  for (const s of segments) {
    let entry = stats.get(s.speaker);
    if (!entry) {
      entry = {
        speaker: s.speaker,
        isMic: s.track === "mic",
        seconds: 0,
        count: 0,
        firstStart: s.start,
      };
      stats.set(s.speaker, entry);
    }
    if (s.track === "mic") entry.isMic = true;
    const dur = Math.max(0.2, Math.min(Math.max(0, (s.end || s.start) - s.start), 180));
    entry.seconds += dur;
    entry.count += 1;
  }

  const ordered = [...stats.values()].sort((a, b) => {
    if (a.isMic !== b.isMic) return a.isMic ? -1 : 1;
    return b.seconds - a.seconds;
  });

  const totalSec = ordered.reduce((acc, x) => acc + x.seconds, 0) || 1;
  let remoteIdx = 1;
  const colorMap = new Map();
  for (const item of ordered) {
    item.share = Math.round((item.seconds / totalSec) * 100);
    if (item.isMic) {
      item.color = SPEAKER_PALETTE[0];
    } else {
      item.color = SPEAKER_PALETTE[remoteIdx % SPEAKER_PALETTE.length];
      remoteIdx += 1;
      if (remoteIdx % SPEAKER_PALETTE.length === 0) remoteIdx += 1;
    }
    colorMap.set(item.speaker, item.color);
  }
  return { ordered, colorMap };
}

function speakerStyleVars(color) {
  return `--spk-fg:${color.fg};--spk-bg:${color.bg};--spk-border:${color.border};--spk-solid:${color.solid}`;
}

function annotateOverlaps(segments) {
  let prevSpeaker = null;
  let prevEnd = -1;
  let maxOtherEnd = -1;
  return segments.map((s) => {
    let isOverlap = false;
    if (prevSpeaker !== null && prevSpeaker !== s.speaker && s.start < prevEnd - 0.2) {
      isOverlap = true;
    } else if (prevSpeaker === s.speaker && s.start < maxOtherEnd - 0.2) {
      isOverlap = true;
    }
    if (prevSpeaker !== null && prevSpeaker !== s.speaker) {
      maxOtherEnd = Math.max(maxOtherEnd, prevEnd);
    }
    if ((s.end || s.start) > prevEnd || prevSpeaker !== s.speaker) {
      prevSpeaker = s.speaker;
      prevEnd = Math.max(s.end || s.start, s.start);
    }
    return { ...s, _overlap: isOverlap };
  });
}

function buildTimelineClusters(speakerSegs, mergeGapSec) {
  const clusters = [];
  for (const s of speakerSegs) {
    const segEnd = Math.max(s.end || s.start, s.start + 0.35);
    const last = clusters[clusters.length - 1];
    if (last && s.start - last.end <= mergeGapSec) {
      last.end = Math.max(last.end, segEnd);
      last.count += 1;
      if (last.preview.length < 130) {
        last.preview = `${last.preview} ${s.text}`.trim().slice(0, 140);
      }
    } else {
      clusters.push({
        start: s.start,
        end: segEnd,
        count: 1,
        speaker: s.speaker,
        preview: (s.text || "").slice(0, 140),
      });
    }
  }
  return clusters;
}

async function renameSpeakerPrompt(oldLabel) {
  const newLabel = prompt(
    `Rename speaker "${oldLabel}" across this meeting to:\n(Naming a real person automatically saves their voice signature for future meetings)`,
    oldLabel
  );
  if (!newLabel || newLabel.trim() === oldLabel) return;
  try {
    state.detail = await api(`/api/meetings/${state.selectedId}/speakers/rename`, {
      method: "POST",
      body: JSON.stringify({ old_label: oldLabel, new_label: newLabel.trim() }),
    });
    if (state.selectedSpeaker === oldLabel) {
      state.selectedSpeaker = newLabel.trim();
    }
    renderMeetingDetail();
    toast(`Renamed "${oldLabel}" → "${newLabel.trim()}" (voice signature updated)`);
  } catch (err) {
    toast(err.message, true);
  }
}

async function matchMeetingVoices() {
  if (!state.selectedId) return;
  const btn = $("matchVoicesBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await api(`/api/meetings/${state.selectedId}/voiceprints/match`, { method: "POST" });
    const matches = res.matches || [];
    if (res.detail) {
      state.detail = res.detail;
      renderMeetingDetail();
      await loadMeetings();
    }
    if (matches.length > 0) {
      const desc = matches.map((m) => `${m.cluster_label} → ${m.matched_name} (${Math.round(m.similarity * 100)}%)`).join(", ");
      toast(`Matched voices: ${desc}`);
    } else {
      toast("No unlabeled speakers matched your saved voiceprints");
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function jumpToTranscriptTime(sec, speaker = null) {
  seekAudio(sec);
  const candidates = [...document.querySelectorAll("#transcriptList [data-seg-start]")];
  if (!candidates.length) return;
  let best = null;
  let bestDist = Infinity;
  for (const el of candidates) {
    const st = parseFloat(el.dataset.segStart);
    const spk = el.dataset.segSpeaker || "";
    const dist = Math.abs(st - sec) + (speaker && spk !== speaker ? 1.5 : 0);
    if (dist < bestDist) {
      bestDist = dist;
      best = el;
    }
  }
  if (best) {
    best.scrollIntoView({ behavior: "smooth", block: "center" });
    best.classList.remove("jump-flash");
    void best.offsetWidth;
    best.classList.add("jump-flash");
  }
}

function updateTimelinePlayhead(currentTime) {
  const dur = state.timelineTotalDur;
  if (!dur || dur <= 0) return;
  const pct = Math.max(0, Math.min(100, (currentTime / dur) * 100));
  document.querySelectorAll(".timeline-playhead").forEach((el) => {
    el.style.left = `${pct.toFixed(3)}%`;
  });
}

function renderSpeakerTimeline(segments, meta) {
  const card = $("speakerTimelineCard");
  const body = $("timelineBody");
  if (!segments.length || !meta.ordered.length) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");

  const meetingDur = Number(state.detail?.meeting?.duration_seconds || 0);
  const maxSegEnd = segments.reduce((m, s) => Math.max(m, s.end || s.start), 0);
  const totalDur = Math.max(meetingDur, maxSegEnd, 1);
  state.timelineTotalDur = totalDur;

  const zoom = state.timelineZoom || 1;
  const mergeGap = zoom >= 8 ? 0.15 : zoom >= 4 ? 0.35 : zoom >= 2 ? 0.8 : 1.5;

  $("timelineSummary").textContent = `${meta.ordered.length} speaker${meta.ordered.length === 1 ? "" : "s"} • ${fmtTime(totalDur)} • ${segments.length} segments`;
  $("toggleTimelineBtn").textContent = state.timelineCollapsed ? "Show" : "Hide";
  body.classList.toggle("hidden", state.timelineCollapsed);
  if (state.timelineCollapsed) return;

  // Build evenly spaced time ruler ticks
  const tickCount = Math.min(24, Math.max(5, Math.round(6 * zoom)));
  let ticksHtml = "";
  for (let i = 0; i <= tickCount; i += 1) {
    const frac = i / tickCount;
    const t = frac * totalDur;
    const alignCls = i === 0 ? "tick-start" : i === tickCount ? "tick-end" : "";
    ticksHtml += `<span class="timeline-tick ${alignCls}" style="left:${(frac * 100).toFixed(2)}%">${fmtTime(t)}</span>`;
  }

  // Bookmarks overlay pins
  const bookmarks = state.detail?.meeting?.bookmarks || [];
  const bmPinsHtml = bookmarks
    .map((bm) => {
      const pct = Math.max(0, Math.min(100, (Number(bm.timestamp_seconds || 0) / totalDur) * 100));
      const title = bm.label ? `★ ${fmtTime(bm.timestamp_seconds)} — ${bm.label}` : `★ Bookmark at ${fmtTime(bm.timestamp_seconds)}`;
      return `<button class="timeline-bm-pin" style="left:${pct.toFixed(3)}%" data-seek="${bm.timestamp_seconds}" title="${esc(title)}">★</button>`;
    })
    .join("");

  const curTime = $("audioPlayer")?.currentTime || 0;
  const playPct = Math.max(0, Math.min(100, (curTime / totalDur) * 100));

  // Build separate horizontal lane per diarized speaker
  const segsBySpeaker = new Map();
  for (const s of segments) {
    if (!segsBySpeaker.has(s.speaker)) segsBySpeaker.set(s.speaker, []);
    segsBySpeaker.get(s.speaker).push(s);
  }

  const labelsHtml = meta.ordered
    .map((item) => {
      const isSelected = state.selectedSpeaker === item.speaker;
      const isDimmed = state.selectedSpeaker && !isSelected;
      return `
        <div class="timeline-lane-label ${isSelected ? "selected" : ""} ${isDimmed ? "dimmed" : ""}" style="${speakerStyleVars(item.color)}">
          <button class="timeline-spk-toggle" data-filter-speaker="${esc(item.speaker)}" title="Click to filter by ${esc(item.speaker)}">
            <span class="spk-dot"></span>
            <span class="timeline-spk-name">${esc(item.speaker)}</span>
            <span class="timeline-spk-share">${item.share}%</span>
          </button>
          <button class="timeline-spk-rename" data-rename-speaker="${esc(item.speaker)}" title="Rename ${esc(item.speaker)}">✎</button>
        </div>
      `;
    })
    .join("");

  const lanesHtml = meta.ordered
    .map((item) => {
      const clusters = buildTimelineClusters(segsBySpeaker.get(item.speaker) || [], mergeGap);
      const isDimmed = state.selectedSpeaker && state.selectedSpeaker !== item.speaker;
      const bars = clusters
        .map((c) => {
          const left = (c.start / totalDur) * 100;
          const width = Math.max(((c.end - c.start) / totalDur) * 100, 0.25);
          return `<div class="timeline-bar" style="left:${left.toFixed(3)}%;width:${width.toFixed(3)}%" data-bar-start="${c.start}" data-bar-end="${c.end}" data-bar-speaker="${esc(c.speaker)}" data-bar-preview="${esc(c.preview)}"></div>`;
        })
        .join("");
      return `<div class="timeline-lane-track ${isDimmed ? "dimmed" : ""}" style="${speakerStyleVars(item.color)}" data-lane-speaker="${esc(item.speaker)}">${bars}</div>`;
    })
    .join("");

  body.innerHTML = `
    <div class="timeline-grid">
      <div class="timeline-left-col">
        <div class="timeline-corner">Speaker</div>
        ${labelsHtml}
      </div>
      <div class="timeline-scroll" id="timelineScroll">
        <div class="timeline-canvas" style="width:${zoom * 100}%" data-total-dur="${totalDur}">
          <div class="timeline-ruler" id="timelineRuler">${ticksHtml}${bmPinsHtml}</div>
          <div class="timeline-tracks-wrap">
            ${lanesHtml}
            <div class="timeline-playhead" style="left:${playPct.toFixed(3)}%"></div>
          </div>
        </div>
      </div>
    </div>
  `;

  // Wire speaker filter & rename in left column
  body.querySelectorAll("[data-filter-speaker]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const spk = btn.dataset.filterSpeaker;
      state.selectedSpeaker = state.selectedSpeaker === spk ? "" : spk;
      $("speakerFilterSelect").value = state.selectedSpeaker;
      if (state.detail) renderTranscript(state.detail.transcript);
    });
  });
  body.querySelectorAll("[data-rename-speaker]").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      renameSpeakerPrompt(btn.dataset.renameSpeaker);
    });
  });
  body.querySelectorAll(".timeline-bm-pin").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      jumpToTranscriptTime(parseFloat(btn.dataset.seek));
    });
  });

  // Click ruler or empty lane area to seek proportionally
  const canvas = body.querySelector(".timeline-canvas");
  const tooltip = $("timelineTooltip");

  canvas.addEventListener("click", (e) => {
    const bar = e.target.closest(".timeline-bar");
    if (bar) {
      const start = parseFloat(bar.dataset.barStart);
      jumpToTranscriptTime(start, bar.dataset.barSpeaker);
      return;
    }
    if (e.target.closest(".timeline-bm-pin")) return;
    const rect = canvas.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    jumpToTranscriptTime(frac * totalDur);
  });

  // Rich hover tooltip for timeline bars
  canvas.addEventListener("mousemove", (e) => {
    const bar = e.target.closest(".timeline-bar");
    if (!bar) {
      tooltip.classList.add("hidden");
      return;
    }
    const spk = bar.dataset.barSpeaker;
    const start = parseFloat(bar.dataset.barStart);
    const end = parseFloat(bar.dataset.barEnd);
    const preview = bar.dataset.barPreview || "";
    const color = meta.colorMap.get(spk) || SPEAKER_PALETTE[0];
    tooltip.innerHTML = `
      <div class="tt-head" style="${speakerStyleVars(color)}">
        <span class="spk-dot"></span>
        <strong>${esc(spk)}</strong>
        <span class="tt-time">${fmtTime(start)} – ${fmtTime(end)}</span>
      </div>
      ${preview ? `<div class="tt-text">${esc(preview)}${preview.length >= 138 ? "…" : ""}</div>` : ""}
    `;
    tooltip.classList.remove("hidden");
    const cardRect = card.getBoundingClientRect();
    const x = Math.min(cardRect.width - 280, Math.max(12, e.clientX - cardRect.left + 12));
    const y = Math.max(8, e.clientY - cardRect.top - tooltip.offsetHeight - 12);
    tooltip.style.left = `${x}px`;
    tooltip.style.top = `${y}px`;
  });
  canvas.addEventListener("mouseleave", () => {
    tooltip.classList.add("hidden");
  });
}

function renderSpeakerChips(segments, meta) {
  const bar = $("speakerChipsBar");
  if (!segments.length) {
    bar.innerHTML = "";
    return;
  }
  const allActive = !state.selectedSpeaker;
  const chips = [
    `<button class="speaker-chip ${allActive ? "active" : ""}" data-chip-speaker="">All Speakers <span class="chip-meta">${segments.length}</span></button>`,
    ...meta.ordered.map((item) => {
      const active = state.selectedSpeaker === item.speaker;
      return `
        <button class="speaker-chip ${active ? "active" : ""}" style="${speakerStyleVars(item.color)}" data-chip-speaker="${esc(item.speaker)}" title="${item.count} segments (${fmtTime(item.seconds)}) — click to filter">
          <span class="spk-dot"></span>
          <span>${esc(item.speaker)}</span>
          <span class="chip-meta">${item.share}%</span>
        </button>
      `;
    }),
  ];
  bar.innerHTML = chips.join("");
  bar.querySelectorAll("[data-chip-speaker]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedSpeaker = btn.dataset.chipSpeaker;
      $("speakerFilterSelect").value = state.selectedSpeaker;
      if (state.detail) renderTranscript(state.detail.transcript);
    });
  });
}

function groupConsecutiveTurns(segments, maxGapSec = 12) {
  const turns = [];
  for (const s of segments) {
    const last = turns[turns.length - 1];
    if (last && last.speaker === s.speaker && s.start - last.end <= maxGapSec) {
      last.segments.push(s);
      last.end = Math.max(last.end, s.end || s.start);
      if (s._overlap) last.hasOverlap = true;
    } else {
      turns.push({
        speaker: s.speaker,
        track: s.track,
        start: s.start,
        end: Math.max(s.end || s.start, s.start),
        hasOverlap: Boolean(s._overlap),
        segments: [s],
      });
    }
  }
  return turns;
}

function renderLinearTranscript(filtered, meta, filterText) {
  const turns = groupConsecutiveTurns(filtered);
  return `
    <div class="linear-feed">
      ${turns
        .map((turn) => {
          const color = meta.colorMap.get(turn.speaker) || SPEAKER_PALETTE[0];
          const range = turn.segments.length > 1 ? `${fmtTime(turn.start)} – ${fmtTime(turn.end)}` : fmtTime(turn.start);
          const segHtml = turn.segments
            .map(
              (s) => `
              <div class="turn-seg" data-seg-start="${s.start}" data-seg-end="${s.end || s.start}" data-seg-speaker="${esc(s.speaker)}">
                <button class="ts-inline" data-seek="${s.start}" title="Jump to ${fmtTime(s.start)}">${fmtTime(s.start)}</button>
                <span class="turn-seg-text">${highlightMatch(s.text, filterText)}</span>
              </div>`
            )
            .join("");
          return `
            <article class="turn-card" style="${speakerStyleVars(color)}">
              <div class="turn-head">
                <button class="speaker-badge speaker-colored" data-speaker="${esc(turn.speaker)}" title="Click to rename speaker">${esc(turn.speaker)}</button>
                <button class="ts-pill" data-seek="${turn.start}">${range}</button>
                ${turn.hasOverlap ? `<span class="overlap-pill" title="Overlaps with another speaker">⇄ overlap</span>` : ""}
              </div>
              <div class="turn-body">${segHtml}</div>
            </article>
          `;
        })
        .join("")}
    </div>
  `;
}

function renderLanesTranscript(filtered, meta, filterText) {
  const speakers = state.selectedSpeaker
    ? meta.ordered.filter((m) => m.speaker === state.selectedSpeaker)
    : meta.ordered;
  const turns = groupConsecutiveTurns(filtered, 8);

  // Align chronological turns into rows: simultaneous overlapping turns by different
  // speakers share the exact same time row in their respective columns!
  const rows = [];
  for (const turn of turns) {
    const lastRow = rows[rows.length - 1];
    const canShareRow =
      lastRow &&
      !lastRow.cells.has(turn.speaker) &&
      turn.start < lastRow.end - 0.15;
    if (canShareRow) {
      lastRow.cells.set(turn.speaker, turn);
      lastRow.end = Math.max(lastRow.end, turn.end);
      lastRow.isOverlapRow = true;
    } else {
      const cells = new Map();
      cells.set(turn.speaker, turn);
      rows.push({
        start: turn.start,
        end: turn.end,
        isOverlapRow: false,
        cells,
      });
    }
  }

  const colTemplate = `74px repeat(${speakers.length}, minmax(210px, 1fr))`;

  const headerCells = speakers
    .map((item) => {
      return `
        <div class="lanes-col-head" style="${speakerStyleVars(item.color)}">
          <span class="spk-dot"></span>
          <span class="lanes-col-name">${esc(item.speaker)}</span>
          <span class="lanes-col-pct">${item.share}%</span>
          <button class="timeline-spk-rename" data-speaker="${esc(item.speaker)}" title="Rename ${esc(item.speaker)}">✎</button>
        </div>
      `;
    })
    .join("");

  const bodyRows = rows
    .map((row) => {
      const cellsHtml = speakers
        .map((item) => {
          const turn = row.cells.get(item.speaker);
          if (!turn) {
            return `<div class="lane-cell lane-cell-empty"></div>`;
          }
          const segHtml = turn.segments
            .map(
              (s) => `
              <div class="lane-seg" data-seg-start="${s.start}" data-seg-end="${s.end || s.start}" data-seg-speaker="${esc(s.speaker)}">
                <button class="ts-inline" data-seek="${s.start}">${fmtTime(s.start)}</button>
                <span>${highlightMatch(s.text, filterText)}</span>
              </div>`
            )
            .join("");
          return `
            <div class="lane-cell" style="${speakerStyleVars(item.color)}">
              <div class="lane-bubble">${segHtml}</div>
            </div>
          `;
        })
        .join("");

      return `
        <div class="lanes-row ${row.isOverlapRow ? "lanes-row-overlap" : ""}" style="grid-template-columns:${colTemplate}">
          <div class="lanes-time-cell">
            <button class="ts-pill" data-seek="${row.start}">${fmtTime(row.start)}</button>
            ${row.isOverlapRow ? `<span class="overlap-mini" title="Simultaneous speech">⇄</span>` : ""}
          </div>
          ${cellsHtml}
        </div>
      `;
    })
    .join("");

  return `
    <div class="lanes-wrap">
      <div class="lanes-header" style="grid-template-columns:${colTemplate}">
        <div class="lanes-time-head">Time</div>
        ${headerCells}
      </div>
      <div class="lanes-body">${bodyRows}</div>
    </div>
  `;
}

function renderCompactTranscript(filtered, meta, filterText) {
  return filtered
    .map((s) => {
      const color = meta.colorMap.get(s.speaker) || SPEAKER_PALETTE[0];
      return `
        <div class="seg-row" style="${speakerStyleVars(color)}" data-seg-start="${s.start}" data-seg-end="${s.end || s.start}" data-seg-speaker="${esc(s.speaker)}">
          <button class="ts-pill" data-seek="${s.start}">${fmtTime(s.start)}</button>
          <button class="speaker-badge speaker-colored" data-speaker="${esc(s.speaker)}" title="Click to rename speaker">${esc(s.speaker)}</button>
          <div class="seg-text">${highlightMatch(s.text, filterText)}</div>
          ${s._overlap ? `<span class="overlap-pill">⇄</span>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderTranscript(segments) {
  $("segCountBadge").textContent = String(segments.length);
  const annotated = annotateOverlaps(segments);
  const meta = computeSpeakerMeta(annotated);

  const speakers = meta.ordered.map((m) => m.speaker);
  if (state.selectedSpeaker && !speakers.includes(state.selectedSpeaker)) {
    state.selectedSpeaker = "";
  }
  const spkSelect = $("speakerFilterSelect");
  spkSelect.innerHTML = `<option value="">All speakers (${speakers.length})</option>` +
    speakers.map((s) => `<option value="${esc(s)}">${esc(s)}</option>`).join("");
  spkSelect.value = state.selectedSpeaker;

  renderSpeakerTimeline(annotated, meta);
  renderSpeakerChips(annotated, meta);

  const filterText = $("transcriptFilterInput").value.trim().toLowerCase();
  const filterSpk = state.selectedSpeaker;

  const filtered = annotated.filter((s) => {
    if (filterSpk && s.speaker !== filterSpk) return false;
    if (filterText && !s.text.toLowerCase().includes(filterText) && !s.speaker.toLowerCase().includes(filterText)) {
      return false;
    }
    return true;
  });

  const list = $("transcriptList");
  if (!filtered.length) {
    list.innerHTML = `<div class="muted" style="padding:12px 4px">${segments.length ? "No segments match your filter." : "No transcript segments yet."}</div>`;
    return;
  }

  if (state.transcriptView === "lanes") {
    list.innerHTML = renderLanesTranscript(filtered, meta, filterText);
  } else if (state.transcriptView === "compact") {
    list.innerHTML = renderCompactTranscript(filtered, meta, filterText);
  } else {
    list.innerHTML = renderLinearTranscript(filtered, meta, filterText);
  }

  list.querySelectorAll("[data-seek]").forEach((btn) => {
    btn.addEventListener("click", () => seekAudio(parseFloat(btn.dataset.seek)));
  });
  list.querySelectorAll("[data-speaker]").forEach((btn) => {
    btn.addEventListener("click", () => renameSpeakerPrompt(btn.dataset.speaker));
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
    { value: "hinglish", label: "Hinglish (Roman)" },
    { value: "", label: "Auto (Original)" },
    { value: "en", label: "English (en)" },
    { value: "hi", label: "Hindi (Devanagari)" },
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
      <option value="hinglish">Hinglish (Romanized Hindi + English, e.g. "thik hai ye mai dekh lunga")</option>
      <option value="">Auto-detect (Original script)</option>
      <option value="en">English (en)</option>
      <option value="hi">Hindi (Devanagari)</option>
    </datalist>
    <div class="form-grid">
      <div class="form-field full"><label>STT Provider</label><select id="cfgSttProvider">${sttOpts}</select></div>
      <div class="form-field"><label>STT Model (e.g. large-v3-turbo, small, base.en)</label><input id="cfgSttModel" list="sttModelDatalist" value="${esc(cfg.stt.model)}" /></div>
      <div class="form-field"><label>Language (blank = auto / Hinglish, hi, en)</label><input id="cfgSttLang" list="sttLangDatalist" value="${esc(cfg.stt.language || "")}" /></div>
      <div class="form-field"><label>STT API Base URL (OpenAI / Groq / Local)</label><input id="cfgSttBase" value="${esc(cfg.stt.api_base_url)}" /></div>
      <div class="form-field"><label>STT API Key (or leave blank to use env var)</label><input id="cfgSttKey" type="password" value="${esc(cfg.stt.api_key)}" /></div>
    </div>

    <h3>Remote Speaker Diarization &amp; Voiceprint Recognition</h3>
    <div class="form-grid">
      <div class="form-field"><label>Diarization Provider</label><select id="cfgDiarProvider">${diarOpts}</select></div>
      <div class="form-field"><label>Voice Match Threshold (0.75–0.95)</label><input id="cfgVoiceThreshold" type="number" step="0.01" min="0.50" max="0.99" value="${esc(cfg.diarization?.voiceprint_threshold ?? 0.86)}" /></div>
    </div>
    <label class="form-check"><input type="checkbox" id="cfgVoiceEnabled" ${cfg.diarization?.voiceprint_enabled !== false ? "checked" : ""} /> Auto-save voiceprints when renaming remote speakers &amp; auto-label future meetings</label>
    <div id="savedVoiceprintsList" class="muted" style="margin:6px 0 14px;font-size:12px">Loading saved voiceprints...</div>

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

    <h3>MeetNote Web Hub &amp; Compact Export</h3>
    <div class="form-grid">
      <div class="form-field full"><label>Web Hub URL (e.g. http://127.0.0.1:8080 or https://your-hub.onrender.com)</label><input id="cfgHubUrl" placeholder="http://127.0.0.1:8080" value="${esc(cfg.hub?.url || "")}" /></div>
      <div class="form-field"><label>Web Hub API Token (optional)</label><input id="cfgHubToken" type="password" value="${esc(cfg.hub?.api_token || "")}" /></div>
      <div class="form-field">
        <label>Export Audio Bitrate (Single Mono Opus)</label>
        <select id="cfgHubBitrate">
          <option value="16k" ${cfg.hub?.export_audio_bitrate === "16k" ? "selected" : ""}>16 kbps (~7.2 MB/hr — ultra compact)</option>
          <option value="24k" ${(cfg.hub?.export_audio_bitrate || "24k") === "24k" ? "selected" : ""}>24 kbps (~10.8 MB/hr — recommended)</option>
          <option value="32k" ${cfg.hub?.export_audio_bitrate === "32k" ? "selected" : ""}>32 kbps (~14.4 MB/hr — higher fidelity)</option>
          <option value="48k" ${cfg.hub?.export_audio_bitrate === "48k" ? "selected" : ""}>48 kbps (~21.6 MB/hr — studio speech)</option>
        </select>
      </div>
    </div>
  `;
  $("settingsModal").classList.remove("hidden");
  loadSavedVoiceprintsInSettings();
}

async function loadSavedVoiceprintsInSettings() {
  const el = $("savedVoiceprintsList");
  if (!el) return;
  try {
    const vps = await api("/api/voiceprints");
    if (!vps || !vps.length) {
      el.innerHTML = `<span class="muted">No saved voice signatures yet. Rename a remote speaker (e.g. <code>Speaker 1</code> → <code>Monty</code>) to enroll automatically.</span>`;
      return;
    }
    el.innerHTML = `
      <div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px">
        ${vps
          .map(
            (vp) => `
          <span class="bookmark-pill" style="background:rgba(91,155,255,0.14);border-color:rgba(91,155,255,0.4);color:#cfe2ff">
            <strong>${esc(vp.name)}</strong>
            <span class="muted" style="font-size:11px">${Number(vp.sample_seconds || 0).toFixed(0)}s • ${vp.sample_count || 1}×</span>
            <button type="button" class="bookmark-del vp-del-btn" data-vp-name="${esc(vp.name)}" title="Forget ${esc(vp.name)}'s voiceprint">✕</button>
          </span>`
          )
          .join("")}
      </div>`;
    el.querySelectorAll(".vp-del-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const name = btn.dataset.vpName;
        if (!name || !confirm(`Forget saved voice signature for "${name}"?`)) return;
        try {
          await api(`/api/voiceprints/${encodeURIComponent(name)}`, { method: "DELETE" });
          toast(`Forgot voice signature for ${name}`);
          loadSavedVoiceprintsInSettings();
        } catch (err) {
          toast(err.message, true);
        }
      });
    });
  } catch (err) {
    el.textContent = "Failed to load voiceprints: " + err.message;
  }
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
  cfg.diarization.voiceprint_enabled = $("cfgVoiceEnabled") ? $("cfgVoiceEnabled").checked : true;
  cfg.diarization.voiceprint_threshold = parseFloat($("cfgVoiceThreshold")?.value) || 0.86;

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

  cfg.hub = cfg.hub || {};
  cfg.hub.url = $("cfgHubUrl").value.trim().replace(/\/+$/, "");
  cfg.hub.api_token = $("cfgHubToken").value.trim();
  cfg.hub.export_audio_bitrate = $("cfgHubBitrate").value || "24k";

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
    skip_mic: state.processSkipMic,
  };
  try {
    const prog = await api(`/api/meetings/${state.selectedId}/process`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    renderProgress(prog, "processing");
    const suffix = state.processSkipMic ? " (speaker only, mic off)" : "";
    toast((skipLlm ? "Transcription started" : "Processing started") + suffix + "...");
  } catch (err) {
    toast(err.message, true);
  }
}

async function cancelActiveProcess() {
  if (!state.selectedId) return;
  const btn = $("cancelProcessBtn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Stopping...";
  }
  try {
    const prog = await api(`/api/meetings/${state.selectedId}/process/cancel`, {
      method: "POST",
    });
    renderProgress(prog, "recorded");
    await selectMeeting(state.selectedId);
    await loadMeetings();
    toast("Processing stopped");
  } catch (err) {
    toast(err.message, true);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "■ Stop Processing";
    }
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
      if (prog.stage === "completed" || prog.stage === "cancelled") {
        selectMeeting(prog.meeting_id);
        loadMeetings();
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
  $("recMicToggleBtn")?.addEventListener("click", () => {
    state.recordSkipMic = !state.recordSkipMic;
    localStorage.setItem("meetnote_rec_skip_mic", state.recordSkipMic ? "1" : "0");
    renderMicToggleButtons();
    toast(state.recordSkipMic ? "Recording mode: Speaker/Media only (mic off)" : "Recording mode: Dual-track (mic + speaker)");
  });
  $("procMicToggleBtn")?.addEventListener("click", () => {
    state.processSkipMic = !state.processSkipMic;
    localStorage.setItem("meetnote_proc_skip_mic", state.processSkipMic ? "1" : "0");
    renderMicToggleButtons();
    toast(state.processSkipMic ? "Processing: Mic OFF (speaker/media audio only)" : "Processing: Mic ON (mic + speaker)");
  });
  renderMicToggleButtons();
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
  $("cancelProcessBtn").addEventListener("click", cancelActiveProcess);
  $("matchVoicesBtn")?.addEventListener("click", matchMeetingVoices);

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

  $("exportBundleBtn").addEventListener("click", () => {
    if (!state.selectedId) return;
    toast("Building compact .meetnote.zip bundle...");
    window.open(`/api/meetings/${state.selectedId}/export-bundle`, "_blank");
  });
  $("exportHtmlBtn").addEventListener("click", () => {
    if (!state.selectedId) return;
    toast("Building offline playable HTML...");
    window.open(`/api/meetings/${state.selectedId}/export-html`, "_blank");
  });
  $("publishHubBtn").addEventListener("click", async () => {
    if (!state.selectedId) return;
    let hubUrl = state.config?.hub?.url || "";
    if (!hubUrl) {
      hubUrl = prompt("Enter your MeetNote Web Hub URL (e.g. http://127.0.0.1:8080):", "http://127.0.0.1:8080") || "";
      if (!hubUrl.trim()) return;
    }
    const btn = $("publishHubBtn");
    const prev = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Publishing...";
    try {
      const res = await api(`/api/meetings/${state.selectedId}/publish`, {
        method: "POST",
        body: JSON.stringify({ hub_url: hubUrl.trim() }),
      });
      toast(`Published to Web Hub (${Math.round((res.audio_size_bytes || 0) / 1024)} KB audio)`);
      if (res.url) window.open(res.url, "_blank");
    } catch (err) {
      toast(err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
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
    state.selectedSpeaker = $("speakerFilterSelect").value;
    if (state.detail) renderTranscript(state.detail.transcript);
  });

  // Transcript view mode switcher (Linear / Speaker Lanes / Compact)
  $("transcriptViewGroup").querySelectorAll("[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.transcriptView = btn.dataset.view;
      $("transcriptViewGroup").querySelectorAll("[data-view]").forEach((b) => {
        b.classList.toggle("active", b.dataset.view === state.transcriptView);
      });
      if (state.detail) renderTranscript(state.detail.transcript);
    });
  });

  // Timeline zoom controls
  $("timelineZoomGroup").querySelectorAll("[data-zoom]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.timelineZoom = parseInt(btn.dataset.zoom, 10) || 1;
      $("timelineZoomGroup").querySelectorAll("[data-zoom]").forEach((b) => {
        b.classList.toggle("active", parseInt(b.dataset.zoom, 10) === state.timelineZoom);
      });
      if (state.detail) renderTranscript(state.detail.transcript);
    });
  });

  // Collapse / expand swimlane timeline
  $("toggleTimelineBtn").addEventListener("click", () => {
    state.timelineCollapsed = !state.timelineCollapsed;
    if (state.detail) renderTranscript(state.detail.transcript);
  });

  // Highlight active transcript segment + move timeline playhead as audio plays
  $("audioPlayer").addEventListener("timeupdate", () => {
    const t = $("audioPlayer").currentTime;
    updateTimelinePlayhead(t);
    document.querySelectorAll("#transcriptList [data-seg-start]").forEach((el) => {
      const s = parseFloat(el.dataset.segStart);
      const e = parseFloat(el.dataset.segEnd);
      el.classList.toggle("playing", t >= s && t <= e + 0.25);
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
