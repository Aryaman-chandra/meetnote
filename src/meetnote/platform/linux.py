"""Linux platform backend (PipeWire / PulseAudio, notify-send, XDG paths)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from meetnote.models import AudioDevice
from meetnote.platform.base import FFmpegTrackHandle, PlatformBackend, TrackCaptureHandle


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


class LinuxPlatformBackend(PlatformBackend):
    os_name = "linux"

    def default_data_dir(self) -> Path:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
        return base / "meetnote"

    def default_config_path(self) -> Path:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path.home() / ".config"
        return base / "meetnote" / "config.toml"

    def send_notification(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        urgency: str = "normal",
    ) -> None:
        if not enabled or not shutil.which("notify-send"):
            return
        try:
            subprocess.Popen(
                ["notify-send", "-a", "MeetNote", "-u", urgency, title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def spawn_detached_daemon(self, python_executable: str, host: str, port: int) -> None:
        subprocess.Popen(
            [python_executable, "-m", "meetnote", "daemon", "--host", host, "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def get_default_mic_device(self) -> str | None:
        val = _run_pactl("get-default-source")
        if val:
            return val
        for line in _run_pactl("info").splitlines():
            if line.startswith("Default Source:"):
                return line.split(":", 1)[1].strip()
        return None

    def get_default_system_monitor(self) -> str | None:
        sink = _run_pactl("get-default-sink")
        if not sink:
            for line in _run_pactl("info").splitlines():
                if line.startswith("Default Sink:"):
                    sink = line.split(":", 1)[1].strip()
                    break
        return f"{sink}.monitor" if sink else None

    def list_audio_devices(self) -> list[AudioDevice]:
        default_source = self.get_default_mic_device()
        default_monitor = self.get_default_system_monitor()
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

    def start_track_capture(
        self,
        device: str,
        kind: str,
        output_path: Path,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> TrackCaptureHandle:
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is required for audio recording on Linux")
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "pulse",
            "-fragment_size",
            "1024",
            "-i",
            device,
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate),
            "-c:a",
            "pcm_s16le",
            "-y",
            str(output_path),
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return FFmpegTrackHandle(proc)

    def doctor(self) -> dict[str, Any]:
        info = super().doctor()
        hints: list[str] = []
        if not info["ffmpeg_available"]:
            hints.append("Install ffmpeg (e.g. `sudo pacman -S ffmpeg` or `sudo apt install ffmpeg`).")
        if not shutil.which("pactl"):
            hints.append("Install PipeWire PulseAudio compat (`pipewire-pulse` / `pulseaudio-utils`) for `pactl`.")
        if not shutil.which("notify-send"):
            hints.append("Install `libnotify` (`notify-send`) for desktop recording notifications.")
        info["audio_backend"] = "pipewire/pulseaudio (pactl + ffmpeg)"
        info["hints"] = hints
        return info
