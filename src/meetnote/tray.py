"""
Cross-platform System Tray / Menu Bar companion (`meetnote tray`).

Gives non-technical Windows, macOS, and Linux desktop users a single clickable icon:
- Auto-starts the local MeetNote daemon
- Optionally runs the global hotkey listener in the same process (macOS/Windows/X11)
- Reflects live recording / paused / meeting-detected status
- Provides 1-click Start/Stop, Pause/Resume, Bookmark, Open Web GUI, and Quit
- Logs diagnostics cleanly to `<data_dir>/logs/tray.log` and detects Windows isolated desktops
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import time
import urllib.request
import webbrowser
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from meetnote.config import ConfigManager
from meetnote.models import format_timestamp

logger = logging.getLogger(__name__)


def is_tray_available() -> bool:
    return (
        importlib.util.find_spec("pystray") is not None
        and importlib.util.find_spec("PIL") is not None
    )


def configure_tray_logging(log_dir: Path, *, debug: bool = False) -> Path:
    """Attach a rotating file logger (and stderr handler in debug mode) for tray diagnostics."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "tray.log"
    level = logging.DEBUG if debug else logging.INFO

    root = logging.getLogger("meetnote")
    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(name)s: %(message)s")

    has_file = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == log_path
        for h in root.handlers
    )
    if not has_file:
        fh = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
        fh.setLevel(level)
        fh.setFormatter(fmt)
        root.addHandler(fh)

    if debug and not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        sh = logging.StreamHandler(sys.stderr)
        sh.setLevel(logging.DEBUG)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    return log_path


def check_windows_interactive_desktop() -> tuple[bool, str | None]:
    """
    On Windows, verify the taskbar shell window (`Shell_TrayWnd`) is reachable on the
    current Win32 desktop. Processes launched inside isolated/sandboxed desktops cannot
    register `Shell_NotifyIconW` tray icons or receive `WH_KEYBOARD_LL` global hotkeys.
    """
    if not sys.platform.startswith("win"):
        return True, None
    try:
        import ctypes

        hwnd = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)  # type: ignore[attr-defined]
        if not hwnd:
            return (
                False,
                "Windows taskbar ('Shell_TrayWnd') is not reachable on this desktop. "
                "Tray icons and global hotkeys require the interactive desktop (WinSta0\\Default). "
                "Launch MeetNote from your Desktop shortcut, Start Menu, or a normal Windows terminal.",
            )
    except Exception as exc:
        logger.debug("Shell_TrayWnd check skipped: %s", exc)
    return True, None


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


