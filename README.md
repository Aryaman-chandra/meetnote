# MeetNote

Local-first Linux meeting recorder, verbatim timestamped transcriber, and structured note taker with a **unified CLI, Web GUI, and two-way MCP server**.

- **Works with any meeting platform** (Google Meet, Zoom, Teams, Discord, Slack, browser calls) by recording directly from **PipeWire / PulseAudio**:
  - `mic.wav` → your microphone (`Me`)
  - `system.wav` → your active speaker output monitor (`Remote` / `Remote 1`, `Remote 2`, …)
  - `mixed.opus` → lightweight combined playback file
- **Zero-duplication architecture**: CLI, Local Web GUI, and MCP Server all call the exact same core service & local daemon, synced live over Server-Sent Events (SSE).
- **Exact timestamped output** (not just vague summaries): verbatim `[MM:SS - MM:SS]` transcripts + timestamp-cited topic breakdowns, decisions, action items, and open questions.
- **Pluggable models** for STT, remote speaker diarization, and LLM extraction — **or skip LLM keys entirely** and connect *any* LLM agent via **MCP**.

---

## Quick Start

### 1. Install dependencies (using `uv`)

```bash
cd /home/aryaman/Desktop/Programing/meetnote

# Core (daemon, CLI, Web GUI, MCP server, API providers)
uv sync

# Recommended: add local CPU-optimized faster-whisper (CTranslate2 int8 + Silero VAD)
uv sync --extra local-stt

# Optional: add fast CPU remote-speaker diarization (numpy + scipy)
uv sync --extra local-stt --extra diarize-light

# Optional: install `meetnote` globally so Hyprland keybindings & MCP clients find it in PATH
uv tool install --editable ".[local-stt,diarize-light]"
```

System packages needed (already installed on your Arch setup): `ffmpeg`, `pactl` (PipeWire/PulseAudio), `notify-send`.

### 2. Initialize config & inspect audio devices

```bash
meetnote config --init
meetnote devices
meetnote providers
```

Config lives at `~/.config/meetnote/config.toml`. Recordings & notes live in clean per-meeting folders under `~/.local/share/meetnote/meetings/` indexed with SQLite FTS5.

---

## Everyday Usage (CLI & Web GUI)

```bash
# Toggle recording ON/OFF (auto-starts background daemon + sends desktop notification)
meetnote toggle

# Or explicitly start/stop
meetnote start --title "Backend Architecture Sync"
meetnote stop

# Check status (or Waybar JSON)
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

# Launch the Local Web GUI (http://127.0.0.1:8765)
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

### Example Agent Workflow

1. Press your Hyprland hotkey (`meetnote toggle`) before and after a call.
2. Tell your favorite AI agent:
   > *"Check my latest meeting in MeetNote, transcribe it locally if needed, read the timestamped transcript, extract every topic breakdown, decision, and action item with exact timestamps, and save the notes back using `save_notes`."*
3. The saved structured breakdown immediately appears in the MeetNote Web GUI (`http://127.0.0.1:8765`), CLI (`meetnote show latest`), `notes.md`, and full-text search!

### Available MCP Capabilities
- **Tools:** `get_recording_status`, `start_recording`, `stop_recording`, `list_meetings`, `get_meeting`, `transcribe_meeting`, `get_transcript` *(supports `start_sec`, `end_sec`, `speaker` slicing)*, `get_notes`, `save_notes`, `rename_speaker`, `search_meetings`, `list_devices`
- **Resources:** `meetnote://meetings`, `meetnote://meetings/{id}/transcript`, `meetnote://meetings/{id}/notes`
- **Prompts:** `analyze_meeting(meeting_id)`, `audit_decisions(meeting_id)`

---

## Hyprland & Waybar Integration

### `~/.config/hypr/hyprland.conf`

```ini
# Toggle meeting recording (Mic + System Audio)
bind = SUPER SHIFT, R, exec, meetnote toggle

# Open MeetNote Web GUI
bind = SUPER SHIFT, M, exec, meetnote ui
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

### Optional `systemd --user` Daemon

```bash
mkdir -p ~/.config/systemd/user
cp contrib/meetnote.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now meetnote.service
```

---

## Pluggable Model Providers (`~/.config/meetnote/config.toml`)

| Stage | Providers | Notes |
|---|---|---|
| **STT** | `faster-whisper`, `whisper-cpp`, `openai-compatible` | `faster-whisper` (`base.en`, `int8`, Silero VAD) is tuned for fast 4-core CPU usage and unloads RAM after transcription. `openai-compatible` works with OpenAI, Groq (`whisper-large-v3-turbo`), or local Whisper servers. |
| **Diarization** | `none`, `lightweight`, `pyannote` | Dual-track already separates `"Me"` vs `"Remote"`. Enable `lightweight` (CPU spectral clustering) or `pyannote` to split `"Remote 1"`, `"Remote 2"`, etc. |
| **LLM** | `none`, `ollama`, `openai-compatible`, `anthropic`, `mcp-tool` | Default is `none` (MCP Agent workflow). Switch to `ollama` for local models, `openai-compatible` for OpenAI/Gemini/Groq/OpenRouter/LM Studio, `anthropic` for Claude, or `mcp-tool` to call an external MCP tool. |

To add your own custom provider in Python, subclass `STTProvider`, `DiarizationProvider`, or `LLMProvider` in `src/meetnote/providers/base.py` and register it on `ProviderHub`.
