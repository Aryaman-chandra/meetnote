"""Unit & integration tests for the local deterministic meeting detector."""

from __future__ import annotations

import ipaddress
import json
import struct
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meetnote.config import AppConfig, ConfigManager, DetectorConfig
from meetnote.detector.base import (
    Detector,
    MeetingSignal,
    PresenceState,
    SignalTier,
    UDPSocketEntry,
)
from meetnote.detector.detectors import (
    MediaSessionFallbackDetector,
    NetworkCIDRDetector,
    WindowsCapabilityDetector,
    ZoomProcessDetector,
    parse_pactl_audio_clients,
)
from meetnote.detector.manager import MeetingDetectorManager
from meetnote.detector.prompt import ActivePromptHandle
from meetnote.detector.sockets import parse_macos_lsof_udp, parse_proc_net_udp_text
from meetnote.detector.state_machine import MeetingStateMachine
from meetnote.detector.windows_telemetry import (
    WindowsActiveDeviceUsage,
    normalize_consent_key_to_stem,
)
from meetnote.mcp_server import create_mcp_server
from meetnote.server import create_app
from meetnote.service import MeetNoteService


def _encode_linux_ipv4_hex(ip_str: str) -> str:
    packed = ipaddress.IPv4Address(ip_str).packed
    val = struct.unpack(">I", packed)[0]
    raw = struct.pack("<I" if sys.byteorder == "little" else ">I", val)
    return raw.hex().upper()


def _encode_linux_ipv6_hex(ip_str: str) -> str:
    packed = ipaddress.IPv6Address(ip_str).packed
    words = struct.unpack(">4I", packed)
    raw = struct.pack("<4I" if sys.byteorder == "little" else ">4I", *words)
    return raw.hex().upper()


def test_linux_proc_net_udp_and_udp6_parsing() -> None:
    meet_v4_hex = _encode_linux_ipv4_hex("74.125.250.12")
    loopback_hex = _encode_linux_ipv4_hex("127.0.0.1")
    port_19305 = f"{19305:04X}"
    port_53 = f"{53:04X}"

    proc_udp = (
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        f"   0: 00000000:D204 {meet_v4_hex}:{port_19305} 01 00000000:00000000 00:00000000 00000000  1000 0 99001\n"
        f"   1: 00000000:1234 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000 0 99002\n"
        f"   2: 0100007F:9999 {loopback_hex}:{port_53} 01 00000000:00000000 00:00000000 00000000  1000 0 99003\n"
    )
    v4_entries = parse_proc_net_udp_text(proc_udp, ipv6=False)
    assert len(v4_entries) == 1
    assert v4_entries[0].remote_ip == "74.125.250.12"
    assert v4_entries[0].remote_port == 19305
    assert v4_entries[0].inode == 99001

    # Dual-stack browser IPv4-mapped IPv6 socket (::ffff:142.250.82.44:19302)
    mapped_hex = _encode_linux_ipv6_hex("::ffff:142.250.82.44")
    proc_udp6 = (
        "  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        f"   0: 00000000000000000000000000000000:C001 {mapped_hex}:{19302:04X} 01 00000000:00000000 00:00000000 00000000  1000 0 88001\n"
    )
    v6_entries = parse_proc_net_udp_text(proc_udp6, ipv6=True)
    assert len(v6_entries) == 1
    assert v6_entries[0].remote_ip == "142.250.82.44"
    assert v6_entries[0].remote_port == 19302


def test_macos_lsof_udp_parser() -> None:
    sample = "\n".join(
        [
            "p1234",
            "cGoogle Chrome",
            "n192.168.1.5:55123->74.125.250.9:19305",
            "n*:5353",
            "p4567",
            "cDiscord",
            "n[fe80::1]:50001->[2001:4860:4864:5::10]:19302",
        ]
    )
    entries = parse_macos_lsof_udp(sample)
    assert len(entries) == 2
    assert entries[0].remote_ip == "74.125.250.9"
    assert entries[0].remote_port == 19305
    assert entries[0].pid == 1234
    assert entries[1].remote_ip == "2001:4860:4864:5::10"
    assert entries[1].remote_port == 19302


