# MeetNote

Cross-platform (**Linux, macOS, Windows**), local-first meeting recorder, verbatim timestamped transcriber, and structured note taker with a **unified CLI, Web GUI, and two-way MCP server**.

- **Works with any meeting platform** (Google Meet, Zoom, Teams, Discord, Slack, browser calls) by recording directly at the OS audio layer:
  - `mic.wav` → your microphone (`Me`)
  - `system.wav` → your speaker output loopback (`Remote` / `Remote 1`, `Remote 2`, …)
  - `mixed.opus` → lightweight combined playback file
- **Zero-duplication architecture**: CLI, Local Web GUI, and MCP Server all call the exact same core service & local daemon, synced live over Server-Sent Events (SSE).
- **Exact timestamped output** (not just vague summaries): verbatim `[MM:SS - MM:SS]` transcripts + timestamp-cited topic breakdowns, decisions, action items, and open questions.
- **Pluggable models** for STT, remote speaker diarization, and LLM extraction — **or skip LLM keys entirely** and connect *any* LLM agent via **MCP**.

---

## OS Setup & Quick Start

### Linux (PipeWire / PulseAudio)
Prerequisites: `ffmpeg`, `pactl` (`pipewire-pulse` or `pulseaudio-utils`), `notify-send` (`libnotify`).
```bash
uv tool install --editable ".[local-stt,diarize-light]"
meetnote doctor
meetnote config --init
```

### macOS (AVFoundation + BlackHole Loopback)
**Easy install (no terminal needed):** download `Install-MeetNote.command` from the latest GitHub Release → Right-click → Open (creates clickable `/Applications/MeetNote.app` with Menu Bar tray icon).

Or via CLI (`brew install ffmpeg blackhole-2ch`):
1. Open **Audio MIDI Setup** → click **+** → **Create Multi-Output Device** → check your headphones/speakers AND **BlackHole 2ch** → set it as your system output.
2. Install MeetNote (with Menu Bar tray + global hotkeys):
```bash
uv tool install --editable ".[local-stt,diarize-light,hotkey,tray]"
meetnote doctor
meetnote config --init
meetnote tray     # Launches Menu Bar icon + Web GUI + Global Hotkeys
```
3. Optional auto-start LaunchAgent:
```bash
cp contrib/macos/com.meetnote.daemon.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.meetnote.daemon.plist
```

### Windows 10 / 11 (Native WASAPI Loopback — Zero Virtual Cables!)
**Easy install (no terminal needed):** download `Install-MeetNote.bat` from the latest GitHub Release → Double-click (creates clickable **MeetNote** Desktop & Start Menu shortcuts launching the taskbar tray icon + Web GUI).

Or via PowerShell (`winget install Gyan.FFmpeg`):
```powershell
uv tool install --editable ".[local-stt,diarize-light,windows,hotkey,tray]"
meetnote doctor
meetnote config --init
meetnote tray     # Launches System Tray icon + Web GUI + Global Hotkeys
```
Optional auto-start at login:
```powershell
.\contrib\windows\install-startup.ps1 -WithHotkey
```

### Config & Data Locations
- **Linux:** `~/.config/meetnote/config.toml` & `~/.local/share/meetnote`
- **macOS:** `~/Library/Application Support/MeetNote/config.toml` & `.../data`
- **Windows:** `%APPDATA%\MeetNote\config.toml` & `%LOCALAPPDATA%\MeetNote`

*(Override anywhere with `MEETNOTE_CONFIG` and `MEETNOTE_DATA_DIR`.)*

---

## Everyday Usage (CLI & Web GUI)

```bash
# Inspect OS audio backend, devices, and setup status
meetnote doctor
meetnote devices
meetnote providers

# Toggle recording ON/OFF (auto-starts background daemon + OS notification)
meetnote toggle

# Or explicitly start / pause / resume / stop
meetnote start --title "Backend Architecture Sync"
meetnote mark "Decided on SQLite FTS5"   # Bookmark key moment mid-meeting
meetnote pause
meetnote resume
meetnote stop

# Import an external audio or video recording (.mp3, .m4a, .wav, .mp4, etc.)
meetnote import ./interview.m4a --title "Customer Interview" --transcribe-only

# Check status (or Waybar JSON on Linux)
meetnote status
meetnote status --waybar

# Transcribe locally (exact timestamps, skips LLM so your MCP agent can analyze it)
meetnote process latest --transcribe-only

# Or run full STT + configured LLM extraction (Ollama / OpenAI / Gemini / Groq / Anthropic)
meetnote process latest --llm ollama --llm-model qwen2.5:3b

# Read timestamped transcript or notes in terminal
meetnote show latest --transcript
meetnote show latest --notes

# Rename a diarized speaker across transcript & notes
meetnote rename-speaker latest "Remote 1" "Alex"

# Full-text search across every meeting
meetnote search "authentication"

# Open the Local Web GUI (http://127.0.0.1:8765)
meetnote ui
```

---

## Connect ANY LLM Agent via MCP (No LLM API Keys Needed)

MeetNote exposes an **MCP Server** over both:
1. **stdio** (`meetnote mcp`) — works with Claude Code, Cursor, Antigravity, Gemini CLI, Claude Desktop, OpenCode, etc.
2. **Streamable HTTP** (`http://127.0.0.1:8765/mcp`) — when `meetnote daemon` is running.

### MCP Client Config (stdio)

```json
{
  "mcpServers": {
    "meetnote": {
      "command": "meetnote",
      "args": ["mcp"]
    }
  }
}
```

