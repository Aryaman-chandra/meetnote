"""Unit tests for the cross-platform System Tray / Menu Bar companion."""

from __future__ import annotations

import pytest

from meetnote.cli import build_parser
from meetnote.tray import TraySnapshot, render_tray_icon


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
    args = parser.parse_args(["tray", "--no-browser", "--no-hotkeys"])
    assert args.command == "tray"
    assert args.no_browser is True
    assert args.no_hotkeys is True