def test_network_cidr_detector_platforms_and_no_false_positives() -> None:
    # 1. Generic QUIC/YouTube traffic on port 443 in Google's IP range must NOT match!
    det_youtube = NetworkCIDRDetector(
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="142.250.82.10", remote_port=443, pid=100, process_name="chrome"),
            UDPSocketEntry(remote_ip="8.8.8.8", remote_port=53, pid=100, process_name="chrome"),
        ]
    )
    assert det_youtube.detect() == []

    # 2. Google Meet, Teams, Zoom, Slack Huddle, and Discord all match deterministically
    det_all = NetworkCIDRDetector(
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="74.125.250.42", remote_port=19305, pid=200, process_name="chrome"),
            UDPSocketEntry(remote_ip="52.114.12.8", remote_port=3480, pid=201, process_name="teams"),
            UDPSocketEntry(remote_ip="144.195.22.5", remote_port=8801, pid=202, process_name="zoom"),
            UDPSocketEntry(remote_ip="99.77.130.5", remote_port=3478, pid=203, process_name="slack"),
            UDPSocketEntry(remote_ip="66.22.244.10", remote_port=50012, pid=204, process_name="Discord"),
        ]
    )
    signals = det_all.detect()
    providers = {s.provider for s in signals}
    assert providers == {"Google Meet", "Microsoft Teams", "Zoom", "Slack Huddle", "Discord"}


def test_zoom_process_invariant_and_fallback_detector() -> None:
    # Lobby only (no CptHost) -> idle
    assert ZoomProcessDetector(proc_reader=lambda: {100: "zoom", 101: "firefox"}).detect() == []
    # Active Zoom meeting -> CptHost spawns
    z_sigs = ZoomProcessDetector(proc_reader=lambda: {100: "zoom", 102: "CptHost.exe"}).detect()
    assert len(z_sigs) == 1
    assert z_sigs[0].provider == "Zoom"
    assert z_sigs[0].tier == SignalTier.NATIVE_INVARIANT

    # Fallback detector: parses pactl streams and detects unlisted platform (e.g. Jitsi in Firefox)
    sample_so = """
Source Output #42
    Corked: no
    Properties:
        application.name = "Firefox"
        application.process.id = "9001"
        application.process.binary = "firefox"
"""
    parsed = parse_pactl_audio_clients(sample_so)
    assert parsed[0]["binary"] == "firefox"
    assert parsed[0]["corked"] == "no"

    fb = MediaSessionFallbackDetector(
        duplex_reader=lambda excluded: [(9001, "firefox"), (9999, "audacity")]
    )
    sigs = fb.detect(excluded_pids={1234})
    assert len(sigs) == 1
    assert sigs[0].provider == "Meeting (firefox)"
    assert sigs[0].tier == SignalTier.MEDIA_FALLBACK


def test_state_machine_5s_enter_and_10s_exit_debounce() -> None:
    sm = MeetingStateMachine(enter_debounce_seconds=5.0, exit_debounce_seconds=10.0)
    sig = [MeetingSignal(provider="Google Meet", tier=SignalTier.NETWORK_CIDR, reason="test")]

    # Brief 3s blip -> stays IDLE
    assert not sm.update(sig, now=0.0).changed
    assert not sm.update(sig, now=3.0).changed
    assert sm.state == PresenceState.IDLE
    assert not sm.update([], now=4.0).changed  # Resets timer

    # Sustained 5s -> transitions to IN_MEETING
    assert not sm.update(sig, now=10.0).changed
    assert not sm.update(sig, now=13.0).changed
    tr_enter = sm.update(sig, now=15.0)
    assert tr_enter.changed
    assert tr_enter.new_state == PresenceState.IN_MEETING
    assert tr_enter.provider == "Google Meet"

    # Brief 6s dropout -> stays IN_MEETING
    assert not sm.update([], now=20.0).changed
    assert not sm.update([], now=26.0).changed
    assert sm.state == PresenceState.IN_MEETING
    assert not sm.update(sig, now=27.0).changed  # Resets exit timer

    # Sustained 10s absence -> transitions to IDLE
    assert not sm.update([], now=30.0).changed
    assert not sm.update([], now=39.0).changed
    tr_exit = sm.update([], now=40.0)
    assert tr_exit.changed
    assert tr_exit.new_state == PresenceState.IDLE


