"""
Cross-platform System Tray / Menu Bar companion (`meetnote tray`).

Gives non-technical Windows, macOS, and Linux desktop users a single clickable icon:
- Auto-starts the local MeetNote daemon
- Optionally runs the global hotkey listener in the same process (macOS/Windows/X11)
- Reflects live recording / paused / meeting-detected status via SSE
- Provides 1-click Start/Stop, Pause/Resume, Bookmark, Open Web GUI, and Quit
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import urllib.request
import webbrowser
from dataclasses import dataclass
from typing import Any

from meetnote.config import ConfigManager
from meetnote.models import format_timestamp

logger = logging.getLogger(__name__)


def is_tray_available() -> bool:
    return (
        importlib.util.find_spec("pystray") is not None
        and importlib.util.find_spec("PIL") is not None
    )


@dataclass
class TraySnapshot:
    is_recording: bool = False
    is_paused: bool = False
    elapsed_seconds: float = 0.0
    title: str | None = None
    in_meeting: bool = False
    meeting_provider: str | None = None

    @property
    def visual_state(self) -> str:
        if self.is_recording and self.is_paused:
            return "paused"
        if self.is_recording:
            return "recording"
        if self.in_meeting:
            return "in_meeting"
        return "idle"

    @property
    def status_label(self) -> str:
        if self.is_recording and self.is_paused:
            return f"Paused ({format_timestamp(self.elapsed_seconds)})"
        if self.is_recording:
            return f"Recording ({format_timestamp(self.elapsed_seconds)})"
        if self.in_meeting:
            prov = self.meeting_provider or "Meeting"
            return f"{prov} detected (not recording)"
        return "Idle — Ready to record"

    @property
    def tooltip(self) -> str:
        return f"MeetNote — {self.status_label}"


def render_tray_icon(state: str, size: int = 64):
    """Render a crisp 64x64 status icon using Pillow (zero external image files needed)."""
    from PIL import Image, ImageDraw  # type: ignore[import-not-found]

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Outer dark badge circle for contrast on both light and dark taskbars/menu bars
    pad = 4
    draw.ellipse((pad, pad, size - pad, size - pad), fill=(20, 25, 35, 255), outline=(55, 68, 92, 255), width=3)

    cx, cy = size // 2, size // 2
    if state == "recording":
        # Bright red recording dot
        r = size // 4
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(240, 82, 82, 255))
    elif state == "paused":
        # Blue pause bars
        bar_w = max(5, size // 9)
        bar_h = size // 2 - 4
        gap = max(4, size // 12)
        draw.rounded_rectangle(
            (cx - gap - bar_w, cy - bar_h // 2, cx - gap, cy + bar_h // 2),
            radius=3,
            fill=(124, 160, 255, 255),
        )
        draw.rounded_rectangle(
            (cx + gap, cy - bar_h // 2, cx + gap + bar_w, cy + bar_h // 2),
            radius=3,
            fill=(124, 160, 255, 255),
        )
    elif state == "in_meeting":
        # Amber ring + center dot signaling detected meeting
        r_out = size // 3 - 2
        r_in = size // 6
        draw.ellipse((cx - r_out, cy - r_out, cx + r_out, cy + r_out), outline=(245, 166, 35, 255), width=4)
        draw.ellipse((cx - r_in, cy - r_in, cx + r_in, cy + r_in), fill=(245, 166, 35, 255))
    else:
        # Idle: clean MeetNote blue dot
        r = size // 4 - 2
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(99, 140, 255, 255))

    return img


def _api_call(base_url: str, path: str, *, method: str = "GET", payload: Any | None = None, timeout: float = 10.0) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if "application/json" in resp.headers.get("content-type", "") else raw


def run_tray_app(*, open_browser: bool = True, enable_hotkeys: bool = True) -> None:
    """Launch the cross-platform MeetNote system tray / menu bar companion."""
    if not is_tray_available():
        raise RuntimeError(
            "System tray requires `pystray` and `pillow`. Install with: `uv sync --extra tray`"
        )

    import pystray  # type: ignore[import-not-found]

    from meetnote.cli import _ensure_daemon_running

    cfg = ConfigManager().load()
    base_url = cfg.server_url
    _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)

    if open_browser:
        webbrowser.open(base_url)

    # Optionally launch cross-platform global hotkeys inside the same tray process
    if enable_hotkeys and not sys.platform.startswith("linux"):
        try:
            from meetnote.hotkey import is_hotkey_available, run_hotkey_listener

            if is_hotkey_available():
                threading.Thread(
                    target=run_hotkey_listener,
                    daemon=True,
                    name="meetnote-tray-hotkeys",
                ).start()
        except Exception as exc:
            logger.debug("Optional tray hotkey listener skipped: %s", exc)

    snap = TraySnapshot()
    stop_event = threading.Event()
    icon_cache = {s: render_tray_icon(s) for s in ("idle", "in_meeting", "recording", "paused")}

    def refresh_snapshot() -> None:
        try:
            rec = _api_call(base_url, "/api/recording/status", timeout=3.0)
            snap.is_recording = bool(rec.get("is_recording", False))
            snap.is_paused = bool(rec.get("is_paused", False))
            snap.elapsed_seconds = float(rec.get("elapsed_seconds", 0.0))
            snap.title = rec.get("title")
        except Exception:
            pass
        try:
            det = _api_call(base_url, "/api/detector/status", timeout=3.0)
            snap.in_meeting = det.get("state") == "IN_MEETING"
            snap.meeting_provider = det.get("provider")
        except Exception:
            pass

    def on_toggle_record(icon: Any, _item: Any) -> None:
        try:
            _api_call(base_url, "/api/recording/toggle", method="POST", timeout=20.0)
            refresh_snapshot()
            sync_icon(icon)
        except Exception as exc:
            logger.warning("Tray toggle failed: %s", exc)

    def on_toggle_pause(icon: Any, _item: Any) -> None:
        try:
            _api_call(base_url, "/api/recording/toggle-pause", method="POST", timeout=10.0)
            refresh_snapshot()
            sync_icon(icon)
        except Exception as exc:
            logger.warning("Tray pause toggle failed: %s", exc)

    def on_bookmark(_icon: Any, _item: Any) -> None:
        try:
            _api_call(base_url, "/api/recording/bookmark", method="POST", payload={}, timeout=10.0)
        except Exception as exc:
            logger.warning("Tray bookmark failed: %s", exc)

    def on_open_ui(_icon: Any, _item: Any) -> None:
        try:
            _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)
            webbrowser.open(base_url)
        except Exception as exc:
            logger.warning("Tray open UI failed: %s", exc)

    def on_quit(icon: Any, _item: Any) -> None:
        stop_event.set()
        icon.stop()

    def build_menu():
        return pystray.Menu(
            pystray.MenuItem(lambda _i: snap.status_label, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda _i: "Stop Recording" if snap.is_recording else "Start Recording",
                on_toggle_record,
            ),
            pystray.MenuItem(
                lambda _i: "Resume Recording" if snap.is_paused else "Pause Recording",
                on_toggle_pause,
                enabled=lambda _i: snap.is_recording,
            ),
            pystray.MenuItem(
                "Bookmark Current Moment",
                on_bookmark,
                enabled=lambda _i: snap.is_recording,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open MeetNote", on_open_ui, default=True),
            pystray.MenuItem("Quit Tray", on_quit),
        )

    def sync_icon(icon: Any) -> None:
        try:
            icon.icon = icon_cache[snap.visual_state]
            icon.title = snap.tooltip
            icon.update_menu()
        except Exception:
            pass

    def poller(icon: Any) -> None:
        while not stop_event.is_set():
            prev = (snap.visual_state, int(snap.elapsed_seconds // 5), snap.meeting_provider)
            refresh_snapshot()
            curr = (snap.visual_state, int(snap.elapsed_seconds // 5), snap.meeting_provider)
            if curr != prev:
                sync_icon(icon)
            stop_event.wait(2.0)

    refresh_snapshot()
    tray = pystray.Icon(
        "MeetNote",
        icon=icon_cache[snap.visual_state],
        title=snap.tooltip,
        menu=build_menu(),
    )

    def _setup(icon: Any) -> None:
        icon.visible = True
        threading.Thread(target=poller, args=(icon,), daemon=True, name="meetnote-tray-poller").start()

    tray.run(setup=_setup)
