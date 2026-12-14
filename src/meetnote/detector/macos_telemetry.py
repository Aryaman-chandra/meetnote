"""macOS native CoreAudio + CoreMediaIO detector (zero privacy prompts, zero lsof spawns).

Queries macOS system frameworks directly via `ctypes`:
  - CoreAudio `kAudioDevicePropertyDeviceIsRunningSomewhere` (default input & output)
  - CoreAudio `kAudioDevicePropertyBufferFrameSize` + `NominalSampleRate` (low-latency conferencing quantum)
  - CoreMediaIO `kCMIODevicePropertyDeviceIsRunningSomewhere` (all cameras)

None of these hardware-running queries trigger macOS Microphone, Camera, Screen Recording,
or Accessibility permission dialogs.
"""

from __future__ import annotations

import ctypes
import logging
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

from meetnote.detector.base import Detector, MeetingSignal, SignalTier
from meetnote.detector.sockets import list_running_processes

logger = logging.getLogger(__name__)

_COMM_HINTS: tuple[tuple[str, str], ...] = (
    ("zoom.us", "Zoom"),
    ("cpthost", "Zoom"),
    ("microsoft teams", "Microsoft Teams"),
    ("msteams", "Microsoft Teams"),
    ("slack", "Slack Huddle"),
    ("discord", "Discord"),
    ("webex", "Webex"),
    ("facetime", "FaceTime"),
    ("whatsapp", "WhatsApp Call"),
    ("telegram", "Telegram Call"),
    ("signal", "Signal Call"),
    ("google chrome", "Chrome"),
    ("firefox", "Firefox"),
    ("safari", "Safari"),
    ("arc", "Arc"),
    ("brave", "Brave"),
    ("zen", "Zen"),
    ("microsoft edge", "Edge"),
)

_CREATIVE_EXCLUSIONS = ("obs", "audacity", "logic pro", "garageband", "ableton", "reaper", "screenflow")
_LOW_LATENCY_THRESHOLD_MS = 10.5


def _fourcc(code: str) -> int:
    return struct.unpack(">I", code.encode("ascii"))[0]


@dataclass(frozen=True)
class MacOSMediaSnapshot:
    mic_active: bool = False
    speaker_active: bool = False
    camera_active: bool = False
    output_buffer_frames: int | None = None
    output_sample_rate: float | None = None
    running_processes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def output_latency_ms(self) -> float | None:
        if (
            self.output_buffer_frames is not None
            and self.output_sample_rate is not None
            and self.output_buffer_frames > 0
            and self.output_sample_rate > 0
        ):
            return round((self.output_buffer_frames / self.output_sample_rate) * 1000.0, 3)
        return None


def _infer_macos_provider(running_processes: tuple[str, ...]) -> tuple[str | None, bool]:
    """Return `(best_provider_label, has_comm_or_browser_process)`."""
    lower_procs = [p.lower() for p in running_processes]
    has_browser_or_comm = False
    browser_fallback: str | None = None
    for hint, label in _COMM_HINTS:
        if any(hint in p for p in lower_procs):
            has_browser_or_comm = True
            if label in ("Chrome", "Firefox", "Safari", "Arc", "Brave", "Zen", "Edge"):
                if browser_fallback is None:
                    browser_fallback = f"Meeting ({label})"
            else:
                return label, True
    return browser_fallback, has_browser_or_comm


