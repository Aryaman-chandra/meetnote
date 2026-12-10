"""Cross-platform dual-track audio capture service for MeetNote."""

from __future__ import annotations

import logging
import shutil
import struct
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from meetnote.config import AudioConfig
from meetnote.models import AudioDevice, RecordingStatus, utc_now
from meetnote.platform import PlatformBackend, TrackCaptureHandle, get_platform_backend

logger = logging.getLogger(__name__)


def send_notification(
    title: str,
    body: str,
    *,
    enabled: bool = True,
    urgency: str = "normal",
    backend: PlatformBackend | None = None,
) -> None:
    """Send an OS-native desktop notification (notify-send / osascript / Windows Toast)."""
    (backend or get_platform_backend()).send_notification(
        title, body, enabled=enabled, urgency=urgency
    )


def get_default_mic_device(backend: PlatformBackend | None = None) -> str | None:
    return (backend or get_platform_backend()).get_default_mic_device()


def get_default_system_monitor(backend: PlatformBackend | None = None) -> str | None:
    return (backend or get_platform_backend()).get_default_system_monitor()


def list_audio_devices(backend: PlatformBackend | None = None) -> list[AudioDevice]:
    """List available microphones and speaker loopback/monitor sources for the current OS."""
    return (backend or get_platform_backend()).list_audio_devices()


def resolve_capture_devices(
    mic_override: str | None,
    system_override: str | None,
    audio_cfg: AudioConfig,
    backend: PlatformBackend | None = None,
) -> tuple[str | None, str | None]:
    """Resolve 'default' placeholders to concrete OS audio device identifiers."""
    plat = backend or get_platform_backend()
    mic_req = (mic_override or audio_cfg.mic_device or "default").strip()
    sys_req = (system_override or audio_cfg.system_device or "default").strip()

    mic_dev = None if mic_req.lower() == "none" else (
        plat.get_default_mic_device() if mic_req.lower() == "default" else mic_req
    )
    sys_dev = None if sys_req.lower() == "none" else (
        plat.get_default_system_monitor() if sys_req.lower() == "default" else sys_req
    )
    return mic_dev, sys_dev


def repair_wav_header(wav_path: Path) -> None:
    """Fix RIFF/data chunk sizes if a WAV file was interrupted mid-recording."""
    if not wav_path.exists():
        return
    file_size = wav_path.stat().st_size
    if file_size < 44:
        return
    with wav_path.open("r+b") as f:
        header = f.read(44)
        if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
            return
        riff_size = struct.unpack("<I", header[4:8])[0]
        expected_riff = file_size - 8
        if riff_size != expected_riff and header[36:40] == b"data":
            f.seek(4)
            f.write(struct.pack("<I", expected_riff))
            f.seek(40)
            f.write(struct.pack("<I", file_size - 44))


