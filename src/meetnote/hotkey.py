"""
Optional cross-platform global hotkey daemon for macOS, Windows, and Linux X11.

On Linux Wayland (e.g. Hyprland/Sway), binding `meetnote toggle` directly in your WM config
is preferred. On macOS, Windows, and X11, run `meetnote hotkey` (requires `uv sync --extra hotkey`).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import urllib.request
import webbrowser

from meetnote.config import ConfigManager

logger = logging.getLogger(__name__)


def is_hotkey_available() -> bool:
    return importlib.util.find_spec("pynput") is not None


def run_hotkey_listener(
    toggle_shortcut: str | None = None,
    ui_shortcut: str | None = None,
) -> None:
    if not is_hotkey_available():
        raise RuntimeError(
            "Global hotkey listener requires `pynput`. Install with: `uv sync --extra hotkey`"
        )

    from pynput import keyboard  # type: ignore[import-not-found]

    from meetnote.cli import _ensure_daemon_running

    cfg = ConfigManager().load()
    base_url = cfg.server_url
    toggle_key = toggle_shortcut or cfg.hotkey.toggle_recording
    ui_key = ui_shortcut or cfg.hotkey.open_ui
    bookmark_key = cfg.hotkey.bookmark
    pause_key = cfg.hotkey.toggle_pause

    _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)

    def on_toggle() -> None:
        try:
            req = urllib.request.Request(f"{base_url}/api/recording/toggle", method="POST")
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                action = data.get("action", "toggled")
                print(f"[MeetNote Hotkey] Recording {action}", flush=True)
        except Exception as exc:
            print(f"[MeetNote Hotkey] Toggle failed: {exc}", file=sys.stderr, flush=True)

    def on_open_ui() -> None:
        try:
            _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
            webbrowser.open(base_url)
        except Exception as exc:
            print(f"[MeetNote Hotkey] Failed to open UI: {exc}", file=sys.stderr, flush=True)

    def on_bookmark() -> None:
        try:
            req = urllib.request.Request(
                f"{base_url}/api/recording/bookmark",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                print(f"[MeetNote Hotkey] Bookmark added at {data.get('timestamp_seconds', 0):.1f}s", flush=True)
        except Exception as exc:
            print(f"[MeetNote Hotkey] Bookmark failed: {exc}", file=sys.stderr, flush=True)

    def on_toggle_pause() -> None:
        try:
            req = urllib.request.Request(f"{base_url}/api/recording/toggle-pause", method="POST")
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                lbl = "paused" if data.get("is_paused") else "resumed"
                print(f"[MeetNote Hotkey] Recording {lbl}", flush=True)
        except Exception as exc:
            print(f"[MeetNote Hotkey] Pause toggle failed: {exc}", file=sys.stderr, flush=True)

    bindings = {toggle_key: on_toggle}
    if ui_key:
        bindings[ui_key] = on_open_ui
    if bookmark_key:
        bindings[bookmark_key] = on_bookmark
    if pause_key:
        bindings[pause_key] = on_toggle_pause

    print("MeetNote global hotkey listener active:", flush=True)
    print(f"  Toggle recording: {toggle_key}", flush=True)
    if ui_key:
        print(f"  Open Web GUI:     {ui_key}", flush=True)
    if bookmark_key:
        print(f"  Bookmark moment:  {bookmark_key}", flush=True)
    if pause_key:
        print(f"  Pause / resume:   {pause_key}", flush=True)
    print("Press Ctrl+C to stop.", flush=True)

    with keyboard.GlobalHotKeys(bindings) as listener:
        try:
            listener.join()
        except KeyboardInterrupt:
            return