def classify_macos_telemetry(
    snapshot: MacOSMediaSnapshot,
    *,
    meetnote_recording_active: bool = False,
) -> list[MeetingSignal]:
    """Pure classifier turning a macOS CoreAudio/CoreMediaIO snapshot into scored invariant signals."""
    lower_procs = [p.lower() for p in snapshot.running_processes]
    provider, has_comm = _infer_macos_provider(snapshot.running_processes)

    # Ignore solo creative DAW/OBS sessions when no browser/conferencing app is running
    if not has_comm and any(any(ex in p for ex in _CREATIVE_EXCLUSIONS) for p in lower_procs):
        return []

    signals: list[MeetingSignal] = []
    label = provider or "Active Call"

    # 1. Camera + speaker co-activation (catches muted video calls even while MeetNote records!) -> +0.85
    if snapshot.camera_active and snapshot.speaker_active:
        signals.append(
            MeetingSignal(
                provider=label,
                tier=SignalTier.OS_INVARIANT,
                kind="camera_and_audio",
                weight=0.85,
                reason="macOS CoreMediaIO camera + CoreAudio speaker active simultaneously",
            )
        )
    elif snapshot.camera_active:
        signals.append(
            MeetingSignal(
                provider=label,
                tier=SignalTier.OS_INVARIANT,
                kind="camera_active",
                weight=0.45,
                reason="macOS CoreMediaIO camera hardware active",
            )
        )

    # 2. Full-duplex mic + speaker (skip mic flag if MeetNote itself is holding the mic during recording
    #    and camera isn't active, to avoid self-triggering our own exit debounce)
    effective_mic = snapshot.mic_active and not meetnote_recording_active
    if effective_mic and snapshot.speaker_active:
        signals.append(
            MeetingSignal(
                provider=label,
                tier=SignalTier.OS_INVARIANT,
                kind="full_duplex_audio",
                weight=0.85,
                reason="macOS CoreAudio full-duplex microphone + speaker active",
            )
        )

    # 3. Low-latency CoreAudio buffer (<= 10.5 ms) while speaker & browser/comm app active -> +0.60
    lat_ms = snapshot.output_latency_ms
    if snapshot.speaker_active and has_comm and lat_ms is not None and lat_ms <= _LOW_LATENCY_THRESHOLD_MS:
        signals.append(
            MeetingSignal(
                provider=label,
                tier=SignalTier.OS_INVARIANT,
                kind="low_latency_voice",
                weight=0.60,
                reason=f"macOS CoreAudio low-latency conferencing buffer ({lat_ms:.1f}ms)",
            )
        )

    # 4. Weak speaker_playback corroborator (never triggers alone: 0.35 < 0.80)
    if snapshot.speaker_active:
        signals.append(
            MeetingSignal(
                provider=label,
                tier=SignalTier.OS_INVARIANT,
                kind="speaker_playback",
                weight=0.35 if has_comm else 0.15,
                reason="macOS CoreAudio speaker playback active",
            )
        )

    return signals


class _AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