### Available MCP Capabilities
- **Tools:** `get_latest_meeting` *(1-shot metadata + bookmarks + speaker stats + transcript + notes)*, `get_context_window` *(zoom ±N seconds around any timestamp/bookmark)*, `get_speaker_stats`, `update_meeting`, `list_open_action_items`, `update_action_item_status`, `list_decisions`, `process_meeting`, `export_meeting`, `get_recording_status`, `get_meeting_detection_status`, `start_recording`, `stop_recording`, `pause_recording`, `resume_recording`, `add_bookmark`, `list_bookmarks`, `import_audio`, `list_meetings`, `get_meeting`, `transcribe_meeting`, `get_transcript`, `get_notes`, `save_notes`, `rename_speaker`, `search_meetings`, `list_devices`
- **Resources:** `meetnote://meetings`, `meetnote://meetings/latest`, `meetnote://meetings/{id}/transcript`, `meetnote://meetings/{id}/notes`, `meetnote://meetings/{id}/bookmarks`, `meetnote://action-items/open`, `meetnote://decisions`
- **Prompts:** `analyze_meeting(meeting_id, template="general|engineering|one_on_one|standup|client")`, `identify_speakers(meeting_id)`, `weekly_digest(limit)`, `audit_decisions(meeting_id)`

---

## Local Deterministic Meeting Detector

MeetNote includes a 100% local, zero-screen-scraping, near-0% CPU meeting detector built into the daemon (`meetnote detect` / `meetnote detect --watch`):

1. **Tier 1 — Dedicated Media-Relay UDP CIDRs & Ports** (uniform across browsers & native clients; zero YouTube/QUIC false positives):
   - **Google Meet** (`74.125.250.0/24`, `142.250.82.0/24` + IPv6 | UDP `19302–19309`)
   - **Microsoft Teams** (`52.112.0.0/14`, `52.120.0.0/14` + IPv6 | UDP `3478–3481`)
   - **Zoom** (published Zoom media CIDRs | UDP `8801–8810`)
   - **Slack Huddles** (`99.77.128.0/18`, `52.55.192.0/19` | UDP `3478`, `22466`)
   - **Discord** (Discord client voice UDP `50000–65535`)
2. **Tier 2 — Native App Invariants:** Zoom `CptHost.exe` / `cpthost` active-meeting process invariant.
3. **Tier 3 — Universal Fallback for Unlisted Platforms:** Detects full-duplex calls (an external browser/comm app simultaneously holding active mic + speaker streams, excluding MeetNote's own capture processes) for Jitsi, Webex, Whereby, WhatsApp Web, Gather, etc.

**Debouncing & Keybinding Priority:**
- `IDLE → IN_MEETING` after **5s** continuous signal; `IN_MEETING → IDLE` after **10s** clear.
- Prompts **"Are you in a meeting?"** (OS popup + Web GUI banner) to confirm before recording.
- **Keybindings ALWAYS win:** pressing your hotkey immediately starts/stops recording, cancels any pending popup, suppresses re-prompting for the rest of that meeting, and manual recordings are never auto-stopped.

---

## Linux Hyprland, Waybar & systemd Integration

### Hyprland (`~/.config/hypr/hyprland.conf` or `keybinding.lua`)
```ini
bind = ALT SHIFT, R, exec, meetnote toggle
bind = ALT SHIFT, P, exec, meetnote toggle-pause
bind = ALT SHIFT, B, exec, meetnote mark
bind = ALT SHIFT, M, exec, meetnote ui
```

### Waybar (`~/.config/waybar/config.jsonc`)
```jsonc
"custom/meetnote": {
  "exec": "meetnote status --waybar",
  "return-type": "json",
  "interval": 2,
  "on-click": "meetnote toggle",
  "on-click-right": "meetnote ui"
}
```

### `systemd --user` Daemon
```bash
mkdir -p ~/.config/systemd/user
cp contrib/meetnote.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now meetnote.service
```

---

## Pluggable Model Providers (`config.toml`)

| Stage | Providers | Notes |
|---|---|---|
| **STT** | `faster-whisper`, `whisper-cpp`, `openai-compatible` | `faster-whisper` (`base.en`, `int8`, Silero VAD) decodes 16 kHz PCM directly without PyAV and unloads RAM after transcription. |
| **Diarization** | `none`, `lightweight`, `sherpa-onnx`, `pyannote` | Dual-track already separates `"Me"` vs `"Remote"`. `lightweight` uses CPU MFCC + Pitch (F0) + Silhouette Auto-K + micro-flip smoothing; `sherpa-onnx` adds ~30 MB CPU neural embeddings without PyTorch; `pyannote` gives full neural diarization. |
| **LLM** | `none`, `ollama`, `openai-compatible`, `anthropic`, `mcp-tool` | Default is `none` (MCP Agent workflow). Switch to `ollama`, `openai-compatible`, `anthropic`, or `mcp-tool` anytime. |

---

## Development & Cutting Releases

See [AGENTS.md](AGENTS.md) for the full architecture map, hard invariants, extension recipes, and AI-agent dev guide.

```bash
uv sync --extra dev
uv run ruff check .
uv run pytest -v
```

### Publishing a Release for Windows / macOS / Linux Testers
Push a semver tag to trigger `.github/workflows/release.yml` (runs 3-OS CI on Linux, macOS, and Windows, builds `.whl`/`.tar.gz`, attaches `scripts/install.sh` + `scripts/install.ps1`, and creates the GitHub Release):
```bash
git tag v0.2.0-beta.1
git push origin v0.2.0-beta.1
```
*(Tags containing `-alpha`, `-beta`, or `-rc` are automatically marked as GitHub Pre-releases.)*
