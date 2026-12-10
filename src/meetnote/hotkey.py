"""
Optional cross-platform global hotkey daemon for macOS, Windows, and Linux X11.

On Linux Wayland (e.g. Hyprland/Sway), binding `meetnote toggle` directly in your WM config
is preferred. On macOS, Windows, and X11, run `meetnote hotkey` (requires `uv sync --extra hotkey`).

All HTTP calls are dispatched onto short-lived worker threads so pynput's low-level
keyboard hook (`WH_KEYBOARD_LL` on Windows) NEVER blocks key-release events.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import urllib.request
import webbrowser
from collections.abc import Callable

from meetnote.config import ConfigManager

logger = logging.getLogger(__name__)


def is_hotkey_available() -> bool:
    return importlib.util.find_spec("pynput") is not None


class _AsyncActionDispatcher:
    """Dispatches hotkey actions off the listener thread while preventing overlapping duplicates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()

    def dispatch(self, name: str, fn: Callable[[], None]) -> bool:
        with self._lock:
            if name in self._in_flight:
                logger.debug("Ignoring overlapping hotkey action '%s' while previous call is running", name)
                return False
            self._in_flight.add(name)

        def _worker() -> None:
            try:
                fn()
            except Exception as exc:
                logger.warning("Hotkey action '%s' failed: %s", name, exc)
                print(f"[MeetNote Hotkey] {name} failed: {exc}", file=sys.stderr, flush=True)
            finally:
                with self._lock:
                    self._in_flight.discard(name)

        threading.Thread(target=_worker, daemon=True, name=f"meetnote-hk-{name}").start()
        return True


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
    dispatcher = _AsyncActionDispatcher()

    def _do_toggle() -> None:
        req = urllib.request.Request(f"{base_url}/api/recording/toggle", method="POST")
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            action = data.get("action", "toggled")
            logger.info("Hotkey toggle -> recording %s", action)
            print(f"[MeetNote Hotkey] Recording {action}", flush=True)

    def _do_open_ui() -> None:
        _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
        webbrowser.open(base_url)
        logger.info("Hotkey open_ui -> opened %s", base_url)

    def _do_bookmark() -> None:
        req = urllib.request.Request(
            f"{base_url}/api/recording/bookmark",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            logger.info("Hotkey bookmark -> %.1fs", float(data.get("timestamp_seconds", 0)))
            print(f"[MeetNote Hotkey] Bookmark added at {data.get('timestamp_seconds', 0):.1f}s", flush=True)

    def _do_toggle_pause() -> None:
        req = urllib.request.Request(f"{base_url}/api/recording/toggle-pause", method="POST")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            lbl = "paused" if data.get("is_paused") else "resumed"
            logger.info("Hotkey toggle_pause -> %s", lbl)
            print(f"[MeetNote Hotkey] Recording {lbl}", flush=True)

    bindings: dict[str, Callable[[], None]] = {
        toggle_key: lambda: dispatcher.dispatch("toggle", _do_toggle),
    }
    if ui_key:
        bindings[ui_key] = lambda: dispatcher.dispatch("open_ui", _do_open_ui)
    if bookmark_key:
        bindings[bookmark_key] = lambda: dispatcher.dispatch("bookmark", _do_bookmark)
    if pause_key:
        bindings[pause_key] = lambda: dispatcher.dispatch("toggle_pause", _do_toggle_pause)

    logger.info("Global hotkey listener starting with bindings: %s", list(bindings.keys()))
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
