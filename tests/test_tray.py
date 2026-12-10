"""Unit tests for the cross-platform System Tray / Menu Bar companion."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from meetnote.cli import build_parser
from meetnote.config import HotkeyConfig
from meetnote.hotkey import _AsyncActionDispatcher
from meetnote.platform.windows import WindowsPlatformBackend
from meetnote.tray import TraySnapshot, configure_tray_logging, render_tray_icon


def test_tray_snapshot_states_and_labels() -> None:
    s_idle = TraySnapshot()
    assert s_idle.visual_state == "idle"
    assert "Idle" in s_idle.status_label

    s_meet = TraySnapshot(in_meeting=True, meeting_provider="Google Meet")
    assert s_meet.visual_state == "in_meeting"
    assert "Google Meet" in s_meet.status_label
    assert "Google Meet" in s_meet.tooltip

    s_rec = TraySnapshot(is_recording=True, elapsed_seconds=125.0)
    assert s_rec.visual_state == "recording"
    assert "02:05" in s_rec.status_label

    s_paused = TraySnapshot(is_recording=True, is_paused=True, elapsed_seconds=65.0)
    assert s_paused.visual_state == "paused"
    assert "Paused" in s_paused.status_label
    assert "01:05" in s_paused.status_label


def test_tray_icon_rendering_all_states() -> None:
    pytest.importorskip("PIL")
    icons = {state: render_tray_icon(state, size=64) for state in ("idle", "in_meeting", "recording", "paused")}
    for _state, img in icons.items():
        assert img.size == (64, 64)
        assert img.mode == "RGBA"
    # Distinct states produce distinct rendered pixel buffers
    assert icons["idle"].tobytes() != icons["recording"].tobytes()
    assert icons["recording"].tobytes() != icons["paused"].tobytes()
    assert icons["idle"].tobytes() != icons["in_meeting"].tobytes()


def test_tray_cli_argument_parsing() -> None:
    parser = build_parser()
    args = parser.parse_args(["tray", "--no-browser", "--no-hotkeys", "--debug"])
    assert args.command == "tray"
    assert args.no_browser is True
    assert args.no_hotkeys is True
    assert args.debug is True


def test_async_hotkey_dispatcher_non_blocking_and_dedup() -> None:
    dispatcher = _AsyncActionDispatcher()
    started = threading.Event()
    release = threading.Event()
    runs = []

    def slow_action() -> None:
        started.set()
        runs.append(threading.current_thread().name)
        release.wait(timeout=2.0)

    t0 = time.monotonic()
    assert dispatcher.dispatch("toggle", slow_action) is True
    # Must return immediately (never blocks listener thread!)
    assert (time.monotonic() - t0) < 0.2
    assert started.wait(timeout=1.0)
    # Overlapping duplicate key event while in-flight is ignored
    assert dispatcher.dispatch("toggle", slow_action) is False
    release.set()
    time.sleep(0.05)
    assert len(runs) == 1
    assert runs[0] != threading.current_thread().name


def test_windows_hotkey_defaults_and_log_paths(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("meetnote.config.sys.platform", "win32")
    hk = HotkeyConfig()
    assert hk.toggle_recording == "<ctrl>+<alt>+r"
    assert hk.toggle_pause == "<ctrl>+<alt>+p"

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    win = WindowsPlatformBackend()
    assert win.daemon_log_path() == tmp_path / "MeetNote" / "logs" / "daemon.log"

    tray_log = configure_tray_logging(tmp_path / "logs", debug=False)
    assert tray_log == tmp_path / "logs" / "tray.log"
    assert tray_log.exists()