class _ToggleableDetector(Detector):
    name = "toggleable"
    tier = SignalTier.NETWORK_CIDR

    def __init__(self) -> None:
        self.active = False

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        if not self.active:
            return []
        return [MeetingSignal(provider="Google Meet", tier=self.tier, reason="UDP 19305")]


def test_keybinding_priority_and_confirmation_popup_lifecycle() -> None:
    det = _ToggleableDetector()
    recording = {"active": False, "starts": [], "stops": 0}
    prompts_shown: list[str] = []

    def fake_prompt(provider, *, on_confirm, on_dismiss, timeout_sec=25):
        prompts_shown.append(provider)
        return ActivePromptHandle()

    mgr = MeetingDetectorManager(
        DetectorConfig(
            enabled=True,
            mode="prompt",
            enter_debounce_seconds=5.0,
            exit_debounce_seconds=10.0,
            auto_stop_on_meeting_end=True,
        ),
        detectors=[det],
        get_recording_active=lambda: recording["active"],
        on_start_recording=lambda title: (recording.update({"active": True}), recording["starts"].append(title)),
        on_stop_recording=lambda: (recording.update({"active": False, "stops": recording["stops"] + 1})),
        prompt_launcher=fake_prompt,
    )

    # 1. Meeting starts -> after 5s debounce, popup fires ONCE
    det.active = True
    mgr.poll_once(now=0.0)
    st = mgr.poll_once(now=5.0)
    assert st.state == PresenceState.IN_MEETING
    assert st.prompt_pending is True
    assert prompts_shown == ["Google Meet"]

    # 2. User confirms popup -> recording starts
    assert mgr.confirm_prompt() is True
    assert recording["active"] is True
    assert mgr.status().recording_source == "detector_confirmed"

    # 3. User presses keybinding to STOP -> stops immediately & suppresses re-prompting for rest of meeting!
    recording["active"] = False
    mgr.notify_manual_stop()
    st_after_stop = mgr.poll_once(now=10.0)
    assert st_after_stop.manual_override_active is True
    assert st_after_stop.prompt_pending is False
    assert len(prompts_shown) == 1  # NEVER re-prompts during same meeting!

    # 4. Meeting ends (10s absent) -> suppression resets cleanly for NEXT meeting
    det.active = False
    mgr.poll_once(now=20.0)
    st_idle = mgr.poll_once(now=30.0)
    assert st_idle.state == PresenceState.IDLE
    assert st_idle.manual_override_active is False

    # 5. Next meeting: user starts recording MANUALLY via keybinding -> detector NEVER prompts on start,
    #    and when meeting ends, it NEVER force-stops — it prompts "Meeting ended — stop recording?" instead!
    end_prompts_shown: list[str] = []
    mgr._end_prompt_launcher = lambda provider, *, on_stop, on_keep, timeout_sec=25: (
        end_prompts_shown.append(provider),
        ActivePromptHandle(),
    )[1]

    recording["active"] = True
    mgr.notify_manual_start()
    det.active = True
    mgr.poll_once(now=40.0)
    mgr.poll_once(now=45.0)
    assert len(prompts_shown) == 1  # No start popup because user is already recording manually
    det.active = False
    mgr.poll_once(now=50.0)
    st_end = mgr.poll_once(now=60.0)
    assert recording["active"] is True  # Manual recording is NEVER force-stopped!
    assert st_end.stop_prompt_pending is True
    assert end_prompts_shown == ["Google Meet"]

    # Confirming the end popup stops & saves the recording cleanly
    assert mgr.confirm_stop_prompt() is True
    assert recording["active"] is False
    assert recording["stops"] == 1
    assert mgr.status().stop_prompt_pending is False


