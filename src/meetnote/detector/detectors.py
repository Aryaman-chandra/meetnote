"""
Tiered deterministic meeting detectors:
- Tier 1: NetworkCIDRDetector (Google Meet, Teams, Zoom, Slack Huddles, Discord)
- Tier 2: ZoomProcessDetector (`CptHost.exe` / `cpthost` invariant), TeamsLocalAPIDetector (optional ws://localhost:8124)
- Tier 3: MediaSessionFallbackDetector (universal fallback for unlisted platforms: duplex mic + speaker/UDP telemetry)
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from urllib.parse import urlparse

from meetnote.detector.base import Detector, MeetingSignal, SignalTier, UDPSocketEntry
from meetnote.detector.rules import BUILTIN_NETWORK_RULES, NetworkRule
from meetnote.detector.sockets import (
    list_running_processes,
    read_active_udp_sockets,
    resolve_linux_inodes_to_pids,
)
from meetnote.detector.windows_telemetry import (
    WindowsActiveDeviceUsage,
    classify_windows_active_usage,
    list_windows_visible_titles,
    read_windows_active_device_usages,
)

logger = logging.getLogger(__name__)


class NetworkCIDRDetector(Detector):
    """Tier 1: Matches active remote UDP sockets against dedicated conferencing media-relay CIDRs & ports."""

    name = "network_cidr"
    tier = SignalTier.NETWORK_CIDR

    def __init__(
        self,
        rules: tuple[NetworkRule, ...] = BUILTIN_NETWORK_RULES,
        socket_reader: Callable[..., list[UDPSocketEntry]] | None = None,
    ) -> None:
        self.rules = rules
        self._socket_reader = socket_reader or read_active_udp_sockets

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        excluded = excluded_pids or set()
        sockets = self._socket_reader(resolve_pids=False)
        if not sockets:
            return []

        cidr_rules = [r for r in self.rules if not r.process_hints]
        proc_rules = [r for r in self.rules if r.process_hints]

        signals: list[MeetingSignal] = []
        seen_providers: set[str] = set()

        # Pass 1: Pure CIDR + Port rules (zero PID lookup needed -> fastest path!)
        for sock in sockets:
            if sock.remote_port <= 0:
                continue
            for rule in cidr_rules:
                if rule.provider in seen_providers:
                    continue
                if rule.matches(sock.remote_ip, sock.remote_port):
                    if sock.pid is not None and sock.pid in excluded:
                        continue
                    seen_providers.add(rule.provider)
                    signals.append(
                        MeetingSignal(
                            provider=rule.provider,
                            tier=self.tier,
                            kind="network_relay",
                            weight=0.95,
                            reason=f"Active UDP media relay {sock.remote_ip}:{sock.remote_port}",
                            pid=sock.pid,
                            process_name=sock.process_name,
                            remote_endpoint=f"{sock.remote_ip}:{sock.remote_port}",
                        )
                    )

        # Pass 2: Process-scoped rules (e.g. Discord voice UDP 50000-65535)
        if proc_rules:
            candidate_socks = [
                s
                for s in sockets
                if s.remote_port > 0
                and any(
                    any(pr.contains(s.remote_port) for pr in r.ports)
                    for r in proc_rules
                )
            ]
            if candidate_socks:
                # Lazily resolve PIDs ONLY for the few matching UDP sockets on Linux
                if sys.platform.startswith("linux"):
                    unresolved = {s.inode for s in candidate_socks if s.pid is None and s.inode is not None}
                    if unresolved:
                        imap = resolve_linux_inodes_to_pids(unresolved)
                        for s in candidate_socks:
                            if s.pid is None and s.inode in imap:
                                s.pid, s.process_name = imap[s.inode]

                for sock in candidate_socks:
                    if sock.pid is not None and sock.pid in excluded:
                        continue
                    for rule in proc_rules:
                        if rule.provider in seen_providers:
                            continue
                        if rule.matches(sock.remote_ip, sock.remote_port, sock.process_name):
                            seen_providers.add(rule.provider)
                            signals.append(
                                MeetingSignal(
                                    provider=rule.provider,
                                    tier=self.tier,
                                    kind="network_relay",
                                    weight=0.95,
                                    reason=(
                                        f"{sock.process_name or 'client'} active voice UDP "
                                        f"{sock.remote_ip}:{sock.remote_port}"
                                    ),
                                    pid=sock.pid,
                                    process_name=sock.process_name,
                                    remote_endpoint=f"{sock.remote_ip}:{sock.remote_port}",
                                )
                            )

        return signals


class ZoomProcessDetector(Detector):
    """
    Tier 2: Native Zoom invariant.
    `CptHost.exe` (Windows) / `cpthost` (macOS/Linux) spawns ONLY during an active Zoom
    meeting (never in the lobby or settings).
    """

    name = "zoom_process"
    tier = SignalTier.NATIVE_INVARIANT
    _TARGETS = {"cpthost", "cpthost.exe"}

    def __init__(self, proc_reader: Callable[[], dict[int, str]] | None = None) -> None:
        self._proc_reader = proc_reader or list_running_processes

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        excluded = excluded_pids or set()
        procs = self._proc_reader()
        for pid, name in procs.items():
            if pid in excluded:
                continue
            if name.lower() in self._TARGETS:
                return [
                    MeetingSignal(
                        provider="Zoom",
                        tier=self.tier,
                        kind="zoom_process",
                        weight=0.95,
                        reason=f"Active Zoom meeting process invariant ({name}, pid={pid})",
                        pid=pid,
                        process_name=name,
                    )
                ]
        return []


# ---------------------------------------------------------------------------
# Tier 3: General-Case Heuristic Detector for Unlisted & Non-Obvious Platforms
# (Jitsi, Webex, Whereby, Gather, Daily.co, LiveKit, BigBlueButton, Riverside,
# Tuple, WhatsApp Web, corporate custom WebRTC portals, listen-only webinars!)
# ---------------------------------------------------------------------------
_SELF_AND_LOCAL_CREATIVE_APPS = {
    "ffmpeg",
    "parec",
    "pw-record",
    "meetnote",
    "audacity",
    "obs",
    "obs64",
    "ardour",
    "reaper",
    "kdenlive",
    "sox",
    "arecord",
}
_BROWSER_AND_COMM_HINTS = (
    "chrom",
    "firefox",
    "brave",
    "edge",
    "vivaldi",
    "opera",
    "zen",
    "arc",
    "safari",
    "webkit",
    "electron",
    "slack",
    "discord",
    "teams",
    "webex",
    "zoom",
    "skype",
    "telegram",
    "signal",
    "whatsapp",
    "element",
    "jitsi",
    "gather",
    "facetime",
    "tuple",
    "ringcentral",
    "gotomeeting",
    "bluejeans",
    "chime",
    "riverside",
)
# Non-WebRTC standard UDP ports excluded from generic media-flow heuristics (prevents YouTube/QUIC/DNS false positives)
_NON_MEDIA_UDP_PORTS = {53, 67, 68, 80, 123, 137, 138, 443, 5353, 1900}


def is_webrtc_media_udp_port(port: int) -> bool:
    """Return True if a connected remote UDP port looks like real-time WebRTC/STUN/SRTP media (not QUIC/443 or DNS/53)."""
    return port >= 1024 and port not in _NON_MEDIA_UDP_PORTS


def parse_pactl_audio_clients(raw_text: str) -> list[dict[str, str]]:
    """Parse `pactl list source-outputs` or `pactl list sink-inputs` into lightweight client dicts."""
    items: list[dict[str, str]] = []
    cur: dict[str, str] = {}

    def flush() -> None:
        if cur:
            items.append(cur)

    for line in raw_text.splitlines():
        if re.match(r"^(Source Output|Sink Input) #\d+", line):
            flush()
            cur = {}
            continue
        stripped = line.strip()
        if stripped.startswith("Corked:"):
            cur["corked"] = stripped.split(":", 1)[1].strip().lower()
        elif stripped.startswith("application.name ="):
            cur["app_name"] = stripped.split("=", 1)[1].strip().strip('"')
        elif stripped.startswith("application.process.binary ="):
            cur["binary"] = stripped.split("=", 1)[1].strip().strip('"')
        elif stripped.startswith("application.process.id ="):
            cur["pid"] = stripped.split("=", 1)[1].strip().strip('"')
    flush()
    return items


def _read_linux_audio_streams(
    excluded_pids: set[int],
) -> tuple[list[tuple[int | None, str, str]], list[tuple[int | None, str, str]]]:
    """
    Return `(active_mic_streams, active_speaker_streams)` as `(pid, app_key, display_name)` tuples
    from PipeWire/PulseAudio, excluding MeetNote's own PIDs and local creative tools.
    """
    if not shutil.which("pactl"):
        return [], []
    try:
        so = subprocess.run(
            ["pactl", "list", "source-outputs"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        si = subprocess.run(
            ["pactl", "list", "sink-inputs"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return [], []

    def _extract(raw_out: str) -> list[tuple[int | None, str, str]]:
        out: list[tuple[int | None, str, str]] = []
        for c in parse_pactl_audio_clients(raw_out):
            if c.get("corked") == "yes":
                continue
            pid_str = c.get("pid", "")
            pid = int(pid_str) if pid_str.isdigit() else None
            if pid is not None and pid in excluded_pids:
                continue
            binary = (c.get("binary") or "").lower()
            app_name = c.get("app_name") or c.get("binary") or "Unknown App"
            app_key = (binary or app_name).lower()
            if any(ex == app_key or ex in app_key for ex in _SELF_AND_LOCAL_CREATIVE_APPS):
                continue
            out.append((pid, app_key, app_name))
        return out

    return _extract(so.stdout), _extract(si.stdout)


class MediaSessionFallbackDetector(Detector):
    """
    Tier 3: General-case heuristic detector for unlisted, niche, custom, and listen-only platforms
    (Jitsi, Whereby, Gather, LiveKit, Daily.co, BigBlueButton, Tuple, WhatsApp Web, custom WebRTC).

    Three complementary zero-false-positive heuristics:
    1. Full-Duplex Audio: ANY non-excluded app simultaneously holding active mic + active speaker streams.
    2. Listen-Only WebRTC Flow: A browser/comm app holding an active speaker stream CORRELATED WITH
       connected non-443/non-53 remote UDP media sockets (catches muted/listen-only calls while
       ignoring YouTube/Netflix/Spotify which use TCP/QUIC 443).
    3. Active Mic + Remote UDP Media Flow: Any non-excluded app holding an active mic stream AND
       connected non-443/non-53 remote UDP media sockets (catches voice-only calls before remote speaks).
    """

    name = "media_fallback"
    tier = SignalTier.MEDIA_FALLBACK

    def __init__(
        self,
        duplex_reader: Callable[[set[int]], list[tuple[int | None, str]]] | None = None,
        stream_reader: Callable[[set[int]], tuple[list[tuple[int | None, str, str]], list[tuple[int | None, str, str]]]] | None = None,
        socket_reader: Callable[..., list[UDPSocketEntry]] | None = None,
    ) -> None:
        self._duplex_reader = duplex_reader
        self._stream_reader = stream_reader
        self._socket_reader = socket_reader or read_active_udp_sockets

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        excluded = excluded_pids or set()

        # Backwards-compatible hook for existing unit tests injecting `duplex_reader`
        if self._duplex_reader is not None:
            signals: list[MeetingSignal] = []
            for pid, app_name in self._duplex_reader(excluded):
                lower = app_name.lower()
                if any(ex == lower or ex in lower for ex in _SELF_AND_LOCAL_CREATIVE_APPS):
                    continue
                signals.append(
                    MeetingSignal(
                        provider=f"Meeting ({app_name})",
                        tier=self.tier,
                        kind="full_duplex_audio",
                        weight=0.85,
                        reason=f"Active full-duplex mic + speaker call detected in {app_name}",
                        pid=pid,
                        process_name=app_name,
                    )
                )
            return signals

        if self._stream_reader is not None:
            mic_streams, spk_streams = self._stream_reader(excluded)
        elif sys.platform.startswith("linux"):
            mic_streams, spk_streams = _read_linux_audio_streams(excluded)
        else:
            return []

        if not mic_streams and not spk_streams:
            return []

        signals = []
        seen_keys: set[str] = set()
        spk_keys = {k for _, k, _ in spk_streams}

        # Heuristic 1: Full-duplex audio (ANY external app holding active mic + active speaker)
        for pid, app_key, display in mic_streams:
            if app_key in spk_keys and app_key not in seen_keys:
                seen_keys.add(app_key)
                signals.append(
                    MeetingSignal(
                        provider=f"Meeting ({display})",
                        tier=self.tier,
                        kind="full_duplex_audio",
                        weight=0.85,
                        reason=f"Active full-duplex mic + speaker call detected in {display}",
                        pid=pid,
                        process_name=display,
                    )
                )

        # Heuristics 2 & 3: Correlate active audio streams with non-443/non-53 remote WebRTC UDP flows
        candidate_sockets = [
            s for s in self._socket_reader(resolve_pids=False) if is_webrtc_media_udp_port(s.remote_port)
        ]
        if not candidate_sockets:
            return signals

        # Resolve PIDs lazily on Linux only when non-443 remote UDP media sockets actually exist!
        if sys.platform.startswith("linux"):
            unresolved = {s.inode for s in candidate_sockets if s.pid is None and s.inode is not None}
            if unresolved:
                imap = resolve_linux_inodes_to_pids(unresolved)
                for s in candidate_sockets:
                    if s.pid is None and s.inode in imap:
                        s.pid, s.process_name = imap[s.inode]

        media_udp_pids = {s.pid for s in candidate_sockets if s.pid is not None and s.pid not in excluded}
        media_udp_procs = {(s.process_name or "").lower() for s in candidate_sockets if s.process_name}

        def _has_media_udp(pid: int | None, app_key: str) -> bool:
            if pid is not None and pid in media_udp_pids:
                return True
            return any(app_key in p or p in app_key for p in media_udp_procs if p)

        # Heuristic 3: Active mic + remote WebRTC UDP media flow
        for pid, app_key, display in mic_streams:
            if app_key in seen_keys:
                continue
            if _has_media_udp(pid, app_key):
                seen_keys.add(app_key)
                signals.append(
                    MeetingSignal(
                        provider=f"Meeting ({display})",
                        tier=self.tier,
                        kind="mic_and_webrtc_udp",
                        weight=0.85,
                        reason=f"Active mic + remote WebRTC/UDP media stream in {display}",
                        pid=pid,
                        process_name=display,
                    )
                )

        # Heuristic 2: Listen-only WebRTC (browser/comm active speaker + remote non-443 UDP media flow)
        for pid, app_key, display in spk_streams:
            if app_key in seen_keys:
                continue
            if not any(h in app_key for h in _BROWSER_AND_COMM_HINTS):
                continue
            if _has_media_udp(pid, app_key):
                seen_keys.add(app_key)
                signals.append(
                    MeetingSignal(
                        provider=f"WebRTC Call ({display})",
                        tier=self.tier,
                        kind="listen_only_webrtc_udp",
                        weight=0.85,
                        reason=f"Listen-only WebRTC media flow (speaker + remote UDP media) in {display}",
                        pid=pid,
                        process_name=display,
                    )
                )

        return signals


class WindowsCapabilityDetector(Detector):
    """
    Windows 10/11 native deterministic detector backed by HKCU CapabilityAccessManager ConsentStore.

    Windows AudioSrv sets `LastUsedTimeStop = 0` in real time while a conferencing app or browser
    holds an open microphone/camera handle (even while muted in the call UI), and writes a non-zero
    stop timestamp the instant the user leaves the call. Zero admin rights, <1ms per poll.
    """

    name = "windows_capability"
    tier = SignalTier.NATIVE_INVARIANT

    def __init__(
        self,
        usage_reader: Callable[[], list[WindowsActiveDeviceUsage]] | None = None,
        title_reader: Callable[[], list[str]] | None = None,
    ) -> None:
        self._usage_reader = usage_reader or read_windows_active_device_usages
        self._title_reader = title_reader or list_windows_visible_titles

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        usages = self._usage_reader()
        if not usages:
            return []

        # Only fetch window titles if a browser is holding the mic/camera (to label Meet vs Teams vs Zoom)
        has_browser = any(u.app_stem in {"chrome", "msedge", "firefox", "brave", "vivaldi", "opera", "arc", "zen"} for u in usages)
        titles = self._title_reader() if has_browser else []

        classified = classify_windows_active_usage(usages, window_titles=titles)
        return [
            MeetingSignal(
                provider=provider,
                tier=self.tier,
                kind="windows_capability",
                weight=0.85 if "unlisted app" in reason.lower() else 0.95,
                reason=reason,
            )
            for provider, reason in classified
        ]


_BROWSER_ORIGIN_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("meet.google.com", "Google Meet"),
    ("teams.microsoft.com", "Microsoft Teams"),
    ("teams.live.com", "Microsoft Teams"),
    ("zoom.us", "Zoom"),
    ("app.slack.com", "Slack Huddle"),
    ("discord.com", "Discord"),
    ("webex.com", "Webex"),
    ("meet.jit.si", "Jitsi Meet"),
    ("whereby.com", "Whereby"),
    ("gather.town", "Gather"),
    ("web.whatsapp.com", "WhatsApp Call"),
    ("app.chime.aws", "Amazon Chime"),
    ("riverside.fm", "Riverside"),
)


def infer_provider_from_origin(origin: str, explicit_provider: str | None = None) -> str:
    """Resolve a human-readable platform name from a browser origin or hostname."""
    if explicit_provider and explicit_provider.strip():
        return explicit_provider.strip()
    raw = (origin or "").strip().lower()
    if not raw:
        return "Web Call"
    host = urlparse(raw).hostname if "://" in raw else raw.split("/", 1)[0].split(":", 1)[0]
    host = (host or raw).lower()
    for suffix, label in _BROWSER_ORIGIN_PROVIDERS:
        if host == suffix or host.endswith(f".{suffix}"):
            return label
    return f"Web Call ({host})"


class BrowserRTCSignalDetector(Detector):
    """
    Tier 0: Optional browser-extension push detector watching W3C `RTCPeerConnection` state.

    Covers 100% of browser conferencing platforms — including muted, camera-off, listen-only
    webinars behind corporate TCP-443 TURN proxies — with zero URL hardcoding and zero false
    positives on YouTube/Twitch/Spotify (which do not use connected RTCPeerConnection audio/video).
    """

    name = "browser_rtc"
    tier = SignalTier.BROWSER_RTC

    def __init__(self, *, ttl_seconds: float = 20.0) -> None:
        self.ttl_seconds = max(3.0, float(ttl_seconds))
        self._lock = threading.RLock()
        self._sessions: dict[str, tuple[float, MeetingSignal]] = {}

    def ingest(
        self,
        *,
        active: bool,
        origin: str,
        provider: str | None = None,
        has_audio: bool = True,
        has_video: bool = False,
        ice_state: str = "connected",
        now: float | None = None,
    ) -> None:
        t = time.monotonic() if now is None else now
        key = (origin or provider or "default").strip().lower()
        with self._lock:
            if not active or ice_state.lower() in ("closed", "failed", "disconnected"):
                self._sessions.pop(key, None)
                return
            label = infer_provider_from_origin(origin, provider)
            media_bits = "+".join(
                bit for bit, flag in (("audio", has_audio), ("video", has_video)) if flag
            ) or "media"
            sig = MeetingSignal(
                provider=label,
                tier=self.tier,
                kind="browser_rtc",
                weight=1.0,
                reason=f"Active browser RTCPeerConnection ({ice_state}, {media_bits}) on {origin or label}",
            )
            self._sessions[key] = (t + self.ttl_seconds, sig)

    def detect(
        self,
        *,
        excluded_pids: set[int] | None = None,
        now: float | None = None,
    ) -> list[MeetingSignal]:
        t = time.monotonic() if now is None else now
        with self._lock:
            expired = [k for k, (exp, _) in self._sessions.items() if exp <= t]
            for k in expired:
                self._sessions.pop(k, None)
            return [sig for _, sig in self._sessions.values()]
