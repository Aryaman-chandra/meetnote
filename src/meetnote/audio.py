"""Cross-platform dual-track audio capture service for MeetNote."""

from __future__ import annotations

import logging
import os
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
from meetnote.models import AudioDevice, RecordingStatus, format_timestamp, utc_now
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


def concatenate_wav_files(part_paths: list[Path], output_path: Path) -> Path | None:
    """Concatenate one or more WAV segment files into a single continuous WAV and clean up parts."""
    valid_parts: list[Path] = []
    fallback_parts: list[Path] = []
    for p in part_paths:
        if not p.exists() or p.stat().st_size < 44:
            continue
        repair_wav_header(p)
        try:
            with wave.open(str(p), "rb") as wf:
                if wf.getnframes() > 0:
                    valid_parts.append(p)
                else:
                    fallback_parts.append(p)
        except (wave.Error, OSError) as exc:
            logger.warning("Skipping corrupt WAV segment %s: %s", p, exc)

    chosen = valid_parts or fallback_parts
    result: Path | None = None

    if len(chosen) == 1:
        only = chosen[0]
        if only != output_path:
            os.replace(only, output_path)
        result = output_path
    elif len(chosen) > 1:
        tmp_out = output_path.with_suffix(".concat.wav")
        try:
            with wave.open(str(chosen[0]), "rb") as first:
                nchannels = first.getnchannels()
                sampwidth = first.getsampwidth()
                framerate = first.getframerate()
            with wave.open(str(tmp_out), "wb") as out_wf:
                out_wf.setnchannels(nchannels)
                out_wf.setsampwidth(sampwidth)
                out_wf.setframerate(framerate)
                for part in chosen:
                    with wave.open(str(part), "rb") as in_wf:
                        while True:
                            frames = in_wf.readframes(65536)
                            if not frames:
                                break
                            out_wf.writeframes(frames)
            os.replace(tmp_out, output_path)
            result = output_path
        except Exception:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
            raise

    # Remove all temporary part files
    for p in part_paths:
        if p != output_path and p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    return result


def transcode_to_wav(
    source_path: Path,
    dest_wav_path: Path,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> Path:
    """Transcode any audio or video file into 16 kHz mono 16-bit PCM WAV using ffmpeg."""
    if not source_path.exists() or not source_path.is_file():
        raise FileNotFoundError(f"Audio/video file not found: {source_path}")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is required to import audio/video files. Please install ffmpeg.")

    dest_wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source_path),
        "-vn",
        "-ac",
        str(channels),
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        str(dest_wav_path),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        creationflags=flags,
    )
    if res.returncode != 0 or not dest_wav_path.exists() or dest_wav_path.stat().st_size < 44:
        err = res.stderr.strip() or f"ffmpeg exited with code {res.returncode}"
        raise RuntimeError(f"Failed to transcode '{source_path.name}': {err}")
    return dest_wav_path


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


def archive_wav_to_opus(wav_path: Path, bitrate: str = "48k") -> Path | None:
    """
    Compress a raw 16 kHz WAV track (~115 MB/hr) into Opus (~11 MB/hr, ~90% smaller)
    and remove the original WAV once the Opus file is verified non-empty.
    """
    if not wav_path.exists() or wav_path.suffix.lower() != ".wav" or not shutil.which("ffmpeg"):
        return None
    opus_path = wav_path.with_suffix(".opus")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(wav_path),
        "-c:a",
        "libopus",
        "-b:a",
        bitrate,
        str(opus_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False, creationflags=flags)
        if res.returncode == 0 and opus_path.exists() and opus_path.stat().st_size > 200:
            wav_path.unlink(missing_ok=True)
            return opus_path
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Failed to archive %s to opus: %s", wav_path, exc)
    return None


@dataclass
class _ActiveRecording:
    meeting_id: str
    title: str
    meeting_dir: Path
    started_at: datetime
    monotonic_segment_start: float | None
    mic_device: str | None
    system_device: str | None
    mic_path: Path | None
    system_path: Path | None
    mixed_path: Path | None
    accumulated_seconds: float = 0.0
    is_paused: bool = False
    segment_index: int = 0
    mic_parts: list[Path] = field(default_factory=list)
    system_parts: list[Path] = field(default_factory=list)
    handles: dict[str, TrackCaptureHandle] = field(default_factory=dict)