def test_meeting_end_auto_stop_and_prompt_modes() -> None:
    # A. Detector-confirmed recording + on_meeting_end="auto_stop" -> stops automatically on IN_MEETING -> IDLE
    det = _ToggleableDetector()
    rec = {"active": False, "stops": 0}
    mgr_auto = MeetingDetectorManager(
        DetectorConfig(
            enabled=True,
            mode="prompt",
            on_meeting_end="auto_stop",
            enter_debounce_seconds=5.0,
            exit_debounce_seconds=10.0,
        ),
        detectors=[det],
        get_recording_active=lambda: rec["active"],
        on_start_recording=lambda _t: rec.update({"active": True}),
        on_stop_recording=lambda: rec.update({"active": False, "stops": rec["stops"] + 1}),
        prompt_launcher=lambda *_a, **_kw: ActivePromptHandle(),
        end_prompt_launcher=lambda *_a, **_kw: ActivePromptHandle(),
    )
    det.active = True
    mgr_auto.poll_once(now=0.0)
    mgr_auto.poll_once(now=5.0)
    mgr_auto.confirm_prompt()
    assert rec["active"] is True

    det.active = False
    mgr_auto.poll_once(now=10.0)
    st = mgr_auto.poll_once(now=20.0)
    assert st.state == PresenceState.IDLE
    assert rec["active"] is False
    assert rec["stops"] == 1

    # B. Detector-confirmed recording + on_meeting_end="prompt" -> asks user instead of auto-stopping
    rec2 = {"active": False, "stops": 0}
    end_prompts: list[str] = []
    mgr_prompt = MeetingDetectorManager(
        DetectorConfig(
            enabled=True,
            mode="prompt",
            on_meeting_end="prompt",
            enter_debounce_seconds=5.0,
            exit_debounce_seconds=10.0,
        ),
        detectors=[det],
        get_recording_active=lambda: rec2["active"],
        on_start_recording=lambda _t: rec2.update({"active": True}),
        on_stop_recording=lambda: rec2.update({"active": False, "stops": rec2["stops"] + 1}),
        prompt_launcher=lambda *_a, **_kw: ActivePromptHandle(),
        end_prompt_launcher=lambda p, **_kw: (end_prompts.append(p), ActivePromptHandle())[1],
    )
    det.active = True
    mgr_prompt.poll_once(now=0.0)
    mgr_prompt.poll_once(now=5.0)
    mgr_prompt.confirm_prompt()
    det.active = False
    mgr_prompt.poll_once(now=10.0)
    st2 = mgr_prompt.poll_once(now=20.0)
    assert st2.state == PresenceState.IDLE
    assert st2.stop_prompt_pending is True
    assert rec2["active"] is True  # Waits for user confirmation
    assert end_prompts == ["Google Meet"]
    mgr_prompt.keep_recording_prompt()
    assert mgr_prompt.status().stop_prompt_pending is False
    assert rec2["active"] is True


