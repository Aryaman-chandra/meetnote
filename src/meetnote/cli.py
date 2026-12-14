"""
Fast unified CLI for MeetNote.

Keybindings (e.g. Hyprland `bind = SUPER SHIFT, R, exec, meetnote toggle`) talk to the exact
same local daemon & MeetNoteService methods used by the Web GUI and MCP server.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from meetnote.config import ConfigManager
from meetnote.models import (
    MeetingStatus,
    ProcessRequest,
    RenameSpeakerRequest,
    format_timestamp,
)


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Any | None = None,
    timeout: float = 5.0,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
        ctype = resp.headers.get("content-type", "")
        if "application/json" in ctype:
            return json.loads(body)
        return body


def _daemon_is_up(base_url: str) -> bool:
    try:
        res = _http_json(f"{base_url}/api/health", timeout=0.4)
        return isinstance(res, dict) and res.get("status") == "ok"
    except Exception:
        return False


def _ensure_daemon_running(base_url: str, host: str, port: int) -> None:
    if _daemon_is_up(base_url):
        return
    # Spawn detached background daemon using OS-appropriate process flags
    from meetnote.platform import get_platform_backend

    get_platform_backend().spawn_detached_daemon(sys.executable, host, port)
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if _daemon_is_up(base_url):
            return
        time.sleep(0.12)
    raise RuntimeError(f"Timed out waiting for MeetNote daemon at {base_url}")


def _print_error(exc: Exception) -> int:
    if isinstance(exc, urllib.error.HTTPError):
        body = exc.read().decode("utf-8", errors="ignore")
        try:
            detail = json.loads(body).get("detail", body)
        except Exception:
            detail = body
        print(f"Error ({exc.code}): {detail}", file=sys.stderr)
    else:
        print(f"Error: {exc}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meetnote",
        description="Local-first meeting recorder, timestamped transcriber & MCP-enabled note taker.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # Recording commands
    p_start = sub.add_parser("start", help="Start recording mic + system speaker output")
    p_start.add_argument("-t", "--title", help="Meeting title")
    p_start.add_argument("--mic", help="Override microphone source name (or 'none')")
    p_start.add_argument("--system", help="Override speaker monitor source name (or 'none')")
    p_start.add_argument("--tag", action="append", default=[], help="Add tag(s)")

    p_stop = sub.add_parser("stop", help="Stop active recording")
    p_stop.add_argument("--process", action="store_true", help="Automatically process after stopping")
    p_stop.add_argument("--transcribe-only", action="store_true", help="Skip LLM when auto-processing")

    p_toggle = sub.add_parser("toggle", help="Toggle recording ON/OFF (ideal for Hyprland keybindings)")
    p_toggle.add_argument("-t", "--title", help="Title if starting a new recording")
    p_toggle.add_argument("--process", action="store_true", help="Auto-process when stopping")
    p_toggle.add_argument("--transcribe-only", action="store_true", help="Skip LLM when auto-processing")

    sub.add_parser("pause", help="Pause the active recording")
    sub.add_parser("resume", help="Resume a paused recording")
    sub.add_parser("toggle-pause", help="Toggle pause/resume on the active recording (ideal for keybindings)")

    p_mark = sub.add_parser("mark", help="Bookmark the current moment in an active recording (or a past meeting)")
    p_mark.add_argument("label", nargs="*", help="Optional label describing the bookmarked moment")
    p_mark.add_argument("-m", "--meeting", dest="meeting_id", help="Target meeting ID (or 'latest') instead of active recording")
    p_mark.add_argument("--at", type=float, dest="timestamp_seconds", help="Explicit timestamp in seconds")

    p_import = sub.add_parser("import", help="Import an external audio/video file (.mp3, .m4a, .wav, .mp4, etc.)")
    p_import.add_argument("file", help="Path to audio or video file to import")
    p_import.add_argument("-t", "--title", help="Optional meeting title")
    p_import.add_argument("--track", choices=["system", "mic"], default="system", help="Assign imported audio to 'system' (Remote) or 'mic' (Me)")
    p_import.add_argument("--process", action="store_true", help="Automatically process after importing")
    p_import.add_argument("--transcribe-only", action="store_true", help="Transcribe after importing (skip LLM)")

    p_status = sub.add_parser("status", help="Show current recording status")
    p_status.add_argument("--json", action="store_true", help="Output raw JSON")
    p_status.add_argument("--waybar", action="store_true", help="Output Waybar-compatible JSON module")

    # Meetings commands
    p_list = sub.add_parser("list", help="List recorded meetings")
    p_list.add_argument("-n", "--limit", type=int, default=20)
    p_list.add_argument("--status", choices=[s.value for s in MeetingStatus])
    p_list.add_argument("--json", action="store_true")

    p_proc = sub.add_parser("process", help="Transcribe and/or extract notes for a meeting")
    p_proc.add_argument("meeting_id", help="Meeting ID (or 'latest')")
    p_proc.add_argument("--stt", help="STT provider override (faster-whisper, whisper-cpp, openai-compatible)")
    p_proc.add_argument("--stt-model", help="STT model override")
    p_proc.add_argument("--lang", help="Language code override (e.g. en)")
    p_proc.add_argument("--diarize", help="Diarization provider (none, lightweight, pyannote)")
    p_proc.add_argument("--llm", help="LLM provider override (none, ollama, openai-compatible, anthropic, mcp-tool)")
    p_proc.add_argument("--llm-model", help="LLM model override")
    p_proc.add_argument("--skip-stt", action="store_true", help="Reuse existing transcript and only run LLM extraction")
    p_proc.add_argument("--transcribe-only", action="store_true", help="Only transcribe (skip LLM; ideal for MCP agents)")
    p_proc.add_argument("--instructions", help="Extra instructions for note extraction")
    p_proc.add_argument("--async", dest="run_async", action="store_true", help="Queue on daemon without waiting")

    p_show = sub.add_parser("show", help="Display notes and/or timestamped transcript")
    p_show.add_argument("meeting_id", help="Meeting ID (or 'latest')")
    p_show.add_argument("--transcript", action="store_true", help="Show transcript only")
    p_show.add_argument("--notes", action="store_true", help="Show notes only")
    p_show.add_argument("--format", choices=["md", "json", "srt"], default="md")

    p_rename = sub.add_parser("rename-speaker", help="Rename speaker label across a meeting")
    p_rename.add_argument("meeting_id")
    p_rename.add_argument("old_label")
    p_rename.add_argument("new_label")

    p_search = sub.add_parser("search", help="Full-text search across transcripts and notes")
    p_search.add_argument("query")
    p_search.add_argument("-n", "--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true")

    p_actions = sub.add_parser("actions", help="List open (or all) action items across all meetings")
    p_actions.add_argument("--owner", help="Filter by owner name")
    p_actions.add_argument("--all", dest="show_all", action="store_true", help="Include completed action items")
    p_actions.add_argument("--json", action="store_true")

    p_decs = sub.add_parser("decisions", help="List decisions across all meetings")
    p_decs.add_argument("query", nargs="?", help="Optional filter substring")
    p_decs.add_argument("--json", action="store_true")

    p_del = sub.add_parser("delete", help="Delete a meeting and its audio/notes")
    p_del.add_argument("meeting_id")

    # System / Daemon / GUI / MCP commands
    sub.add_parser("devices", help="List available microphones and speaker monitors for your OS")
    sub.add_parser("providers", help="List configured STT, Diarization, and LLM providers")

    p_model = sub.add_parser("model", help="View or switch the active STT model and language (e.g. large-v3-turbo, base.en)")
    p_model.add_argument("name", nargs="?", help="Model name to switch to (omit to list presets and active model)")
    p_model.add_argument("--lang", help="Language code override ('auto' for auto-detect/Hinglish, 'hi' for Hindi, 'en' for English)")
    p_model.add_argument("--provider", help="Optional STT provider override (faster-whisper, whisper-cpp, openai-compatible)")
    p_model.add_argument("--json", action="store_true", help="Output raw JSON")

    p_doc = sub.add_parser("doctor", help="Diagnose OS audio backend, ffmpeg, devices, and setup hints")
    p_doc.add_argument("--json", action="store_true", help="Output raw JSON")

    p_hk = sub.add_parser("hotkey", help="Run cross-platform global hotkey listener (macOS, Windows, X11)")
    p_hk.add_argument("--toggle", help="Shortcut to toggle recording (default from config.toml)")
    p_hk.add_argument("--ui", help="Shortcut to open Web GUI (default from config.toml)")

    p_tray = sub.add_parser("tray", help="Launch cross-platform System Tray / Menu Bar app (Windows, macOS, Linux)")
    p_tray.add_argument("--no-browser", action="store_true", help="Do not open the Web GUI automatically on launch")
    p_tray.add_argument("--no-hotkeys", action="store_true", help="Do not start the built-in global hotkey listener")
    p_tray.add_argument("--debug", action="store_true", help="Enable verbose debug logging to stderr and tray.log")

    p_det = sub.add_parser("detect", help="Inspect active meeting presence (IDLE / IN_MEETING)")
    p_det.add_argument("--watch", action="store_true", help="Continuously stream JSON state transitions to stdout")
    p_det.add_argument("--json", action="store_true", help="Output raw JSON")

    p_cfg = sub.add_parser("config", help="Show config file path and current settings")
    p_cfg.add_argument("--init", action="store_true", help="Create default config.toml if missing")

    p_daemon = sub.add_parser("daemon", help="Run the unified local HTTP + Web GUI + MCP daemon")
    p_daemon.add_argument("--host", help="Bind host (default 127.0.0.1)")
    p_daemon.add_argument("--port", type=int, help="Bind port (default 8765)")

    p_ui = sub.add_parser("ui", help="Ensure daemon is running and open the Web GUI")
    p_ui.add_argument("--no-browser", action="store_true", help="Print URL without opening browser")

    sub.add_parser("mcp", help="Run MeetNote as a stdio MCP Server for ANY LLM agent")

    return parser


def _resolve_meeting_id(meeting_id: str, base_url: str, use_daemon: bool) -> str:
    if meeting_id != "latest":
        return meeting_id
    if use_daemon:
        items = _http_json(f"{base_url}/api/meetings?limit=1")
        if not items:
            raise RuntimeError("No meetings found")
        return str(items[0]["id"])
    from meetnote.service import MeetNoteService

    svc = MeetNoteService(ConfigManager())
    items = svc.list_meetings(limit=1)
    if not items:
        raise RuntimeError("No meetings found")
    return items[0].id


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.load()
    base_url = cfg.server_url

    try:
        if args.command == "daemon":
            from meetnote.server import run_daemon

            run_daemon(host=args.host, port=args.port)
            return 0

        if args.command == "mcp":
            from meetnote.mcp_server import run_mcp_stdio

            run_mcp_stdio()
            return 0

        if args.command == "hotkey":
            from meetnote.hotkey import run_hotkey_listener

            run_hotkey_listener(toggle_shortcut=args.toggle, ui_shortcut=args.ui)
            return 0

        if args.command == "tray":
            from meetnote.tray import run_tray_app

            run_tray_app(
                open_browser=not args.no_browser,
                enable_hotkeys=not args.no_hotkeys,
                debug=args.debug,
            )
            return 0

        if args.command == "doctor":
            from meetnote.service import MeetNoteService

            info = MeetNoteService(cfg_mgr).doctor()
            if args.json:
                print(json.dumps(info, indent=2))
                return 0
            print(f"OS:               {info['os']}")
            print(f"Audio backend:    {info.get('audio_backend', 'unknown')}")
            print(f"ffmpeg available: {'yes' if info['ffmpeg_available'] else 'NO'}")
            print(f"Microphones:      {info['mic_count']} (default: {info['default_mic']})")
            print(f"Speaker monitors: {info['monitor_count']} (default: {info['default_system_monitor']})")
            print(f"Config path:      {info['config_path']}")
            print(f"Data directory:   {info['data_dir']}")
            hints = info.get("hints") or []
            if hints:
                print("\nSetup Hints:")
                for h in hints:
                    print(f"  - {h}")
            else:
                print("\nAll OS prerequisites look good!")
            return 0

        if args.command == "ui":
            _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
            print(f"MeetNote Web GUI: {base_url}")
            if not args.no_browser:
                webbrowser.open(base_url)
            return 0

        if args.command == "start":
            _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
            res = _http_json(
                f"{base_url}/api/recording/start",
                method="POST",
                payload={
                    "title": args.title,
                    "mic_device": args.mic,
                    "system_device": args.system,
                    "tags": args.tag,
                },
            )
            print(f"Recording started: {res['title']} (id={res['meeting_id']})")
            return 0

        if args.command == "stop":
            if not _daemon_is_up(base_url):
                print("Not recording (daemon is not running).", file=sys.stderr)
                return 1
            res = _http_json(
                f"{base_url}/api/recording/stop",
                method="POST",
                payload={
                    "auto_process": True if args.process else None,
                    "skip_llm": args.transcribe_only,
                },
                timeout=30.0,
            )
            dur = format_timestamp(float(res.get("duration_seconds", 0)))
            print(f"Recording saved: {res['title']} (id={res['id']}, duration={dur})")
            return 0

        if args.command == "toggle":
            _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
            params: dict[str, str] = {}
            if args.title:
                params["title"] = args.title
            if args.process:
                params["auto_process"] = "true"
            if args.transcribe_only:
                params["skip_llm"] = "true"
            qs = f"?{urllib.parse.urlencode(params)}" if params else ""
            res = _http_json(f"{base_url}/api/recording/toggle{qs}", method="POST", timeout=30.0)
            if res["action"] == "started":
                rec = res["recording"]
                print(f"Recording started: {rec['title']} (id={rec['meeting_id']})")
            else:
                m = res["meeting"]
                dur = format_timestamp(float(m.get("duration_seconds", 0)))
                print(f"Recording saved: {m['title']} (id={m['id']}, duration={dur})")
            return 0

        if args.command == "pause":
            if not _daemon_is_up(base_url):
                print("Not recording (daemon is not running).", file=sys.stderr)
                return 1
            res = _http_json(f"{base_url}/api/recording/pause", method="POST", timeout=15.0)
            elapsed = format_timestamp(float(res.get("elapsed_seconds", 0)))
            print(f"Recording paused [{elapsed}]: {res.get('title')} (id={res.get('meeting_id')})")
            return 0

        if args.command == "resume":
            if not _daemon_is_up(base_url):
                print("Not recording (daemon is not running).", file=sys.stderr)
                return 1
            res = _http_json(f"{base_url}/api/recording/resume", method="POST", timeout=15.0)
            elapsed = format_timestamp(float(res.get("elapsed_seconds", 0)))
            print(f"Recording resumed [{elapsed}]: {res.get('title')} (id={res.get('meeting_id')})")
            return 0

        if args.command == "toggle-pause":
            if not _daemon_is_up(base_url):
                print("Not recording (daemon is not running).", file=sys.stderr)
                return 1
            res = _http_json(f"{base_url}/api/recording/toggle-pause", method="POST", timeout=15.0)
            elapsed = format_timestamp(float(res.get("elapsed_seconds", 0)))
            state_lbl = "paused" if res.get("is_paused") else "resumed"
            print(f"Recording {state_lbl} [{elapsed}]: {res.get('title')} (id={res.get('meeting_id')})")
            return 0

        if args.command == "status":
            det: dict[str, Any] = {"state": "IDLE", "provider": None}
            if _daemon_is_up(base_url):
                st = _http_json(f"{base_url}/api/recording/status")
                try:
                    det = _http_json(f"{base_url}/api/detector/status")
                except Exception:
                    pass
            else:
                st = {"is_recording": False, "is_paused": False, "elapsed_seconds": 0.0}

            if args.waybar:
                if st.get("is_recording") and st.get("is_paused"):
                    elapsed = format_timestamp(float(st.get("elapsed_seconds", 0)))
                    out = {
                        "text": f"⏸ PAUSED {elapsed}",
                        "tooltip": f"MeetNote paused: {st.get('title', '')} (`meetnote resume` to continue)",
                        "class": "paused",
                    }
                elif st.get("is_recording"):
                    elapsed = format_timestamp(float(st.get("elapsed_seconds", 0)))
                    out = {
                        "text": f"● REC {elapsed}",
                        "tooltip": f"MeetNote recording: {st.get('title', '')} (click or hotkey to stop)",
                        "class": "recording",
                    }
                elif det.get("state") == "IN_MEETING":
                    prov = det.get("provider") or "Meeting"
                    out = {
                        "text": "◉ MEET",
                        "tooltip": f"{prov} detected (not recording) — click or press hotkey to record",
                        "class": "in-meeting",
                    }
                else:
                    out = {"text": "", "tooltip": "MeetNote idle", "class": "idle"}
                print(json.dumps(out))
                return 0

            if args.json:
                print(json.dumps({"recording": st, "detector": det}, indent=2))
                return 0

            if st.get("is_recording") and st.get("is_paused"):
                elapsed = format_timestamp(float(st.get("elapsed_seconds", 0)))
                print(f"PAUSED [{elapsed}] {st.get('title')} (id={st.get('meeting_id')})")
            elif st.get("is_recording"):
                elapsed = format_timestamp(float(st.get("elapsed_seconds", 0)))
                print(f"RECORDING [{elapsed}] {st.get('title')} (id={st.get('meeting_id')})")
            elif det.get("state") == "IN_MEETING":
                print(f"IN_MEETING ({det.get('provider')}) — not recording (run `meetnote toggle` to record)")
            else:
                print("Idle (not recording)")
            return 0

        if args.command == "detect":
            if args.watch:
                from meetnote.detector.manager import build_default_detectors
                from meetnote.detector.state_machine import MeetingStateMachine

                detectors = build_default_detectors(cfg.detector)
                sm = MeetingStateMachine(
                    enter_debounce_seconds=cfg.detector.enter_debounce_seconds,
                    exit_debounce_seconds=cfg.detector.exit_debounce_seconds,
                    fusion_threshold=cfg.detector.fusion_threshold,
                )
                print(
                    json.dumps({"state": sm.state.value, "provider": None, "confidence": 0.0, "event": "startup"}),
                    flush=True,
                )
                try:
                    while True:
                        signals = []
                        for d in detectors:
                            signals.extend(d.detect())
                        tr = sm.update(signals)
                        if tr.changed:
                            print(
                                json.dumps(
                                    {
                                        "state": tr.new_state.value,
                                        "provider": tr.provider,
                                        "tier": tr.tier.value if tr.tier else None,
                                        "confidence": tr.confidence,
                                        "signals": [s.model_dump(mode="json") for s in tr.signals],
                                    }
                                ),
                                flush=True,
                            )
                        time.sleep(max(0.5, float(cfg.detector.poll_interval_seconds)))
                except KeyboardInterrupt:
                    return 0

            info: dict[str, Any] | None = None
            if _daemon_is_up(base_url):
                try:
                    info = _http_json(f"{base_url}/api/detector/status")
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
            if info is None:
                from meetnote.detector.fusion import SignalFusionEngine
                from meetnote.detector.manager import build_default_detectors

                signals = []
                for d in build_default_detectors(cfg.detector):
                    signals.extend(d.detect())
                decision = SignalFusionEngine(threshold=cfg.detector.fusion_threshold).evaluate(signals)
                info = {
                    "state": "IN_MEETING" if decision.is_meeting else "IDLE",
                    "provider": decision.primary.provider if decision.primary else None,
                    "confidence": decision.score,
                    "threshold": decision.threshold,
                    "signals": [s.model_dump(mode="json") for s in decision.signals],
                }
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                st_str = info.get("state", "IDLE")
                prov = info.get("provider")
                conf = info.get("confidence")
                thresh = info.get("threshold", cfg.detector.fusion_threshold)
                conf_str = f" [confidence={conf:.2f}/{thresh:.2f}]" if isinstance(conf, (int, float)) else ""
                print(f"{st_str}" + (f" ({prov})" if prov else "") + conf_str)
                for sig in info.get("signals", []):
                    w = sig.get("weight", 1.0)
                    kind = sig.get("kind", "generic")
                    print(f"  - [{sig['tier']}/{kind} +{w:.2f}] {sig['provider']}: {sig['reason']}")
            return 0

        if args.command == "config":
            if args.init:
                cfg = cfg_mgr.ensure_exists()
                print(f"Config initialized at: {cfg_mgr.path}")
            else:
                print(f"Config path: {cfg_mgr.path}")
            print(cfg.model_dump_json(indent=2))
            return 0

        # Commands that work identically via daemon (if running) OR direct MeetNoteService
        daemon_up = _daemon_is_up(base_url)

        if args.command == "mark":
            label_text = " ".join(args.label).strip() if args.label else ""
            payload: dict[str, Any] = {"label": label_text}
            if args.timestamp_seconds is not None:
                payload["timestamp_seconds"] = args.timestamp_seconds

            if args.meeting_id:
                mid = _resolve_meeting_id(args.meeting_id, base_url, daemon_up)
                if daemon_up:
                    bm = _http_json(
                        f"{base_url}/api/meetings/{mid}/bookmarks",
                        method="POST",
                        payload=payload,
                    )
                else:
                    from meetnote.service import MeetNoteService

                    bm = (
                        MeetNoteService(cfg_mgr)
                        .add_bookmark(
                            meeting_id=mid,
                            label=label_text,
                            timestamp_seconds=args.timestamp_seconds,
                        )
                        .model_dump(mode="json")
                    )
            else:
                if not daemon_up:
                    print("Not recording (daemon is not running). Pass --meeting ID to bookmark a saved meeting.", file=sys.stderr)
                    return 1
                bm = _http_json(
                    f"{base_url}/api/recording/bookmark",
                    method="POST",
                    payload=payload,
                )
            ts_str = format_timestamp(float(bm.get("timestamp_seconds", 0)))
            lbl = bm.get("label") or ""
            suffix = f": {lbl}" if lbl else ""
            print(f"Bookmark added [{ts_str}]{suffix} (id={bm['id']})")
            return 0

        if args.command == "import":
            src_path = Path(args.file).expanduser().resolve()
            if not src_path.exists() or not src_path.is_file():
                print(f"File not found: {args.file}", file=sys.stderr)
                return 1
            if daemon_up:
                m = _http_json(
                    f"{base_url}/api/meetings/import-path",
                    method="POST",
                    payload={
                        "file_path": str(src_path),
                        "title": args.title,
                        "track": args.track,
                    },
                    timeout=300.0,
                )
                mid = str(m["id"])
                dur = format_timestamp(float(m.get("duration_seconds", 0)))
                print(f"Imported meeting: {m['title']} (id={mid}, duration={dur})")
                if args.process or args.transcribe_only:
                    req = ProcessRequest(skip_llm=args.transcribe_only)
                    res = _http_json(
                        f"{base_url}/api/meetings/{mid}/process?sync=true",
                        method="POST",
                        payload=req.model_dump(mode="json"),
                        timeout=3600.0,
                    )
                    pm = res["meeting"]
                    print(
                        f"Processed {mid}: status={pm['status']}, "
                        f"segments={pm['segment_count']}, decisions={pm['decision_count']}, "
                        f"actions={pm['action_item_count']}"
                    )
            else:
                from meetnote.service import MeetNoteService

                svc = MeetNoteService(cfg_mgr)
                meeting = svc.import_audio(src_path, title=args.title, track=args.track)
                dur = format_timestamp(meeting.duration_seconds)
                print(f"Imported meeting: {meeting.title} (id={meeting.id}, duration={dur})")
                if args.process or args.transcribe_only:
                    req = ProcessRequest(skip_llm=args.transcribe_only)
                    detail = asyncio.run(svc.process_meeting(meeting.id, req))
                    pm = detail.meeting
                    print(
                        f"Processed {meeting.id}: status={pm.status.value}, "
                        f"segments={pm.segment_count}, decisions={pm.decision_count}, "
                        f"actions={pm.action_item_count}"
                    )
            return 0

        if args.command == "devices":
            if daemon_up:
                devices = _http_json(f"{base_url}/api/devices")
            else:
                from meetnote.audio import list_audio_devices

                devices = [d.model_dump(mode="json") for d in list_audio_devices()]
            if not devices:
                print("No PipeWire/PulseAudio devices detected.")
                return 0
            for d in devices:
                mark = " (DEFAULT)" if d["is_default"] else ""
                print(f"[{d['kind']:7s}] {d['name']}{mark}")
                print(f"          {d['description']} ({d['state']})")
            return 0

        if args.command == "providers":
            if daemon_up:
                provs = _http_json(f"{base_url}/api/providers")
            else:
                from meetnote.service import MeetNoteService

                provs = [p.model_dump(mode="json") for p in MeetNoteService(cfg_mgr).list_providers()]
            for kind in ("stt", "diarization", "llm"):
                print(f"\n=== {kind.upper()} Providers ===")
                for p in [x for x in provs if x["kind"] == kind]:
                    flag = "OK" if p["available"] else "UNAVAILABLE"
                    extra = f" — {p['reason']}" if p.get("reason") else ""
                    print(f"  {p['name']:18s} [{flag:11s}] {p['description']}{extra}")
            return 0

        if args.command == "model":
            switching = bool(args.name or args.lang is not None or args.provider)
            if switching:
                target_model = args.name or cfg.stt.model
                lang_arg: str | None = "__UNSET__" if args.lang is None else args.lang
                if daemon_up:
                    info = _http_json(
                        f"{base_url}/api/stt/model",
                        method="PUT",
                        payload={
                            "model": target_model,
                            "language": lang_arg,
                            "provider": args.provider,
                        },
                    )
                else:
                    from meetnote.service import MeetNoteService

                    info = MeetNoteService(cfg_mgr).set_stt_model(
                        target_model,
                        language=lang_arg,
                        provider=args.provider,
                    )
                if args.json:
                    print(json.dumps(info, indent=2))
                    return 0
                lang_disp = info.get("active_language") or "auto (English / Hindi / Hinglish)"
                print(
                    f"Switched STT model -> {info['active_model']} "
                    f"(provider={info['active_provider']}, language={lang_disp})"
                )
                return 0

            if daemon_up:
                info = _http_json(f"{base_url}/api/stt/models")
            else:
                from meetnote.service import MeetNoteService

                info = MeetNoteService(cfg_mgr).list_stt_models()
            if args.json:
                print(json.dumps(info, indent=2))
                return 0
            lang_disp = info.get("active_language") or "auto"
            print(
                f"Active STT: {info['active_model']}  "
                f"(provider={info['active_provider']}, language={lang_disp})\n"
            )
            print("Available local presets:")
            for m in info.get("models", []):
                marker = "*" if m.get("active") else " "
                cached = "CACHED" if m.get("cached") else "not cached"
                print(f"  {marker} {m['id']:16s} [{cached:10s}] {m['size']:8s}  {m['label']}")
            print("\nSwitch with: meetnote model <name> [--lang auto|hi|en]")
            return 0

        if args.command == "list":
            if daemon_up:
                params = {"limit": str(args.limit)}
                if args.status:
                    params["status"] = args.status
                items = _http_json(f"{base_url}/api/meetings?{urllib.parse.urlencode(params)}")
            else:
                from meetnote.service import MeetNoteService

                st_filter = MeetingStatus(args.status) if args.status else None
                items = [
                    m.model_dump(mode="json")
                    for m in MeetNoteService(cfg_mgr).list_meetings(limit=args.limit, status=st_filter)
                ]
            if args.json:
                print(json.dumps(items, indent=2))
                return 0
            if not items:
                print("No meetings recorded yet. Start one with `meetnote start` or `meetnote toggle`.")
                return 0
            for m in items:
                dur = format_timestamp(float(m.get("duration_seconds", 0)))
                print(
                    f"{m['id']}  [{m['status']:11s}]  {dur:>8s}  "
                    f"segs={m['segment_count']:<4d} decs={m['decision_count']:<2d}  {m['title']}"
                )
            return 0

        if args.command == "process":
            mid = _resolve_meeting_id(args.meeting_id, base_url, daemon_up)
            req = ProcessRequest(
                stt_provider=args.stt,
                stt_model=args.stt_model,
                language=args.lang,
                diarization_provider=args.diarize,
                llm_provider=args.llm,
                llm_model=args.llm_model,
                skip_stt=args.skip_stt,
                skip_llm=args.transcribe_only,
                extra_instructions=args.instructions,
            )
            if daemon_up:
                sync_str = "false" if args.run_async else "true"
                res = _http_json(
                    f"{base_url}/api/meetings/{mid}/process?sync={sync_str}",
                    method="POST",
                    payload=req.model_dump(mode="json"),
                    timeout=3600.0,
                )
                if args.run_async:
                    print(f"Queued processing for {mid}: {res.get('message')}")
                else:
                    m = res["meeting"]
                    print(
                        f"Processed {mid}: status={m['status']}, "
                        f"segments={m['segment_count']}, decisions={m['decision_count']}, "
                        f"actions={m['action_item_count']}"
                    )
            else:
                from meetnote.service import MeetNoteService

                svc = MeetNoteService(cfg_mgr)
                detail = asyncio.run(svc.process_meeting(mid, req))
                m = detail.meeting
                print(
                    f"Processed {mid}: status={m.status.value}, "
                    f"segments={m.segment_count}, decisions={m.decision_count}, "
                    f"actions={m.action_item_count}"
                )
            return 0

        if args.command == "show":
            mid = _resolve_meeting_id(args.meeting_id, base_url, daemon_up)
            fmt = args.format
            if args.transcript and fmt == "md":
                fmt = "transcript_md"
            elif args.notes and fmt == "md":
                fmt = "notes_md"
            if daemon_up:
                out = _http_json(
                    f"{base_url}/api/meetings/{mid}/export?{urllib.parse.urlencode({'fmt': fmt})}"
                )
                print(out if isinstance(out, str) else json.dumps(out, indent=2))
            else:
                from meetnote.service import MeetNoteService

                print(MeetNoteService(cfg_mgr).export_meeting(mid, fmt=fmt))
            return 0

        if args.command == "rename-speaker":
            mid = _resolve_meeting_id(args.meeting_id, base_url, daemon_up)
            req = RenameSpeakerRequest(old_label=args.old_label, new_label=args.new_label)
            if daemon_up:
                _http_json(
                    f"{base_url}/api/meetings/{mid}/speakers/rename",
                    method="POST",
                    payload=req.model_dump(mode="json"),
                )
            else:
                from meetnote.service import MeetNoteService

                MeetNoteService(cfg_mgr).rename_speaker(mid, req)
            print(f"Renamed '{args.old_label}' -> '{args.new_label}' in meeting {mid}")
            return 0

        if args.command == "search":
            if daemon_up:
                qs = urllib.parse.urlencode({"q": args.query, "limit": str(args.limit)})
                results = _http_json(f"{base_url}/api/search?{qs}")
            else:
                from meetnote.service import MeetNoteService

                results = [
                    r.model_dump(mode="json")
                    for r in MeetNoteService(cfg_mgr).search(args.query, limit=args.limit)
                ]
            if args.json:
                print(json.dumps(results, indent=2))
                return 0
            if not results:
                print("No matches found.")
                return 0
            for r in results:
                ts = f" [{r['timestamp']}]" if r.get("timestamp") else ""
                spk = f" {r['speaker']}:" if r.get("speaker") else ""
                print(f"{r['meeting_id']} ({r['meeting_title']}){ts}{spk} {r['snippet']}")
            return 0

        if args.command == "actions":
            st_filter = None if args.show_all else "open"
            if daemon_up:
                params = {}
                if args.owner:
                    params["owner"] = args.owner
                if st_filter is not None:
                    params["status"] = st_filter
                qs = f"?{urllib.parse.urlencode(params)}" if params else ""
                items = _http_json(f"{base_url}/api/action-items{qs}")
            else:
                from meetnote.service import MeetNoteService

                items = [
                    a.model_dump(mode="json")
                    for a in MeetNoteService(cfg_mgr).list_action_items(owner=args.owner, status=st_filter)
                ]
            if args.json:
                print(json.dumps(items, indent=2))
                return 0
            if not items:
                print("No matching action items.")
                return 0
            for a in items:
                box = "x" if a["status"] == "done" else " "
                due = f" (Due: {a['deadline']})" if a.get("deadline") else ""
                print(f"[{box}] {a['meeting_id']} [{a['timestamp']}] {a['task']} — {a['owner']}{due}")
            return 0

        if args.command == "decisions":
            if daemon_up:
                qs = f"?{urllib.parse.urlencode({'q': args.query})}" if args.query else ""
                items = _http_json(f"{base_url}/api/decisions{qs}")
            else:
                from meetnote.service import MeetNoteService

                items = [
                    d.model_dump(mode="json")
                    for d in MeetNoteService(cfg_mgr).list_decisions(query=args.query)
                ]
            if args.json:
                print(json.dumps(items, indent=2))
                return 0
            if not items:
                print("No decisions found.")
                return 0
            for d in items:
                print(f"{d['meeting_id']} ({d['meeting_title']}) [{d['timestamp']}] {d['decision']}")
                if d.get("rationale"):
                    print(f"    Rationale: {d['rationale']}")
            return 0

        if args.command == "delete":
            if daemon_up:
                _http_json(f"{base_url}/api/meetings/{args.meeting_id}", method="DELETE")
            else:
                from meetnote.service import MeetNoteService

                if not MeetNoteService(cfg_mgr).delete_meeting(args.meeting_id):
                    print(f"Meeting not found: {args.meeting_id}", file=sys.stderr)
                    return 1
            print(f"Deleted meeting {args.meeting_id}")
            return 0

    except Exception as exc:
        return _print_error(exc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
