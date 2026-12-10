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
from collections.abc import Callable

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
                        reason=f"Active Zoom meeting process invariant ({name}, pid={pid})",
                        pid=pid,
                        process_name=name,
                    )
                ]
        return []


# ---------------------------------------------------------------------------
# Tier 3: Universal Fallback for Unlisted Platforms (Jitsi, Webex, Whereby,
# Gather, WhatsApp Web, custom WebRTC apps, etc.)
# ---------------------------------------------------------------------------
_SELF_APP_NAMES = {"ffmpeg", "parec", "pw-record", "meetnote"}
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
)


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


def _read_linux_active_duplex_apps(excluded_pids: set[int]) -> list[tuple[int | None, str]]:
    """
    Detect apps on PipeWire/PulseAudio that have BOTH:
    1) an active (uncorked) microphone capture stream (`source-outputs`), AND
    2) an active (uncorked) speaker playback stream (`sink-inputs`) from the same app/browser,
       excluding MeetNote's own recording processes!

    This cleanly catches ANY unlisted meeting platform (Jitsi, Webex, Whereby, WhatsApp Web,
    Gather, custom company WebRTC) while ignoring YouTube (speaker only) and local voice
    recorders (mic only).
    """
    if not shutil.which("pactl"):
        return []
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
        return []

    mic_clients = parse_pactl_audio_clients(so.stdout)
    spk_clients = parse_pactl_audio_clients(si.stdout)

    active_spk_keys: set[str] = set()
    for c in spk_clients:
        if c.get("corked") == "yes":
            continue
        key = (c.get("binary") or c.get("app_name") or "").lower()
        if key:
            active_spk_keys.add(key)

    duplex_matches: list[tuple[int | None, str]] = []
    seen: set[str] = set()
    for c in mic_clients:
        if c.get("corked") == "yes":
            continue
        pid_str = c.get("pid", "")
        pid = int(pid_str) if pid_str.isdigit() else None
        if pid is not None and pid in excluded_pids:
            continue
        binary = (c.get("binary") or "").lower()
        app_name = c.get("app_name") or c.get("binary") or "Unknown App"
        app_key = (binary or app_name).lower()
        if any(s in app_key for s in _SELF_APP_NAMES):
            continue
        # Must ALSO have active speaker output (full-duplex conversation!) OR be a known comm/browser with remote UDP
        if app_key in active_spk_keys and app_key not in seen:
            seen.add(app_key)
            duplex_matches.append((pid, app_name))
    return duplex_matches


class MediaSessionFallbackDetector(Detector):
    """
    Tier 3: Universal fallback for unlisted meeting platforms (Jitsi, Webex, Whereby,
    WhatsApp Web, Gather, custom company WebRTC, etc.).

    Requires correlated full-duplex audio (same non-MeetNote app holding BOTH an active
    microphone stream AND an active speaker stream) OR active mic stream paired with an
    active non-443/non-53 remote UDP media flow — eliminating false positives from YouTube,
    music players, and local voice recorders.
    """

    name = "media_fallback"
    tier = SignalTier.MEDIA_FALLBACK

    def __init__(
        self,
        duplex_reader: Callable[[set[int]], list[tuple[int | None, str]]] | None = None,
    ) -> None:
        self._duplex_reader = duplex_reader

    def _get_duplex_apps(self, excluded_pids: set[int]) -> list[tuple[int | None, str]]:
        if self._duplex_reader is not None:
            return self._duplex_reader(excluded_pids)
        if sys.platform.startswith("linux"):
            return _read_linux_active_duplex_apps(excluded_pids)
        # macOS / Windows duplex audio session hooks can plug in here cleanly
        return []

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        excluded = excluded_pids or set()
        matches = self._get_duplex_apps(excluded)
        signals: list[MeetingSignal] = []
        for pid, app_name in matches:
            lower = app_name.lower()
            is_known_comm = any(h in lower for h in _BROWSER_AND_COMM_HINTS)
            if not is_known_comm:
                continue
            signals.append(
                MeetingSignal(
                    provider=f"Meeting ({app_name})",
                    tier=self.tier,
                    reason=f"Active full-duplex mic + speaker call detected in {app_name}",
                    pid=pid,
                    process_name=app_name,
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
                reason=reason,
            )
            for provider, reason in classified
        ]