@pytest.mark.asyncio
async def test_detector_rest_api_and_mcp_tool(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(path=tmp_path / "config.toml")
    cfg = AppConfig(data_dir=str(tmp_path / "data"))
    cfg.detector.enabled = False  # Don't run live background loop during unit test
    cfg_mgr.save(cfg)

    svc = MeetNoteService(cfg_mgr)
    app = create_app(svc)
    client = TestClient(app)

    r = client.get("/api/detector/status")
    assert r.status_code == 200
    assert r.json()["state"] == "IDLE"

    r_bad = client.post("/api/detector/respond", json={"action": "invalid"})
    assert r_bad.status_code == 400

    r_dis = client.post("/api/detector/respond", json={"action": "dismiss"})
    assert r_dis.status_code == 200
    assert r_dis.json()["prompt_dismissed_for_session"] is True

    mcp = create_mcp_server(service=svc)
    res = await mcp.call_tool("get_meeting_detection_status", {})
    payload = json.loads(res.content[0].text)
    assert payload["state"] == "IDLE"


def test_windows_capability_detector_browsers_native_and_self_exclusion() -> None:
    assert (
        normalize_consent_key_to_stem(
            "C:#Program Files#Google#Chrome#Application#chrome.exe", is_packaged=False
        )
        == "chrome"
    )
    assert normalize_consent_key_to_stem("MSTeams_8wekyb3d8bbwe", is_packaged=True) == "msteams"

    usages = [
        # MeetNote's own python/ffmpeg must be ignored
        WindowsActiveDeviceUsage(
            capability="microphone",
            raw_key="C:#Users#me#AppData#Roaming#uv#tools#meetnote#Scripts#python.exe",
            app_stem="python",
            is_packaged=False,
            started_at_filetime=133000000000000000,
        ),
        # Local non-comm recorder (Audacity) must be ignored
        WindowsActiveDeviceUsage(
            capability="microphone",
            raw_key="C:#Program Files#Audacity#audacity.exe",
            app_stem="audacity",
            is_packaged=False,
            started_at_filetime=133000000000000000,
        ),
        # Active Google Meet in Chrome
        WindowsActiveDeviceUsage(
            capability="microphone",
            raw_key="C:#Program Files#Google#Chrome#Application#chrome.exe",
            app_stem="chrome",
            is_packaged=False,
            started_at_filetime=133000000000000000,
        ),
        # Active New Microsoft Teams (MSIX)
        WindowsActiveDeviceUsage(
            capability="microphone",
            raw_key="MSTeams_8wekyb3d8bbwe",
            app_stem="msteams",
            is_packaged=True,
            started_at_filetime=133000000000000000,
        ),
    ]
    det = WindowsCapabilityDetector(
        usage_reader=lambda: usages,
        title_reader=lambda: ["Meet - abc-defg-hij - Google Chrome", "Notepad"],
    )
    sigs = det.detect()
    providers = {s.provider for s in sigs}
    assert providers == {"Google Meet", "Microsoft Teams"}
    assert all(s.tier == SignalTier.NATIVE_INVARIANT for s in sigs)

    # Unlisted browser platform (no known title keyword) -> falls back to "Meeting (Edge)"
    det_unlisted = WindowsCapabilityDetector(
        usage_reader=lambda: [
            WindowsActiveDeviceUsage(
                capability="microphone",
                raw_key="C:#Program Files (x86)#Microsoft#Edge#Application#msedge.exe",
                app_stem="msedge",
                is_packaged=False,
                started_at_filetime=133000000000000000,
            )
        ],
        title_reader=lambda: ["Internal Company Portal - Microsoft Edge"],
    )
    sigs2 = det_unlisted.detect()
    assert len(sigs2) == 1
    assert sigs2[0].provider == "Meeting (Edge)"

    # General-case Windows heuristic: unknown desktop app holding BOTH mic + webcam matches,
    # while creative tools like OBS holding both are ignored
    det_general = WindowsCapabilityDetector(
        usage_reader=lambda: [
            WindowsActiveDeviceUsage("microphone", "C:#Apps#customcall.exe", "customcall", False, 100),
            WindowsActiveDeviceUsage("webcam", "C:#Apps#customcall.exe", "customcall", False, 100),
            WindowsActiveDeviceUsage("microphone", "C:#Apps#obs64.exe", "obs64", False, 100),
            WindowsActiveDeviceUsage("webcam", "C:#Apps#obs64.exe", "obs64", False, 100),
        ],
        title_reader=lambda: [],
    )
    sigs3 = det_general.detect()
    assert len(sigs3) == 1
    assert sigs3[0].provider == "Meeting (customcall)"


def test_general_case_heuristics_listen_only_webrtc_and_no_youtube_fp() -> None:
    # 1. Webex Tier 1 CIDR matches deterministically
    webex_det = NetworkCIDRDetector(
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="170.72.10.25", remote_port=9000, pid=500, process_name="webex")
        ]
    )
    assert [s.provider for s in webex_det.detect()] == ["Webex"]

    # 2. YouTube in Chrome: active speaker + UDP 443 (QUIC) must NOT trigger a false positive!
    det_yt = MediaSessionFallbackDetector(
        stream_reader=lambda _ex: ([], [(1001, "chrome", "Google Chrome")]),
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="142.250.82.10", remote_port=443, pid=1001, process_name="chrome")
        ],
    )
    assert det_yt.detect() == []

    # 3. Listen-only webinar on an unlisted WebRTC platform (e.g. LiveKit / Jitsi on UDP 10000):
    #    Chrome active speaker + remote non-443 UDP media socket -> DETECTED!
    det_listen_only = MediaSessionFallbackDetector(
        stream_reader=lambda _ex: ([], [(1002, "chrome", "Google Chrome")]),
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="203.0.113.55", remote_port=10000, pid=1002, process_name="chrome")
        ],
    )
    lo_sigs = det_listen_only.detect()
    assert len(lo_sigs) == 1
    assert lo_sigs[0].provider == "WebRTC Call (Google Chrome)"

    # 4. Unlisted desktop app (full-duplex mic + speaker) -> DETECTED even without hardcoded name!
    det_custom_duplex = MediaSessionFallbackDetector(
        stream_reader=lambda _ex: (
            [(2001, "acme-call", "Acme Call")],
            [(2001, "acme-call", "Acme Call")],
        ),
        socket_reader=lambda resolve_pids=False: [],
    )
    dup_sigs = det_custom_duplex.detect()
    assert len(dup_sigs) == 1
    assert dup_sigs[0].provider == "Meeting (Acme Call)"

    # 5. Active mic + remote STUN/UDP media flow before remote speaks -> DETECTED!
    det_mic_udp = MediaSessionFallbackDetector(
        stream_reader=lambda _ex: ([(3001, "voip-app", "VoIP App")], []),
        socket_reader=lambda resolve_pids=False: [
            UDPSocketEntry(remote_ip="198.51.100.20", remote_port=3478, pid=3001, process_name="voip-app")
        ],
    )
    mu_sigs = det_mic_udp.detect()
    assert len(mu_sigs) == 1
    assert mu_sigs[0].provider == "Meeting (VoIP App)"


def test_adaptive_polling_tightens_on_candidate_and_in_meeting() -> None:
    det = _ToggleableDetector()
    mgr = MeetingDetectorManager(
        DetectorConfig(
            enabled=True,
            mode="passive",
            poll_interval_seconds=2.0,
            idle_poll_interval_seconds=6.0,
            enter_debounce_seconds=5.0,
            exit_debounce_seconds=10.0,
        ),
        detectors=[det],
        get_recording_active=lambda: False,
        on_start_recording=lambda _t: None,
        on_stop_recording=lambda: None,
    )
    # Cleanly IDLE -> relaxed 6.0s poll
    assert mgr._next_poll_delay() == 6.0

    # Candidate signal starts debouncing -> tightens immediately to 2.0s
    det.active = True
    mgr.poll_once(now=0.0)
    assert mgr._next_poll_delay() == 2.0

    # Confirmed IN_MEETING -> stays responsive at 2.0s
    mgr.poll_once(now=5.0)
    assert mgr._next_poll_delay() == 2.0

    # Exits to IDLE -> relaxes back to 6.0s
    det.active = False
    mgr.poll_once(now=10.0)
    mgr.poll_once(now=20.0)
    assert mgr._next_poll_delay() == 6.0