def run_tray_app(*, open_browser: bool = True, enable_hotkeys: bool = True, debug: bool = False) -> None:
    """Launch the cross-platform MeetNote system tray / menu bar companion."""
    if not is_tray_available():
        raise RuntimeError(
            "System tray requires `pystray` and `pillow`. Install with: `uv sync --extra tray`"
        )

    import pystray  # type: ignore[import-not-found]

    from meetnote.cli import _ensure_daemon_running

    cfg = ConfigManager().load()
    log_path = configure_tray_logging(cfg.data_path / "logs", debug=debug)
    logger.info("MeetNote tray starting (logs -> %s)", log_path)

    interactive_ok, desktop_warning = check_windows_interactive_desktop()
    if not interactive_ok and desktop_warning:
        logger.error(desktop_warning)
        print(f"WARNING: {desktop_warning}", file=sys.stderr, flush=True)

    base_url = cfg.server_url
    _ensure_daemon_running(base_url, cfg.server.host, cfg.server.port)

    if open_browser:
        webbrowser.open(base_url)

    # Optionally launch cross-platform global hotkeys inside the same tray process
    if enable_hotkeys and not sys.platform.startswith("linux"):
        try:
            from meetnote.hotkey import is_hotkey_available, run_hotkey_listener

            if is_hotkey_available():
                def _run_hk() -> None:
                    try:
                        run_hotkey_listener()
                    except Exception as exc:
                        logger.warning("Tray hotkey listener stopped with error: %s", exc)

                threading.Thread(
                    target=_run_hk,
                    daemon=True,
                    name="meetnote-tray-hotkeys",
                ).start()
            else:
                logger.info("pynput not installed; global hotkeys disabled in tray")
        except Exception as exc:
            logger.warning("Optional tray hotkey listener failed to start: %s", exc)

    snap = TraySnapshot()
    stop_event = threading.Event()
    icon_cache = {s: render_tray_icon(s) for s in ("idle", "in_meeting", "recording", "paused")}

    def apply_recording_payload(rec: dict[str, Any]) -> None:
        snap.is_recording = bool(rec.get("is_recording", False))
        snap.is_paused = bool(rec.get("is_paused", False))
        snap.elapsed_seconds = float(rec.get("elapsed_seconds", 0.0))
        snap.title = rec.get("title")

    def apply_detector_payload(det: dict[str, Any]) -> None:
        snap.in_meeting = det.get("state") == "IN_MEETING"
        snap.meeting_provider = det.get("provider")

    def refresh_snapshot() -> None:
        try:
            apply_recording_payload(_api_call(base_url, "/api/recording/status", timeout=3.0))
        except Exception as exc:
            logger.debug("Tray recording status poll error: %s", exc)
        try:
            apply_detector_payload(_api_call(base_url, "/api/detector/status", timeout=3.0))
        except Exception as exc:
            logger.debug("Tray detector status poll error: %s", exc)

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
        except Exception as exc:
            logger.warning("Tray icon sync failed: %s", exc)

    def sse_listener(icon: Any) -> None:
        """Subscribe to /api/events SSE stream for instant 0-poll icon & menu updates."""
        backoff = 1.0
        while not stop_event.is_set():
            try:
                req = urllib.request.Request(
                    f"{base_url}/api/events",
                    headers={"Accept": "text/event-stream"},
                )
                with urllib.request.urlopen(req, timeout=65.0) as resp:
                    backoff = 1.0
                    event_name = ""
                    for raw_line in resp:
                        if stop_event.is_set():
                            break
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                        if line.startswith("event:"):
                            event_name = line[6:].strip()
                        elif line.startswith("data:"):
                            data_str = line[5:].strip()
                            try:
                                payload = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            if event_name == "recording_status":
                                apply_recording_payload(payload)
                                sync_icon(icon)
                            elif event_name == "detector_status":
                                apply_detector_payload(payload)
                                sync_icon(icon)
                            elif event_name == "meeting_prompt":
                                snap.in_meeting = True
                                snap.meeting_provider = payload.get("provider")
                                sync_icon(icon)
            except Exception as exc:
                logger.debug("Tray SSE stream disconnected (%s); reconnecting in %.1fs", exc, backoff)
                refresh_snapshot()
                sync_icon(icon)
                stop_event.wait(backoff)
                backoff = min(15.0, backoff * 2.0)

    def local_timer_ticker(icon: Any) -> None:
        """Tick displayed elapsed time locally while recording without polling the daemon."""
        last_tick = time.monotonic()
        while not stop_event.is_set():
            stop_event.wait(5.0)
            now_m = time.monotonic()
            dt = now_m - last_tick
            last_tick = now_m
            if snap.is_recording and not snap.is_paused:
                snap.elapsed_seconds += dt
                sync_icon(icon)

    refresh_snapshot()
    tray = pystray.Icon(
        "MeetNote",
        icon=icon_cache[snap.visual_state],
        title=snap.tooltip,
        menu=build_menu(),
    )

    def _setup(icon: Any) -> None:
        icon.visible = True
        logger.info("Tray icon visible=%s (state=%s)", icon.visible, snap.visual_state)
        threading.Thread(target=sse_listener, args=(icon,), daemon=True, name="meetnote-tray-sse").start()
        threading.Thread(target=local_timer_ticker, args=(icon,), daemon=True, name="meetnote-tray-ticker").start()

    tray.run(setup=_setup)
