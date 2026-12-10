# AGENTS.md — Developer & AI Agent Guide for MeetNote

This file gives coding agents (Antigravity, Claude Code, Cursor, Codex, Gemini CLI) the exact architecture, invariants, and verification commands needed to work safely and efficiently on **MeetNote**.

---

## 1. Golden Architectural Rule

**Single source of truth:** Every feature MUST live in `MeetNoteService` (`src/meetnote/service.py`) first, then be exposed thinly across:
- **CLI** (`src/meetnote/cli.py`)
- **Local FastAPI Daemon + SSE** (`src/meetnote/server.py`)
- **Local Web GUI** (`src/meetnote/static/{index.html,styles.css,app.js}`)
- **MCP Server** (`src/meetnote/mcp_server.py` — stdio via `meetnote mcp` and Streamable HTTP at `/mcp`)

Never duplicate business logic inside CLI, REST routes, JS, or MCP tool handlers.

---

## 2. Repository Map

| Path | Responsibility |
|---|---|
| `src/meetnote/models.py` | Shared Pydantic schemas (`Meeting`, `Bookmark`, `TranscriptSegment`, `MeetingNotes`, `RecordingStatus`, requests/responses) |
| `src/meetnote/config.py` | TOML config loader/saver (`AppConfig`, OS-aware default paths, secret resolution) |
| `src/meetnote/storage.py` | SQLite + FTS5 full-text search index + per-meeting directory artifacts (`meeting.json`, `transcript.{json,md}`, `notes.{json,md}`) |
| `src/meetnote/platform/` | **OS abstraction layer** — `base.py` (`PlatformBackend`, `TrackCaptureHandle`, `FFmpegTrackHandle`), `linux.py` (PipeWire/PulseAudio), `macos.py` (AVFoundation/BlackHole), `windows.py` (WASAPI `PyAudioWPatch` + DirectShow fallback) |
| `src/meetnote/audio.py` | Cross-platform dual-track `AudioRecorder` (parallel `mic.wav` + `system.wav`, multi-segment pause/resume, WAV repair/concat, `mixed.opus` builder, audio/video import transcoding) |
| `src/meetnote/providers/` | Pluggable registries (`ProviderHub`): `stt.py` (`faster-whisper`, `whisper-cpp`, `openai-compatible`), `diarization.py` (`none`, `lightweight`, `pyannote`), `llm.py` (`none`, `ollama`, `openai-compatible`, `anthropic`, `mcp-tool`) |
| `src/meetnote/pipeline.py` | Dual-track STT → remote diarization → chronological merge & echo-bleed dedup → optional LLM note extraction |
| `src/meetnote/detector/` | Local deterministic meeting detector (`sockets.py`, `rules.py`, `detectors.py`, `state_machine.py`, `prompt.py`, `manager.py`) |
| `src/meetnote/service.py` | Unified `MeetNoteService` (single source of truth + SSE event bus) |
| `src/meetnote/server.py` | FastAPI local daemon (`/api/*`, `/api/events`, `/mcp`, static Web GUI) |
| `src/meetnote/mcp_server.py` | Official MCP SDK 2.x `MCPServer` (tools, resources, prompts; proxies to running daemon or falls back to local `MeetNoteService`) |
| `src/meetnote/cli.py` | Thin stdlib-HTTP CLI with auto-daemon spawn (`toggle`, `pause`, `resume`, `toggle-pause`, `mark`, `import`, `process`, `detect`, `doctor`, `hotkey`, `tray`, `mcp`, `ui`) |
| `src/meetnote/hotkey.py` | Optional `pynput` cross-platform global hotkey daemon (macOS, Windows, X11) |
| `src/meetnote/tray.py` | Optional `pystray` + `Pillow` cross-platform System Tray / Menu Bar app (launches daemon + tray icon + hotkeys + Web GUI) |
| `tests/` | Unit & integration tests (`test_meetnote.py`, `test_platform.py`, `test_detector.py`, `test_bookmarks_pause_import.py`) |

---

## 3. Hard Invariants (Do Not Break)

1. **Cross-platform isolation:** Put ALL OS-specific audio capture, notifications, process spawn flags, and default paths inside `src/meetnote/platform/`. Never import Linux-only or Windows-only modules unconditionally at top-level.
2. **No PyAV dependency for `faster-whisper`:** Keep direct 16 kHz PCM NumPy loading (`_load_audio_16k_float32` in `src/meetnote/providers/stt.py`) so PyAV breaking changes (`metadata_errors`) can never break local transcription.
3. **MCP SDK 2.x:** Use `from mcp.server.mcpserver import MCPServer` (NOT deprecated v1 `FastMCP`).
4. **Keybinding priority over detector:** Manual start/stop (`source="manual"`) MUST always win over automatic meeting detection:
   - Never auto-stop a manually started recording when a meeting ends (prompt instead).
   - Manually stopping during a detected meeting suppresses re-prompting until `IN_MEETING → IDLE`.
5. **No false positives in network detector:** Never match generic port `443` (QUIC/YouTube) or DNS `53` in `BUILTIN_NETWORK_RULES`.
6. **Zero heavy idle RAM:** Lazy-load ML models during processing only and release them afterward.
7. **Dual-track independence:** Record `mic` and `system` in separate handles so silence/suspension on one stream never stalls the other.

---

## 4. Common Extension Recipes

- **Add a new STT / Diarization / LLM provider:** Subclass `STTProvider`, `DiarizationProvider`, or `LLMProvider` in `src/meetnote/providers/base.py`, implement `is_available()` and the action method, and register it in `ProviderHub.__init__()` (`src/meetnote/providers/__init__.py`).
- **Add a new Meeting Detector:** Subclass `Detector` in `src/meetnote/detector/base.py`, implement `detect(excluded_pids=...) -> list[MeetingSignal]`, and register in `build_default_detectors()` (`src/meetnote/detector/manager.py`).
- **Add a new Platform feature:** Add an abstract method to `PlatformBackend` (`src/meetnote/platform/base.py`) and implement across `linux.py`, `macos.py`, and `windows.py`.

---

## 5. Local Development & Verification Commands

```bash
# Install dev environment (fast, no heavy ML downloads required for unit tests)
uv sync --extra dev

# Lint (must pass cleanly before committing)
uv run ruff check .

# Run full unit & integration test suite
uv run pytest -v

# Check OS prerequisites & audio devices
uv run meetnote doctor
uv run meetnote devices
uv run meetnote providers
```

### Git Workflow
- `main` is the stable release branch; develop features in dedicated branches / git worktrees (e.g. `feat/...`).
- Keep commits focused and always run `uv run ruff check .` and `uv run pytest -v` before pushing.
- Release tags follow semantic versioning (`v0.2.0-beta.1`, `v0.2.0`) and trigger `.github/workflows/release.yml`.
