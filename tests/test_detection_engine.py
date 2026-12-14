"""Sure-fire test suite for MeetNote's Universal Weighted Signal Fusion Detection Engine.

Covers:
1. Popular conferencing platforms (Google Meet, Microsoft Teams, Zoom, Slack Huddles,
   Cisco Webex, Discord, WhatsApp, FaceTime, Jitsi, Whereby, Gather) across Network CIDR,
   Native Process Invariants, Windows ConsentStore, macOS CoreAudio/CoreMediaIO,
   Linux PipeWire invariants, and Browser RTCPeerConnection push.
2. Universal platform-agnostic physical invariants (full-duplex audio, low-latency
   <=10ms audio quantum, media.role=Communication/phone, camera+audio co-activation
   for muted video calls, Bluetooth HFP/HSP hands-free profile switch).
3. Anti-false-positive guarantees (YouTube QUIC:443 + 18.75ms buffer, 10 browser tabs,
   Spotify/VLC, OBS Studio, MeetNote's own PIDs, Zoom lobby, solo camera preview).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meetnote.config import AppConfig, ConfigManager, DetectorConfig
from meetnote.detector.base import MeetingSignal, PresenceState, SignalTier, UDPSocketEntry
from meetnote.detector.detectors import (
    BrowserRTCSignalDetector,
    MediaSessionFallbackDetector,
    NetworkCIDRDetector,
    WindowsCapabilityDetector,
    ZoomProcessDetector,
)
from meetnote.detector.fusion import SignalFusionEngine
from meetnote.detector.macos_telemetry import (
    MacOSMediaSnapshot,
    MacOSMediaTelemetryDetector,
    classify_macos_telemetry,
)
from meetnote.detector.manager import MeetingDetectorManager
from meetnote.detector.pipewire import (
    PipeWireInvariantDetector,
    analyze_pipewire_nodes,
    parse_latency_ms,
)
from meetnote.detector.prompt import ActivePromptHandle
from meetnote.detector.state_machine import MeetingStateMachine
from meetnote.detector.windows_telemetry import WindowsActiveDeviceUsage
from meetnote.server import create_app
from meetnote.service import MeetNoteService


def _pw_node(
    *,
    media_class: str,
    state: str = "running",
    app_name: str = "",
    binary: str = "",
    pid: int | None = None,
    media_role: str = "",
    latency: str = "",
    node_name: str = "",
    bt_profile: str = "",
) -> dict:
    props: dict = {"media.class": media_class}
    if app_name:
        props["application.name"] = app_name
    if binary:
        props["application.process.binary"] = binary
    if pid is not None:
        props["application.process.id"] = pid
    if media_role:
        props["media.role"] = media_role
    if latency:
        props["node.latency"] = latency
    if node_name:
        props["node.name"] = node_name
    if bt_profile:
        props["api.bluez5.profile"] = bt_profile
    return {
        "type": "PipeWire:Interface:Node",
        "info": {"state": state, "props": props},
    }


# ---------------------------------------------------------------------------
# 1. Sure-Fire Popular Platform Matrix (Network Relay + Process + OS + Web)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("expected_provider", "socket_entry"),
    [
        ("Google Meet", UDPSocketEntry(remote_ip="74.125.250.45", remote_port=19305)),
        ("Google Meet", UDPSocketEntry(remote_ip="142.250.82.18", remote_port=19309)),
        ("Google Meet", UDPSocketEntry(remote_ip="2001:4860:4864:5::12", remote_port=19302)),
        ("Microsoft Teams", UDPSocketEntry(remote_ip="52.114.20.10", remote_port=3478)),
        ("Microsoft Teams", UDPSocketEntry(remote_ip="52.121.4.8", remote_port=3481)),
        ("Microsoft Teams", UDPSocketEntry(remote_ip="2603:1063:1::5", remote_port=3480)),
        ("Zoom", UDPSocketEntry(remote_ip="144.195.22.10", remote_port=8801)),
        ("Zoom", UDPSocketEntry(remote_ip="162.255.36.5", remote_port=8810)),
        ("Slack Huddle", UDPSocketEntry(remote_ip="99.77.140.20", remote_port=3478)),
        ("Slack Huddle", UDPSocketEntry(remote_ip="52.55.200.5", remote_port=22466)),
        ("Webex", UDPSocketEntry(remote_ip="170.72.5.10", remote_port=9000)),
        ("Webex", UDPSocketEntry(remote_ip="64.68.100.12", remote_port=5004)),
        (
            "Discord",
            UDPSocketEntry(remote_ip="162.159.130.10", remote_port=50007, pid=4001, process_name="Discord"),
        ),
        (
            "Discord",
            UDPSocketEntry(remote_ip="162.159.130.10", remote_port=51234, pid=4002, process_name="vesktop"),
        ),
    ],
)
def test_sure_fire_popular_platforms_network_relay(
    expected_provider: str,
    socket_entry: UDPSocketEntry,
) -> None:
    det = NetworkCIDRDetector(socket_reader=lambda resolve_pids=False: [socket_entry])
    sm = MeetingStateMachine(enter_debounce_seconds=5.0, exit_debounce_seconds=10.0)

    sigs = det.detect()
    assert len(sigs) == 1
    assert sigs[0].provider == expected_provider
    assert sigs[0].weight >= 0.90

    tr0 = sm.update(sigs, now=0.0)
    assert tr0.changed is False
    tr5 = sm.update(sigs, now=5.0)
    assert tr5.changed is True
    assert tr5.new_state == PresenceState.IN_MEETING
    assert tr5.provider == expected_provider
    assert tr5.confidence >= 0.80


@pytest.mark.parametrize(
    ("origin", "expected_provider"),
    [
        ("https://meet.google.com/abc-defg-hij", "Google Meet"),
        ("https://teams.microsoft.com/v2/", "Microsoft Teams"),
        ("https://teams.live.com/meet/123", "Microsoft Teams"),
        ("https://us05web.zoom.us/wc/join/12345", "Zoom"),
        ("https://app.slack.com/huddle/T123/C456", "Slack Huddle"),
        ("https://discord.com/channels/1/2", "Discord"),
        ("https://acme.webex.com/meet/room", "Webex"),
        ("https://meet.jit.si/ArchitectureSync", "Jitsi Meet"),
        ("https://whereby.com/team-room", "Whereby"),
        ("https://app.gather.town/app/office", "Gather"),
        ("https://web.whatsapp.com/", "WhatsApp Call"),
        ("https://call.custom-startup.internal/room/42", "Web Call (call.custom-startup.internal)"),
    ],
)
def test_sure_fire_browser_rtc_all_web_platforms_including_unlisted(
    origin: str,
    expected_provider: str,
) -> None:
    det = BrowserRTCSignalDetector(ttl_seconds=15.0)
    det.ingest(active=True, origin=origin, has_audio=True, has_video=False, ice_state="connected", now=100.0)

    sigs = det.detect(now=102.0)
    assert len(sigs) == 1
    assert sigs[0].provider == expected_provider
    assert sigs[0].tier == SignalTier.BROWSER_RTC
    assert sigs[0].weight == 1.0

    # Expires cleanly after TTL
    assert det.detect(now=116.0) == []


@pytest.mark.parametrize(
    ("app_stem", "window_titles", "expected_provider"),
    [
        ("chrome", ["Meet - xyz-abcd-efg - Google Chrome"], "Google Meet"),
        ("msedge", ["Weekly Standup | Microsoft Teams - Edge"], "Microsoft Teams"),
        ("msteams", [], "Microsoft Teams"),
        ("zoom", [], "Zoom"),
        ("slack", [], "Slack Huddle"),
        ("discord", [], "Discord"),
        ("ciscocollabhost", [], "Webex"),
        ("5319275a.whatsappdesktop", [], "WhatsApp Call"),
        ("firefox", ["Jitsi Meet - Sprint Review"], "Jitsi Meet"),
    ],
)
def test_sure_fire_windows_popular_platforms(
    app_stem: str,
    window_titles: list[str],
    expected_provider: str,
) -> None:
    usage = WindowsActiveDeviceUsage(
        capability="microphone",
        raw_key=app_stem,
        app_stem=app_stem,
        is_packaged="." in app_stem,
        started_at_filetime=1,
    )
    det = WindowsCapabilityDetector(
        usage_reader=lambda: [usage],
        title_reader=lambda: window_titles,
    )
    sigs = det.detect()
    decision = SignalFusionEngine().evaluate(sigs)
    assert decision.is_meeting is True
    assert decision.primary is not None
    assert decision.primary.provider == expected_provider


def test_sure_fire_zoom_process_invariant_vs_lobby() -> None:
    # Lobby only (zoom running, NO cpthost) -> IDLE
    lobby_det = ZoomProcessDetector(proc_reader=lambda: {101: "zoom", 102: "ZoomWebviewHost"})
    assert lobby_det.detect() == []

    # Active call on Linux/macOS (`cpthost`) and Windows (`CptHost.exe`)
    for proc_name in ("cpthost", "CptHost.exe"):
        call_det = ZoomProcessDetector(proc_reader=lambda n=proc_name: {101: "zoom", 202: n})
        sigs = call_det.detect()
        assert len(sigs) == 1
        assert sigs[0].provider == "Zoom"
        assert SignalFusionEngine().evaluate(sigs).is_meeting is True


# ---------------------------------------------------------------------------
# 2. Universal Platform-Agnostic Invariants (PipeWire + macOS + Fusion)
# ---------------------------------------------------------------------------
def test_pipewire_universal_invariants_unlisted_and_muted_calls() -> None:
    assert parse_latency_ms("480/48000") == 10.0
    assert parse_latency_ms("900/48000") == 18.75
    assert parse_latency_ms("bad") is None

    fusion = SignalFusionEngine(threshold=0.80)

    # A) Unlisted platform full-duplex (custom company WebRTC desktop app)
    nodes_duplex = [
        _pw_node(media_class="Stream/Input/Audio", app_name="Tuple", binary="tuple", pid=501),
        _pw_node(media_class="Stream/Output/Audio", app_name="Tuple", binary="tuple", pid=501, latency="480/48000"),
    ]
    dec_duplex = fusion.evaluate(analyze_pipewire_nodes(nodes_duplex))
    assert dec_duplex.is_meeting is True
    assert dec_duplex.score >= 0.85

    # B) Muted video call (NO mic stream! Hardware camera running + browser playback)
    nodes_muted_video = [
        _pw_node(
            media_class="Video/Source",
            media_role="Camera",
            node_name="v4l2_input.pci-0000_00_14.0-usb-0_5_1.0",
        ),
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name="Firefox",
            binary="firefox",
            pid=3162,
            latency="900/48000",
        ),
    ]
    dec_muted_video = fusion.evaluate(analyze_pipewire_nodes(nodes_muted_video))
    assert dec_muted_video.is_meeting is True
    assert dec_muted_video.score == 0.85

    # C) Listen-only low-latency conferencing stream (<=10ms quantum, no mic, no camera)
    nodes_low_lat = [
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name="Chromium",
            binary="chromium",
            pid=700,
            latency="480/48000",  # 10.0 ms conferencing quantum
        ),
    ]
    dec_low_lat = fusion.evaluate(analyze_pipewire_nodes(nodes_low_lat))
    assert dec_low_lat.is_meeting is True
    assert dec_low_lat.score == pytest.approx(0.95)  # 0.60 low_latency + 0.35 speaker_playback

    # D) Listen-only stream tagged media.role=Communication (even at higher latency)
    nodes_comm_role = [
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name="Slack",
            binary="slack",
            pid=710,
            media_role="Communication",
            latency="1024/48000",
        ),
    ]
    dec_comm = fusion.evaluate(analyze_pipewire_nodes(nodes_comm_role))
    assert dec_comm.is_meeting is True
    assert dec_comm.primary is not None
    assert dec_comm.primary.provider == "Slack Huddle"

    # E) Bluetooth HFP/HSP hands-free profile switch + browser speaker playback
    nodes_bt_hfp = [
        _pw_node(
            media_class="Audio/Sink",
            node_name="bluez_output.AA_BB_CC",
            bt_profile="headset-head-unit-msbc",
        ),
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name="Zen",
            binary="zen-bin",
            pid=720,
            latency="960/48000",
        ),
    ]
    dec_bt = fusion.evaluate(analyze_pipewire_nodes(nodes_bt_hfp))
    assert dec_bt.is_meeting is True
    assert dec_bt.score == pytest.approx(0.80)  # 0.45 bluetooth_hfp + 0.35 speaker_playback


def test_macos_native_coreaudio_and_coremediaio_invariants() -> None:
    fusion = SignalFusionEngine(threshold=0.80)

    # 1. Full-duplex FaceTime call
    ft = MacOSMediaSnapshot(
        mic_active=True,
        speaker_active=True,
        camera_active=False,
        output_buffer_frames=256,
        output_sample_rate=48000.0,
        running_processes=("FaceTime", "Finder"),
    )
    dec_ft = fusion.evaluate(classify_macos_telemetry(ft))
    assert dec_ft.is_meeting is True
    assert dec_ft.primary is not None
    assert dec_ft.primary.provider == "FaceTime"

    # 2. Muted video call on Zoom (camera + speaker active, even while MeetNote records!)
    muted_zoom = MacOSMediaSnapshot(
        mic_active=True,
        speaker_active=True,
        camera_active=True,
        output_buffer_frames=512,
        output_sample_rate=48000.0,
        running_processes=("zoom.us", "Safari"),
    )
    dec_zoom = fusion.evaluate(classify_macos_telemetry(muted_zoom, meetnote_recording_active=True))
    assert dec_zoom.is_meeting is True
    assert dec_zoom.primary is not None
    assert dec_zoom.primary.provider == "Zoom"

    # 3. Passive YouTube on Safari (512-frame / 10.67ms+ or 1024-frame / 21.3ms media buffer, no mic/cam) -> IDLE
    yt = MacOSMediaSnapshot(
        mic_active=False,
        speaker_active=True,
        camera_active=False,
        output_buffer_frames=1024,
        output_sample_rate=48000.0,
        running_processes=("Safari", "Finder"),
    )
    dec_yt = fusion.evaluate(classify_macos_telemetry(yt))
    assert dec_yt.is_meeting is False
    assert dec_yt.score == pytest.approx(0.35)

    # 4. Detector wrapper respects get_recording_active self-mic suppression
    det = MacOSMediaTelemetryDetector(
        snapshot_reader=lambda: MacOSMediaSnapshot(
            mic_active=True,
            speaker_active=True,
            camera_active=False,
            output_buffer_frames=1024,
            output_sample_rate=48000.0,
            running_processes=("Safari",),
        ),
        get_recording_active=lambda: True,
    )
    assert fusion.evaluate(det.detect()).is_meeting is False


# ---------------------------------------------------------------------------
# 3. Anti-False-Positive Guarantees & Provider Specificity Fusion
# ---------------------------------------------------------------------------
def test_anti_false_positives_youtube_spotify_obs_multitab_and_self_pids() -> None:
    fusion = SignalFusionEngine(threshold=0.80)

    # 1. Real-world Firefox YouTube playback (exact 900/48000 = 18.75ms quantum + suspended camera)
    yt_nodes = [
        _pw_node(
            media_class="Video/Source",
            state="suspended",
            media_role="Camera",
            node_name="v4l2_input.pci-0000_00_14.0-usb-0_5_1.0",
        ),
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name="Firefox",
            binary="firefox",
            pid=3162,
            latency="900/48000",
        ),
    ]
    dec_yt = fusion.evaluate(analyze_pipewire_nodes(yt_nodes))
    assert dec_yt.is_meeting is False
    assert dec_yt.score == pytest.approx(0.35)

    # 2. 10 simultaneous browser media tabs must NEVER sum speaker_playback 10x!
    ten_tabs = [
        _pw_node(
            media_class="Stream/Output/Audio",
            app_name=f"Chrome Tab {i}",
            binary="chrome",
            pid=4000 + i,
            latency="1024/48000",
        )
        for i in range(10)
    ]
    dec_tabs = fusion.evaluate(analyze_pipewire_nodes(ten_tabs))
    assert dec_tabs.is_meeting is False
    assert dec_tabs.score == pytest.approx(0.35)

    # 3. Spotify / VLC / OBS Studio (even with camera + mic + speaker!) -> completely ignored
    creative_nodes = [
        _pw_node(media_class="Stream/Input/Audio", app_name="OBS", binary="obs", pid=801),
        _pw_node(media_class="Stream/Output/Audio", app_name="OBS", binary="obs", pid=801, latency="256/48000"),
        _pw_node(media_class="Stream/Output/Audio", app_name="Spotify", binary="spotify", pid=802, latency="1024/48000"),
        _pw_node(media_class="Stream/Output/Audio", app_name="VLC", binary="vlc", pid=803, latency="1024/48000"),
    ]
    assert analyze_pipewire_nodes(creative_nodes) == []

    # 4. MeetNote's own capture PIDs excluded
    self_nodes = [
        _pw_node(media_class="Stream/Input/Audio", app_name="CustomRec", binary="customrec", pid=9999),
        _pw_node(media_class="Stream/Output/Audio", app_name="CustomRec", binary="customrec", pid=9999),
    ]
    assert analyze_pipewire_nodes(self_nodes, excluded_pids={9999}) == []

    # 5. Solo camera preview (camera running, NO audio playback) -> 0.45 < 0.80 -> IDLE
    solo_cam = [
        _pw_node(
            media_class="Video/Source",
            media_role="Camera",
            node_name="v4l2_input.usb0",
        ),
    ]
    dec_cam = fusion.evaluate(analyze_pipewire_nodes(solo_cam))
    assert dec_cam.is_meeting is False
    assert dec_cam.score == pytest.approx(0.45)


def test_signal_fusion_prefers_named_platform_and_deduplicates_overlap() -> None:
    fusion = SignalFusionEngine(threshold=0.80)

    # PipeWire + pactl both report generic full_duplex_audio in Firefox, AND Tier 1 reports Google Meet
    signals = [
        MeetingSignal(
            provider="Meeting (Firefox)",
            tier=SignalTier.OS_INVARIANT,
            kind="full_duplex_audio",
            weight=0.85,
            reason="PipeWire full-duplex",
            process_name="Firefox",
        ),
        MeetingSignal(
            provider="Meeting (Firefox)",
            tier=SignalTier.MEDIA_FALLBACK,
            kind="full_duplex_audio",
            weight=0.85,
            reason="pactl full-duplex",
            process_name="Firefox",
        ),
        MeetingSignal(
            provider="Google Meet",
            tier=SignalTier.NETWORK_CIDR,
            kind="network_relay",
            weight=0.95,
            reason="UDP 74.125.250.45:19305",
            remote_endpoint="74.125.250.45:19305",
        ),
    ]
    decision = fusion.evaluate(signals)
    assert decision.is_meeting is True
    assert decision.primary is not None
    assert decision.primary.provider == "Google Meet"
    assert decision.primary.tier == SignalTier.NETWORK_CIDR
    # full_duplex_audio counted ONCE (0.85) + network_relay (0.95) = 1.80 (not 2.65!)
    assert decision.score == pytest.approx(1.80)


def test_full_engine_rest_browser_signal_and_end_to_end_manager(tmp_path: Path) -> None:
    cfg = AppConfig(
        data_dir=str(tmp_path / "data"),
        detector=DetectorConfig(
            enabled=True,
            mode="prompt",
            enter_debounce_seconds=5.0,
            exit_debounce_seconds=10.0,
            fusion_threshold=0.80,
        ),
    )
    cfg_mgr = ConfigManager(tmp_path / "config.toml")
    cfg_mgr.save(cfg)
    svc = MeetNoteService(cfg_mgr)

    # Inject clean deterministic detectors (no host socket/PipeWire leakage)
    pw_nodes: list[dict] = []
    browser_rtc = BrowserRTCSignalDetector(ttl_seconds=30.0)
    svc.detector = MeetingDetectorManager(
        cfg.detector,
        detectors=[
            browser_rtc,
            PipeWireInvariantDetector(dump_reader=lambda: list(pw_nodes)),
            MediaSessionFallbackDetector(
                stream_reader=lambda _ex: ([], []),
                socket_reader=lambda resolve_pids=False: [],
            ),
        ],
        get_recording_active=lambda: False,
        on_start_recording=lambda _t: None,
        on_stop_recording=lambda: None,
        prompt_launcher=lambda *_a, **_k: ActivePromptHandle(),
    )
    svc.detector._browser_rtc = browser_rtc

    app = create_app(service=svc)
    client = TestClient(app)

    # Push a browser RTCPeerConnection event for an unlisted platform via REST
    r = client.post(
        "/api/detector/browser-signal",
        json={
            "active": True,
            "origin": "https://meet.jit.si/DesignReview",
            "has_audio": True,
            "has_video": True,
            "ice_state": "connected",
        },
    )
    assert r.status_code == 200

    # Poll at t=0 and t=5 -> enters IN_MEETING with Jitsi Meet and confidence >= 1.0
    st0 = svc.detector.poll_once(now=0.0)
    assert st0.state == PresenceState.IDLE
    assert st0.confidence == pytest.approx(1.0)

    st5 = svc.detector.poll_once(now=5.0)
    assert st5.state == PresenceState.IN_MEETING
    assert st5.provider == "Jitsi Meet"
    assert st5.confidence == pytest.approx(1.0)
    assert st5.threshold == pytest.approx(0.80)

    # Leave call via REST -> debounces exit after 10s
    r_off = client.post(
        "/api/detector/browser-signal",
        json={"active": False, "origin": "https://meet.jit.si/DesignReview"},
    )
    assert r_off.status_code == 200
    assert svc.detector.poll_once(now=10.0).state == PresenceState.IN_MEETING
    assert svc.detector.poll_once(now=20.1).state == PresenceState.IDLE