def read_macos_media_snapshot() -> MacOSMediaSnapshot:
    """Query macOS CoreAudio + CoreMediaIO via ctypes (no permissions required)."""
    if sys.platform != "darwin":
        return MacOSMediaSnapshot()

    mic_active = False
    speaker_active = False
    camera_active = False
    buffer_frames: int | None = None
    sample_rate: float | None = None

    k_scope_global = _fourcc("glob")
    k_scope_output = _fourcc("outp")
    k_element_main = 0
    k_system_obj = 1

    try:
        ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        ca.AudioObjectGetPropertyData.restype = ctypes.c_int32

        def _get_device(selector_str: str) -> int:
            addr = _AudioObjectPropertyAddress(_fourcc(selector_str), k_scope_global, k_element_main)
            dev = ctypes.c_uint32(0)
            size = ctypes.c_uint32(ctypes.sizeof(dev))
            if ca.AudioObjectGetPropertyData(k_system_obj, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(dev)) == 0:
                return int(dev.value)
            return 0

        def _is_running(dev_id: int) -> bool:
            if not dev_id:
                return False
            addr = _AudioObjectPropertyAddress(_fourcc("gone"), k_scope_global, k_element_main)
            val = ctypes.c_uint32(0)
            size = ctypes.c_uint32(ctypes.sizeof(val))
            rc = ca.AudioObjectGetPropertyData(dev_id, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(val))
            return rc == 0 and val.value == 1

        in_dev = _get_device("dIn ")
        out_dev = _get_device("dOut")
        mic_active = _is_running(in_dev)
        speaker_active = _is_running(out_dev)

        if out_dev and speaker_active:
            addr_buf = _AudioObjectPropertyAddress(_fourcc("fsiz"), k_scope_output, k_element_main)
            bf = ctypes.c_uint32(0)
            sz = ctypes.c_uint32(ctypes.sizeof(bf))
            if ca.AudioObjectGetPropertyData(out_dev, ctypes.byref(addr_buf), 0, None, ctypes.byref(sz), ctypes.byref(bf)) == 0 and bf.value > 0:
                buffer_frames = int(bf.value)

            addr_sr = _AudioObjectPropertyAddress(_fourcc("nsrt"), k_scope_global, k_element_main)
            sr = ctypes.c_double(0.0)
            sz_sr = ctypes.c_uint32(ctypes.sizeof(sr))
            if ca.AudioObjectGetPropertyData(out_dev, ctypes.byref(addr_sr), 0, None, ctypes.byref(sz_sr), ctypes.byref(sr)) == 0 and sr.value > 0:
                sample_rate = float(sr.value)
    except Exception as exc:
        logger.debug("macOS CoreAudio query failed: %s", exc)

    try:
        cmio = ctypes.CDLL("/System/Library/Frameworks/CoreMediaIO.framework/CoreMediaIO")
        cmio.CMIOObjectGetPropertyDataSize.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        cmio.CMIOObjectGetPropertyDataSize.restype = ctypes.c_int32
        cmio.CMIOObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        cmio.CMIOObjectGetPropertyData.restype = ctypes.c_int32

        addr_devs = _AudioObjectPropertyAddress(_fourcc("dev#"), k_scope_global, k_element_main)
        data_size = ctypes.c_uint32(0)
        if cmio.CMIOObjectGetPropertyDataSize(k_system_obj, ctypes.byref(addr_devs), 0, None, ctypes.byref(data_size)) == 0 and data_size.value > 0:
            count = data_size.value // ctypes.sizeof(ctypes.c_uint32)
            devs = (ctypes.c_uint32 * count)()
            used = ctypes.c_uint32(0)
            if cmio.CMIOObjectGetPropertyData(k_system_obj, ctypes.byref(addr_devs), 0, None, data_size, ctypes.byref(used), devs) == 0:
                addr_run = _AudioObjectPropertyAddress(_fourcc("gone"), k_scope_global, k_element_main)
                for dev_id in devs:
                    val = ctypes.c_uint32(0)
                    u_sz = ctypes.c_uint32(0)
                    rc = cmio.CMIOObjectGetPropertyData(
                        int(dev_id), ctypes.byref(addr_run), 0, None, ctypes.sizeof(val), ctypes.byref(u_sz), ctypes.byref(val)
                    )
                    if rc == 0 and val.value == 1:
                        camera_active = True
                        break
    except Exception as exc:
        logger.debug("macOS CoreMediaIO query failed: %s", exc)

    procs = tuple(list_running_processes().values()) if (mic_active or speaker_active or camera_active) else ()
    return MacOSMediaSnapshot(
        mic_active=mic_active,
        speaker_active=speaker_active,
        camera_active=camera_active,
        output_buffer_frames=buffer_frames,
        output_sample_rate=sample_rate,
        running_processes=procs,
    )


class MacOSMediaTelemetryDetector(Detector):
    """Tier 2.5: macOS native CoreAudio + CoreMediaIO physics detector."""

    name = "macos_media_telemetry"
    tier = SignalTier.OS_INVARIANT

    def __init__(
        self,
        snapshot_reader: Callable[[], MacOSMediaSnapshot] | None = None,
        get_recording_active: Callable[[], bool] | None = None,
    ) -> None:
        self._snapshot_reader = snapshot_reader or read_macos_media_snapshot
        self._get_recording_active = get_recording_active or (lambda: False)

    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        snap = self._snapshot_reader()
        return classify_macos_telemetry(
            snap,
            meetnote_recording_active=bool(self._get_recording_active()),
        )
