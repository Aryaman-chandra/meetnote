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
Prerequisites: `brew install ffmpeg blackhole-2ch`
1. Open **Audio MIDI Setup** → click **+** → **Create Multi-Output Device** → check your headphones/speakers AND **BlackHole 2ch** → set it as your system output.
2. Install MeetNote (with optional global hotkey listener):
```bash
uv tool install --editable ".[local-stt,diarize-light,hotkey]"
meetnote doctor
meetnote config --init
meetnote hotkey   # Alt+Shift+R toggles recording, Alt+Shift+M opens Web GUI
```
3. Optional auto-start LaunchAgent:
```bash
cp contrib/macos/com.meetnote.daemon.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.meetnote.daemon.plist
```

### Windows 10 / 11 (Native WASAPI Loopback — Zero Virtual Cables!)
Prerequisites: `winget install Gyan.FFmpeg` (for `mixed.opus` playback generation).
```powershell
uv tool install --editable ".[local-stt,diarize-light,windows,hotkey]"
meetnote doctor
meetnote config --init
meetnote hotkey   # Alt+Shift+R toggles recording, Alt+Shift+M opens Web GUI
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

# Or explicitly start/stop
meetnote start --title "Backend Architecture Sync"
meetnote stop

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
- **Tools:** `get_recording_status`, `start_recording`, `stop_recording`, `list_meetings`, `get_meeting`, `transcribe_meeting`, `get_transcript` *(supports `start_sec`, `end_sec`, `speaker` slicing)*, `get_notes`, `save_notes`, `rename_speaker`, `search_meetings`, `list_devices`
- **Resources:** `meetnote://meetings`, `meetnote://meetings/{id}/transcript`, `meetnote://meetings/{id}/notes`
- **Prompts:** `analyze_meeting(meeting_id)`, `audit_decisions(meeting_id)`

---

## Linux Hyprland, Waybar & systemd Integration

### Hyprland (`~/.config/hypr/hyprland.conf` or `keybinding.lua`)
```ini
bind = ALT SHIFT, R, exec, meetnote toggle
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
| **Diarization** | `none`, `lightweight`, `pyannote` | Dual-track already separates `"Me"` vs `"Remote"`. Enable `lightweight` (CPU spectral clustering) or `pyannote` to split `"Remote 1"`, `"Remote 2"`, etc. |
| **LLM** | `none`, `ollama`, `openai-compatible`, `anthropic`, `mcp-tool` | Default is `none` (MCP Agent workflow). Switch to `ollama`, `openai-compatible`, `anthropic`, or `mcp-tool` anytime. |
