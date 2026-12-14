"""Linux PipeWire graph invariant detector (100% unprivileged, zero privacy prompts).

Inspects the live PipeWire object graph via `pw-dump` to detect universal physical
invariants of any audio/video conference — even for unlisted platforms or muted calls:
  1. Full-duplex audio: same app/PID holding running mic + speaker streams (+0.85)
  2. Communication/phone media.role: stream explicitly tagged for VoIP/calls (+0.70)
  3. Low-latency conferencing quantum: browser/comm audio output <= 10.5 ms (+0.60)
     (ignores YouTube/Firefox media playback which typically uses 18-40+ ms buffers)
  4. Camera + speaker co-activation: running Video/Source camera + audio output (+0.85)
  5. Bluetooth HFP/HSP hands-free profile active (+0.45)
  6. Weak speaker_playback corroborator (+0.35 comm/browser, +0.15 generic; never fires alone)
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from meetnote.detector.base import Detector, MeetingSignal, SignalTier

logger = logging.getLogger(__name__)

# Creative/local apps excluded so local recording/production never triggers meeting popups
_EXCLUDED_APPS = {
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
    "cheese",
    "guvcview",
    "v4l2loopback",
    "sox",
    "arecord",
    "vlc",
    "mpv",
    "spotify",
}

_COMM_AND_BROWSER_HINTS = (
    "chrom",
    "firefox",
    "brave",
    "edge",
    "vivaldi",
    "opera",
    "zen",
    "arc",
    "webkit",
    "electron",
    "slack",
    "discord",
    "vesktop",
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
    "tuple",
    "ringcentral",
    "chime",
    "riverside",
)

# Direct native app hints -> canonical platform label
_NATIVE_PIPEWIRE_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("zoom", "Zoom"),
    ("teams", "Microsoft Teams"),
    ("slack", "Slack Huddle"),
    ("discord", "Discord"),
    ("vesktop", "Discord"),
    ("webex", "Webex"),
    ("whatsapp", "WhatsApp Call"),
    ("telegram", "Telegram Call"),
    ("signal", "Signal Call"),
    ("skype", "Skype"),
    ("jitsi", "Jitsi Meet"),
)

_VOICE_ROLES = {"communication", "phone", "call", "voip"}
_LOW_LATENCY_THRESHOLD_MS = 10.5


def parse_latency_ms(latency_str: str | None) -> float | None:
    """Parse PipeWire `node.latency` fraction string (e.g. '480/48000' -> 10.0 ms)."""
    if not latency_str or "/" not in str(latency_str):
        return None
    parts = str(latency_str).split("/", 1)
    try:
        num = float(parts[0].strip())
        den = float(parts[1].strip())
    except ValueError:
        return None
    if num <= 0 or den <= 0:
        return None
    return round((num / den) * 1000.0, 3)


def _canonical_provider_for_app(app_key: str, display: str) -> str:
    low = app_key.lower()
    for hint, label in _NATIVE_PIPEWIRE_PROVIDERS:
        if hint in low:
            return label
    return f"Meeting ({display})"


def _is_excluded(app_key: str) -> bool:
    low = app_key.lower()
    return any(ex == low or ex in low for ex in _EXCLUDED_APPS)


def _is_comm_or_browser(app_key: str) -> bool:
    low = app_key.lower()
    return any(h in low for h in _COMM_AND_BROWSER_HINTS)


def analyze_pipewire_nodes(
    nodes: list[dict[str, Any]],
    *,
    excluded_pids: set[int] | None = None,
) -> list[MeetingSignal]:
    """Pure analyzer converting `pw-dump` JSON objects into scored invariant signals."""
    excluded = excluded_pids or set()

    mic_streams: list[dict[str, Any]] = []
    spk_streams: list[dict[str, Any]] = []
    camera_nodes: list[str] = []
    bt_hfp_nodes: list[str] = []

    for obj in nodes:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        if str(info.get("state") or "").lower() != "running":
            continue
        props = info.get("props") or {}
        media_class = str(props.get("media.class") or "")
        media_role = str(props.get("media.role") or "").strip().lower()
        node_name = str(props.get("node.name") or "")

        # Bluetooth HFP/HSP hands-free profile check (hardware audio node)
        bt_profile = str(props.get("api.bluez5.profile") or "").strip().lower()
        if bt_profile and (bt_profile.startswith("headset-head-unit") or "handsfree" in bt_profile):
            bt_hfp_nodes.append(f"{node_name or 'Bluetooth'} ({bt_profile})")

        # Active hardware camera node check (Video/Source)
        if media_class == "Video/Source" and (
            media_role == "camera"
            or "v4l2_input" in node_name.lower()
            or "libcamera" in node_name.lower()
        ):
            camera_nodes.append(node_name or "Camera")
            continue

        if media_class not in ("Stream/Input/Audio", "Stream/Output/Audio"):
            continue

        raw_pid = props.get("application.process.id")
        pid = int(raw_pid) if isinstance(raw_pid, int) or (isinstance(raw_pid, str) and raw_pid.isdigit()) else None
        if pid is not None and pid in excluded:
            continue

        binary = str(props.get("application.process.binary") or "").strip()
        app_name = str(props.get("application.name") or binary or node_name or "Unknown App").strip()
        app_key = (binary or app_name).lower()
        if _is_excluded(app_key):
            continue

        entry = {
            "pid": pid,
            "app_key": app_key,
            "display": app_name,
            "role": media_role,
            "latency_ms": parse_latency_ms(props.get("node.latency")),
        }
        if media_class == "Stream/Input/Audio":
            mic_streams.append(entry)
        else:
            spk_streams.append(entry)

    signals: list[MeetingSignal] = []
    spk_by_key: dict[str, dict[str, Any]] = {s["app_key"]: s for s in spk_streams}
    seen_duplex: set[str] = set()

    # 1. Full-duplex audio (same app holds running mic + speaker simultaneously) -> +0.85
    for m in mic_streams:
        ak = m["app_key"]
        if ak in spk_by_key and ak not in seen_duplex:
            seen_duplex.add(ak)
            signals.append(
                MeetingSignal(
                    provider=_canonical_provider_for_app(ak, m["display"]),
                    tier=SignalTier.OS_INVARIANT,
                    kind="full_duplex_audio",
                    weight=0.85,
                    reason=f"PipeWire full-duplex mic + speaker call active in {m['display']}",
                    pid=m["pid"],
                    process_name=m["display"],
                )
            )

    # 2. Explicit VoIP/Communication media.role -> +0.70
    for s in mic_streams + spk_streams:
        if s["role"] in _VOICE_ROLES:
            signals.append(
                MeetingSignal(
                    provider=_canonical_provider_for_app(s["app_key"], s["display"]),
                    tier=SignalTier.OS_INVARIANT,
                    kind="communication_role",
                    weight=0.70,
                    reason=f"PipeWire stream tagged media.role={s['role']} in {s['display']}",
                    pid=s["pid"],
                    process_name=s["display"],
                )
            )

    # 3. Low-latency conferencing buffer (<= 10.5 ms) on browser/comm playback -> +0.60
    for s in spk_streams:
        lat = s["latency_ms"]
        if lat is not None and lat <= _LOW_LATENCY_THRESHOLD_MS and _is_comm_or_browser(s["app_key"]):
            signals.append(
                MeetingSignal(
                    provider=_canonical_provider_for_app(s["app_key"], s["display"]),
                    tier=SignalTier.OS_INVARIANT,
                    kind="low_latency_voice",
                    weight=0.60,
                    reason=f"PipeWire low-latency conferencing audio ({lat:.1f}ms) in {s['display']}",
                    pid=s["pid"],
                    process_name=s["display"],
                )
            )

    # 4. Camera + speaker co-activation (catches muted video calls!) -> +0.85
    if camera_nodes:
        if spk_streams:
            primary_spk = next(
                (s for s in spk_streams if _is_comm_or_browser(s["app_key"])),
                spk_streams[0],
            )
            signals.append(
                MeetingSignal(
                    provider=_canonical_provider_for_app(primary_spk["app_key"], primary_spk["display"]),
                    tier=SignalTier.OS_INVARIANT,
                    kind="camera_and_audio",
                    weight=0.85,
                    reason=f"Active camera ({camera_nodes[0]}) + audio playback in {primary_spk['display']}",
                    pid=primary_spk["pid"],
                    process_name=primary_spk["display"],
                )
            )
        else:
            signals.append(
                MeetingSignal(
                    provider="Active Video Call",
                    tier=SignalTier.OS_INVARIANT,
                    kind="camera_active",
                    weight=0.45,
                    reason=f"Active PipeWire camera node ({camera_nodes[0]})",
                )
            )

    # 5. Bluetooth HFP/HSP hands-free profile active -> +0.45
    if bt_hfp_nodes:
        signals.append(
            MeetingSignal(
                provider="Active Voice Call",
                tier=SignalTier.OS_INVARIANT,
                kind="bluetooth_hfp",
                weight=0.45,
                reason=f"Bluetooth hands-free call profile active ({bt_hfp_nodes[0]})",
            )
        )

    # 6. Weak speaker_playback corroborator (NEVER triggers alone: 0.35 < 0.80)
    if spk_streams:
        comm_spk = next((s for s in spk_streams if _is_comm_or_browser(s["app_key"])), None)
        target = comm_spk or spk_streams[0]
        signals.append(
            MeetingSignal(
                provider=_canonical_provider_for_app(target["app_key"], target["display"]),
                tier=SignalTier.OS_INVARIANT,
                kind="speaker_playback",
                weight=0.35 if comm_spk else 0.15,
                reason=f"Active audio playback in {target['display']}",
                pid=target["pid"],
                process_name=target["display"],
            )
        )

    return signals


def read_pipewire_dump() -> list[dict[str, Any]]:
    """Run `pw-dump` and return parsed PipeWire objects (empty list if unavailable)."""
    if not shutil.which("pw-dump"):
        return []
    try:
        proc = subprocess.run(
            ["pw-dump"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


class PipeWireInvariantDetector(Detector):
    """Tier 2.5: Linux PipeWire graph physics detector (full-duplex, quantum, role, camera, BT HFP)."""

    name = "pipewire_invariants"
    tier = SignalTier.OS_INVARIANT

    def __init__(self, dump_reader: Callable[[], list[dict[str, Any]]] | None = None) -> None:
        self._dump_reader = dump_reader or read_pipewire_dump

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        nodes = self._dump_reader()
        if not nodes:
            return []
        return analyze_pipewire_nodes(nodes, excluded_pids=excluded_pids)
