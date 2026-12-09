"""Abstract cross-platform backend interfaces for OS audio capture, notifications, paths, and process management."""

from __future__ import annotations

import logging
import shutil
import signal
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from meetnote.models import AudioDevice

logger = logging.getLogger(__name__)


class TrackCaptureHandle(ABC):
    """Handle to an active single-track audio capture (microphone or system speaker output)."""

    @abstractmethod
    def is_alive(self) -> bool:
        """Return True if the capture stream is currently running."""

    @abstractmethod
    def get_error(self) -> str:
        """Return diagnostic error message if the capture failed."""

    @abstractmethod
    def stop(self, timeout: float = 5.0) -> None:
        """Stop capturing and cleanly flush/finalize the output WAV file."""


class FFmpegTrackHandle(TrackCaptureHandle):
    """Cross-platform ffmpeg subprocess handle that stops cleanly via stdin 'q' on all OSes."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def get_error(self) -> str:
        if self.proc.stderr:
            try:
                err = self.proc.stderr.read().decode("utf-8", errors="ignore").strip()
                if err:
                    return err
            except OSError:
                pass
        return f"ffmpeg exited with code {self.proc.returncode}"

    def stop(self, timeout: float = 5.0) -> None:
        if self.proc.poll() is None:
            # Sending 'q' over stdin flushes WAV headers cleanly on Linux, macOS, AND Windows!
            sent_quit = False
            if self.proc.stdin:
                try:
                    self.proc.stdin.write(b"q\n")
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
                    sent_quit = True
                except OSError:
                    pass

            if not sent_quit:
                try:
                    self.proc.send_signal(signal.SIGINT)
                except (OSError, ValueError, AttributeError):
                    self.proc.terminate()

            deadline = time.monotonic() + timeout
            try:
                self.proc.wait(timeout=max(0.2, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()

        for pipe in (self.proc.stdin, self.proc.stderr):
            if pipe and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass


class PlatformBackend(ABC):
    """OS-specific backend for paths, notifications, detached daemon spawning, and dual-track audio."""

    os_name: str = "unknown"

    @abstractmethod
    def default_data_dir(self) -> Path:
        """Return OS-appropriate application data directory."""

    @abstractmethod
    def default_config_path(self) -> Path:
        """Return OS-appropriate config.toml path."""

    @abstractmethod
    def send_notification(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        urgency: str = "normal",
    ) -> None:
        """Send a non-blocking OS desktop notification."""

    @abstractmethod
    def spawn_detached_daemon(self, python_executable: str, host: str, port: int) -> None:
        """Spawn the MeetNote daemon detached from the current terminal/process group."""

    @abstractmethod
    def list_audio_devices(self) -> list[AudioDevice]:
        """List available microphones (kind='source') and speaker monitors (kind='monitor')."""

    @abstractmethod
    def get_default_mic_device(self) -> str | None:
        """Resolve the default microphone device identifier."""

    @abstractmethod
    def get_default_system_monitor(self) -> str | None:
        """Resolve the default speaker loopback/monitor device identifier."""

    @abstractmethod
    def start_track_capture(
        self,
        device: str,
        kind: str,
        output_path: Path,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> TrackCaptureHandle:
        """Start recording a single audio device to 16-bit PCM WAV at output_path."""

    def doctor(self) -> dict[str, Any]:
        """Return OS diagnostics and actionable setup hints."""
        devices = self.list_audio_devices()
        mics = [d for d in devices if d.kind == "source"]
        monitors = [d for d in devices if d.kind == "monitor"]
        return {
            "os": self.os_name,
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "mic_count": len(mics),
            "monitor_count": len(monitors),
            "default_mic": self.get_default_mic_device(),
            "default_system_monitor": self.get_default_system_monitor(),
            "hints": [],
        }