def get_wav_duration(path: Path) -> float:
    if not path.exists() or path.stat().st_size < 44:
        return 0.0
    try:
        repair_wav_header(path)
        with wave.open(str(path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / float(rate) if rate > 0 else 0.0
    except (wave.Error, OSError):
        return 0.0


def build_mixed_audio(
    mic_path: Path | None,
    system_path: Path | None,
    output_path: Path,
) -> Path | None:
    """Mix mic + system WAV tracks into a lightweight Opus file for smooth playback."""
    if not shutil.which("ffmpeg"):
        return None

    valid_inputs = [
        p for p in (mic_path, system_path) if p is not None and p.exists() and p.stat().st_size > 100
    ]
    if not valid_inputs:
        return None

    if len(valid_inputs) == 1:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(valid_inputs[0]),
            "-c:a",
            "libopus",
            "-b:a",
            "48k",
            str(output_path),
        ]
    else:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(valid_inputs[0]),
            "-i",
            str(valid_inputs[1]),
            "-filter_complex",
            "amix=inputs=2:duration=longest:dropout_transition=0:normalize=0",
            "-c:a",
            "libopus",
            "-b:a",
            "48k",
            str(output_path),
        ]

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            creationflags=flags,
        )
        if res.returncode == 0 and output_path.exists():
            return output_path
        logger.warning("Failed to build mixed audio: %s", res.stderr.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Error building mixed audio: %s", exc)
    return None


@dataclass
class _ActiveRecording:
    meeting_id: str
    title: str
    started_at: datetime
    monotonic_start: float
    mic_device: str | None
    system_device: str | None
    mic_path: Path | None
    system_path: Path | None
    mixed_path: Path | None
    handles: dict[str, TrackCaptureHandle] = field(default_factory=dict)


class AudioRecorder:
    """Thread-safe cross-platform dual-track audio recorder."""

    def __init__(
        self,
        audio_cfg: AudioConfig,
        backend: PlatformBackend | None = None,
    ) -> None:
        self.audio_cfg = audio_cfg
        self._backend = backend
        self._lock = threading.RLock()
        self._active: _ActiveRecording | None = None

    @property
    def backend(self) -> PlatformBackend:
        return self._backend or get_platform_backend()

    def update_config(self, audio_cfg: AudioConfig) -> None:
        with self._lock:
            self.audio_cfg = audio_cfg

    def active_capture_pids(self) -> set[int]:
        """Return PIDs of MeetNote's own audio capture subprocesses so detectors exclude them."""
        pids: set[int] = set()
        with self._lock:
            if not self._active:
                return pids
            for handle in self._active.handles.values():
                proc = getattr(handle, "proc", None)
                if proc is not None and getattr(proc, "pid", None):
                    pids.add(int(proc.pid))
        return pids

    def status(self) -> RecordingStatus:
        with self._lock:
            if not self._active:
                return RecordingStatus(is_recording=False)
            elapsed = max(0.0, time.monotonic() - self._active.monotonic_start)
            return RecordingStatus(
                is_recording=True,
                meeting_id=self._active.meeting_id,
                title=self._active.title,
                started_at=self._active.started_at,
                elapsed_seconds=round(elapsed, 2),
                mic_device=self._active.mic_device,
                system_device=self._active.system_device,
            )

    def start(
        self,
        meeting_id: str,
        title: str,
        meeting_dir: Path,
        mic_device: str | None = None,
        system_device: str | None = None,
    ) -> RecordingStatus:
        with self._lock:
            if self._active is not None:
                raise RuntimeError(
                    f"Already recording meeting '{self._active.title}' ({self._active.meeting_id})"
                )

            plat = self.backend
            resolved_mic, resolved_sys = resolve_capture_devices(
                mic_device, system_device, self.audio_cfg, backend=plat
            )
            if not resolved_mic and not resolved_sys:
                raise RuntimeError(
                    f"No microphone or speaker loopback found on {plat.os_name}. Run `meetnote doctor` to inspect audio setup."
                )

            meeting_dir.mkdir(parents=True, exist_ok=True)
            mic_path = (meeting_dir / "mic.wav") if resolved_mic else None
            sys_path = (meeting_dir / "system.wav") if resolved_sys else None
            mixed_path = meeting_dir / "mixed.opus"

            handles: dict[str, TrackCaptureHandle] = {}
            started_at = utc_now()
            mono_start = time.monotonic()

            try:
                if resolved_mic and mic_path:
                    handles["mic"] = plat.start_track_capture(
                        resolved_mic,
                        "source",
                        mic_path,
                        sample_rate=self.audio_cfg.sample_rate,
                        channels=self.audio_cfg.channels,
                    )
                if resolved_sys and sys_path:
                    handles["system"] = plat.start_track_capture(
                        resolved_sys,
                        "monitor",
                        sys_path,
                        sample_rate=self.audio_cfg.sample_rate,
                        channels=self.audio_cfg.channels,
                    )
            except Exception:
                for h in handles.values():
                    h.stop(timeout=2.0)
                raise

            # Brief health check so immediate device errors fail fast
            time.sleep(0.15)
            dead_errors = []
            for track_name, handle in list(handles.items()):
                if not handle.is_alive():
                    dead_errors.append(f"{track_name}: {handle.get_error()}")
                    handle.stop(timeout=1.0)
                    handles.pop(track_name, None)

            if not handles:
                raise RuntimeError(f"Failed to start audio capture: {'; '.join(dead_errors)}")
            if dead_errors:
                logger.warning("One audio track failed to start: %s", "; ".join(dead_errors))

            self._active = _ActiveRecording(
                meeting_id=meeting_id,
                title=title,
                started_at=started_at,
                monotonic_start=mono_start,
                mic_device=resolved_mic if "mic" in handles else None,
                system_device=resolved_sys if "system" in handles else None,
                mic_path=mic_path if "mic" in handles else None,
                system_path=sys_path if "system" in handles else None,
                mixed_path=mixed_path,
                handles=handles,
            )

            tracks_label = " + ".join(
                t for t, present in (("Mic", "mic" in handles), ("Speaker", "system" in handles)) if present
            )
            plat.send_notification(
                "Recording Started",
                f"{title} ({tracks_label})",
                enabled=self.audio_cfg.notify,
            )
            return self.status()

    def stop(self) -> dict[str, object]:
        with self._lock:
            if self._active is None:
                raise RuntimeError("No active recording to stop")
            rec = self._active
            self._active = None

        for handle in rec.handles.values():
            handle.stop(timeout=5.0)

        ended_at = utc_now()
        wall_duration = max(0.0, time.monotonic() - rec.monotonic_start)

        if rec.mic_path:
            repair_wav_header(rec.mic_path)
        if rec.system_path:
            repair_wav_header(rec.system_path)

        mic_dur = get_wav_duration(rec.mic_path) if rec.mic_path else 0.0
        sys_dur = get_wav_duration(rec.system_path) if rec.system_path else 0.0
        duration = max(mic_dur, sys_dur, wall_duration)

        final_mixed: Path | None = None
        if self.audio_cfg.generate_mixed_opus and rec.mixed_path:
            final_mixed = build_mixed_audio(rec.mic_path, rec.system_path, rec.mixed_path)

        mins, secs = divmod(int(round(duration)), 60)
        self.backend.send_notification(
            "Recording Saved",
            f"{rec.title} ({mins:02d}:{secs:02d})",
            enabled=self.audio_cfg.notify,
        )

        return {
            "meeting_id": rec.meeting_id,
            "ended_at": ended_at,
            "duration_seconds": round(duration, 2),
            "mic_path": str(rec.mic_path) if rec.mic_path and rec.mic_path.exists() else None,
            "system_path": str(rec.system_path) if rec.system_path and rec.system_path.exists() else None,
            "mixed_path": str(final_mixed) if final_mixed and final_mixed.exists() else None,
        }