class AudioRecorder:
    """Thread-safe cross-platform dual-track audio recorder with segment-based pause/resume."""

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

    def _current_elapsed(self, rec: _ActiveRecording) -> float:
        if rec.is_paused or rec.monotonic_segment_start is None:
            return max(0.0, rec.accumulated_seconds)
        return max(0.0, rec.accumulated_seconds + (time.monotonic() - rec.monotonic_segment_start))

    def _start_segment_handles(
        self,
        plat: PlatformBackend,
        meeting_dir: Path,
        segment_index: int,
        mic_device: str | None,
        system_device: str | None,
    ) -> tuple[dict[str, TrackCaptureHandle], Path | None, Path | None]:
        mic_part = (meeting_dir / f"mic_part{segment_index}.wav") if mic_device else None
        sys_part = (meeting_dir / f"system_part{segment_index}.wav") if system_device else None
        handles: dict[str, TrackCaptureHandle] = {}

        try:
            if mic_device and mic_part:
                handles["mic"] = plat.start_track_capture(
                    mic_device,
                    "source",
                    mic_part,
                    sample_rate=self.audio_cfg.sample_rate,
                    channels=self.audio_cfg.channels,
                )
            if system_device and sys_part:
                handles["system"] = plat.start_track_capture(
                    system_device,
                    "monitor",
                    sys_part,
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

        return (
            handles,
            mic_part if "mic" in handles else None,
            sys_part if "system" in handles else None,
        )

    def status(self) -> RecordingStatus:
        with self._lock:
            if not self._active:
                return RecordingStatus(is_recording=False, is_paused=False)
            elapsed = self._current_elapsed(self._active)
            return RecordingStatus(
                is_recording=True,
                is_paused=self._active.is_paused,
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
            started_at = utc_now()
            mono_start = time.monotonic()

            handles, mic_part, sys_part = self._start_segment_handles(
                plat, meeting_dir, 0, resolved_mic, resolved_sys
            )

            mic_path = (meeting_dir / "mic.wav") if "mic" in handles else None
            sys_path = (meeting_dir / "system.wav") if "system" in handles else None
            mixed_path = meeting_dir / "mixed.opus"

            self._active = _ActiveRecording(
                meeting_id=meeting_id,
                title=title,
                meeting_dir=meeting_dir,
                started_at=started_at,
                monotonic_segment_start=mono_start,
                mic_device=resolved_mic if "mic" in handles else None,
                system_device=resolved_sys if "system" in handles else None,
                mic_path=mic_path,
                system_path=sys_path,
                mixed_path=mixed_path,
                accumulated_seconds=0.0,
                is_paused=False,
                segment_index=0,
                mic_parts=[mic_part] if mic_part else [],
                system_parts=[sys_part] if sys_part else [],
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

    def pause(self) -> RecordingStatus:
        with self._lock:
            if self._active is None:
                raise RuntimeError("No active recording to pause")
            if self._active.is_paused:
                raise RuntimeError("Recording is already paused")

            rec = self._active
            if rec.monotonic_segment_start is not None:
                rec.accumulated_seconds += max(0.0, time.monotonic() - rec.monotonic_segment_start)
            rec.monotonic_segment_start = None
            rec.is_paused = True

            handles = list(rec.handles.values())
            rec.handles.clear()
            for handle in handles:
                handle.stop(timeout=5.0)

            if rec.mic_parts:
                repair_wav_header(rec.mic_parts[-1])
            if rec.system_parts:
                repair_wav_header(rec.system_parts[-1])

            self.backend.send_notification(
                "Recording Paused",
                f"{rec.title} ({format_timestamp(rec.accumulated_seconds)})",
                enabled=self.audio_cfg.notify,
            )
            return self.status()

    def resume(self) -> RecordingStatus:
        with self._lock:
            if self._active is None:
                raise RuntimeError("No active recording to resume")
            if not self._active.is_paused:
                raise RuntimeError("Recording is not paused")

            rec = self._active
            next_idx = rec.segment_index + 1
            plat = self.backend
            mono_start = time.monotonic()
            handles, mic_part, sys_part = self._start_segment_handles(
                plat, rec.meeting_dir, next_idx, rec.mic_device, rec.system_device
            )

            rec.segment_index = next_idx
            if mic_part:
                rec.mic_parts.append(mic_part)
            if sys_part:
                rec.system_parts.append(sys_part)
            rec.handles = handles
            rec.monotonic_segment_start = mono_start
            rec.is_paused = False

            plat.send_notification(
                "Recording Resumed",
                rec.title,
                enabled=self.audio_cfg.notify,
            )
            return self.status()

    def stop(self) -> dict[str, object]:
        with self._lock:
            if self._active is None:
                raise RuntimeError("No active recording to stop")
            rec = self._active
            self._active = None

        if not rec.is_paused and rec.monotonic_segment_start is not None:
            rec.accumulated_seconds += max(0.0, time.monotonic() - rec.monotonic_segment_start)

        for handle in rec.handles.values():
            handle.stop(timeout=5.0)
        rec.handles.clear()

        ended_at = utc_now()

        final_mic = (
            concatenate_wav_files(rec.mic_parts, rec.mic_path)
            if rec.mic_path and rec.mic_parts
            else None
        )
        final_sys = (
            concatenate_wav_files(rec.system_parts, rec.system_path)
            if rec.system_path and rec.system_parts
            else None
        )

        mic_dur = get_wav_duration(final_mic) if final_mic else 0.0
        sys_dur = get_wav_duration(final_sys) if final_sys else 0.0
        duration = max(mic_dur, sys_dur, rec.accumulated_seconds)

        final_mixed: Path | None = None
        if self.audio_cfg.generate_mixed_opus and rec.mixed_path:
            final_mixed = build_mixed_audio(final_mic, final_sys, rec.mixed_path)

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
            "mic_path": str(final_mic) if final_mic and final_mic.exists() else None,
            "system_path": str(final_sys) if final_sys and final_sys.exists() else None,
            "mixed_path": str(final_mixed) if final_mixed and final_mixed.exists() else None,
        }
