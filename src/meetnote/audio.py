"""Dual-track PipeWire / PulseAudio capture service for MeetNote."""

from __future__ import annotations

import logging
import shutil
import signal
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

logger = logging.getLogger(__name__)


def send_notification(
    title: str,
    body: str,
    *,
    enabled: bool = True,
    urgency: str = "normal",
) -> None:
    """Fire-and-forget desktop notification via notify-send."""
    if not enabled or not shutil.which("notify-send"):
        return
    try:
        subprocess.Popen(
            [
                "notify-send",
                "-a",
                "MeetNote",
                "-u",
                urgency,
                title,
                body,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _run_pactl(*args: str) -> str:
    if not shutil.which("pactl"):
        return ""
    try:
        proc = subprocess.run(
            ["pactl", *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def get_default_mic_device() -> str | None:
    val = _run_pactl("get-default-source")
    if val:
        return val
    # Fallback parsing `pactl info`
    for line in _run_pactl("info").splitlines():
        if line.startswith("Default Source:"):
            return line.split(":", 1)[1].strip()
    return None


def get_default_system_monitor() -> str | None:
    sink = _run_pactl("get-default-sink")
    if not sink:
        for line in _run_pactl("info").splitlines():
            if line.startswith("Default Sink:"):
                sink = line.split(":", 1)[1].strip()
                break
    return f"{sink}.monitor" if sink else None


def list_audio_devices() -> list[AudioDevice]:
    """List available PipeWire/PulseAudio microphones and speaker monitor sources."""
    default_source = get_default_mic_device()
    default_monitor = get_default_system_monitor()
    raw = _run_pactl("list", "sources")
    if not raw:
        return []

    devices: list[AudioDevice] = []
    current: dict[str, str] = {}

    def flush() -> None:
        name = current.get("Name")
        if not name:
            return
        is_monitor = name.endswith(".monitor") or "Monitor of" in current.get("Description", "")
        kind = "monitor" if is_monitor else "source"
        is_default = (name == default_monitor) if is_monitor else (name == default_source)
        devices.append(
            AudioDevice(
                name=name,
                description=current.get("Description", name),
                kind=kind,
                state=current.get("State", "UNKNOWN"),
                is_default=is_default,
            )
        )

    for line in raw.splitlines():
        if line.startswith("Source #"):
            flush()
            current = {}
            continue
        stripped = line.strip()
        for key in ("State:", "Name:", "Description:"):
            if stripped.startswith(key):
                current[key[:-1]] = stripped[len(key) :].strip()
                break
    flush()
    return devices


def resolve_capture_devices(
    mic_override: str | None,
    system_override: str | None,
    audio_cfg: AudioConfig,
) -> tuple[str | None, str | None]:
    """Resolve 'default' placeholders to concrete PipeWire/PulseAudio device names."""
    mic_req = (mic_override or audio_cfg.mic_device or "default").strip()
    sys_req = (system_override or audio_cfg.system_device or "default").strip()

    mic_dev = None if mic_req.lower() == "none" else (
        get_default_mic_device() if mic_req.lower() == "default" else mic_req
    )
    sys_dev = None if sys_req.lower() == "none" else (
        get_default_system_monitor() if sys_req.lower() == "default" else sys_req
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

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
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
    processes: dict[str, subprocess.Popen[bytes]] = field(default_factory=dict)


class AudioRecorder:
    """Thread-safe dual-track audio recorder backed by ffmpeg / PulseAudio-PipeWire."""

    def __init__(self, audio_cfg: AudioConfig) -> None:
        self.audio_cfg = audio_cfg
        self._lock = threading.RLock()
        self._active: _ActiveRecording | None = None

    def update_config(self, audio_cfg: AudioConfig) -> None:
        with self._lock:
            self.audio_cfg = audio_cfg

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

    def _spawn_ffmpeg_capture(self, device: str, output_path: Path) -> subprocess.Popen[bytes]:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "pulse",
            "-fragment_size",
            "1024",
            "-i",
            device,
            "-ac",
            str(self.audio_cfg.channels),
            "-ar",
            str(self.audio_cfg.sample_rate),
            "-c:a",
            "pcm_s16le",
            "-y",
            str(output_path),
        ]
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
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
            if not shutil.which("ffmpeg"):
                raise RuntimeError("ffmpeg is required for audio recording but was not found in PATH")

            resolved_mic, resolved_sys = resolve_capture_devices(
                mic_device, system_device, self.audio_cfg
            )
            if not resolved_mic and not resolved_sys:
                raise RuntimeError(
                    "No PipeWire/PulseAudio microphone or speaker monitor found. Check `pactl list sources`."
                )

            meeting_dir.mkdir(parents=True, exist_ok=True)
            mic_path = (meeting_dir / "mic.wav") if resolved_mic else None
            sys_path = (meeting_dir / "system.wav") if resolved_sys else None
            mixed_path = meeting_dir / "mixed.opus"

            processes: dict[str, subprocess.Popen[bytes]] = {}
            started_at = utc_now()
            mono_start = time.monotonic()

            try:
                if resolved_mic and mic_path:
                    processes["mic"] = self._spawn_ffmpeg_capture(resolved_mic, mic_path)
                if resolved_sys and sys_path:
                    processes["system"] = self._spawn_ffmpeg_capture(resolved_sys, sys_path)
            except Exception:
                for p in processes.values():
                    p.terminate()
                raise

            # Brief health check so immediate device errors fail fast
            time.sleep(0.15)
            dead_errors = []
            for track_name, proc in list(processes.items()):
                if proc.poll() is not None:
                    err = ""
                    if proc.stderr:
                        err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                    dead_errors.append(f"{track_name}: {err or f'exit code {proc.returncode}'}")
                    processes.pop(track_name, None)

            if not processes:
                raise RuntimeError(f"Failed to start audio capture: {'; '.join(dead_errors)}")
            if dead_errors:
                logger.warning("One audio track failed to start: %s", "; ".join(dead_errors))

            self._active = _ActiveRecording(
                meeting_id=meeting_id,
                title=title,
                started_at=started_at,
                monotonic_start=mono_start,
                mic_device=resolved_mic if "mic" in processes else None,
                system_device=resolved_sys if "system" in processes else None,
                mic_path=mic_path if "mic" in processes else None,
                system_path=sys_path if "system" in processes else None,
                mixed_path=mixed_path,
                processes=processes,
            )

            tracks_label = " + ".join(
                t for t, present in (("Mic", "mic" in processes), ("Speaker", "system" in processes)) if present
            )
            send_notification(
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

        # Send SIGINT first so ffmpeg flushes WAV headers cleanly
        for proc in rec.processes.values():
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    pass

        deadline = time.monotonic() + 5.0
        for proc in rec.processes.values():
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
            finally:
                if proc.stderr:
                    proc.stderr.close()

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
        send_notification(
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
