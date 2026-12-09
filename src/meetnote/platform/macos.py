"""macOS platform backend (AVFoundation via ffmpeg, osascript notifications, Application Support paths)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from meetnote.models import AudioDevice
from meetnote.platform.base import FFmpegTrackHandle, PlatformBackend, TrackCaptureHandle

# Virtual audio loopback drivers commonly used on macOS to capture system speaker output
_MACOS_LOOPBACK_PATTERNS = (
    "blackhole",
    "loopback",
    "soundflower",
    "background music",
    "vb-cable",
    "existential audio",
    "aggregate",
    "multi-output",
)


def parse_avfoundation_audio_devices(ffmpeg_stderr: str) -> list[AudioDevice]:
    """Parse `ffmpeg -f avfoundation -list_devices true -i ""` output into AudioDevices."""
    devices: list[AudioDevice] = []
    in_audio_section = False
    first_mic_seen = False
    first_monitor_seen = False

    for line in ffmpeg_stderr.splitlines():
        if "AVFoundation audio devices:" in line:
            in_audio_section = True
            continue
        if "AVFoundation video devices:" in line:
            in_audio_section = False
            continue
        if not in_audio_section:
            continue

        m = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if not m:
            continue
        idx, desc = m.group(1), m.group(2).strip()
        lower = desc.lower()
        is_loopback = any(pat in lower for pat in _MACOS_LOOPBACK_PATTERNS)
        kind = "monitor" if is_loopback else "source"
        is_default = False
        if kind == "monitor" and not first_monitor_seen:
            is_default = True
            first_monitor_seen = True
        elif kind == "source" and not first_mic_seen:
            is_default = True
            first_mic_seen = True

        devices.append(
            AudioDevice(
                name=f":{idx}",
                description=desc,
                kind=kind,
                state="AVAILABLE",
                is_default=is_default,
            )
        )
    return devices


class MacOSPlatformBackend(PlatformBackend):
    os_name = "macos"

    def _app_support_dir(self) -> Path:
        return Path.home() / "Library" / "Application Support" / "MeetNote"

    def default_data_dir(self) -> Path:
        return self._app_support_dir() / "data"

    def default_config_path(self) -> Path:
        return self._app_support_dir() / "config.toml"

    def send_notification(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        urgency: str = "normal",
    ) -> None:
        if not enabled or not shutil.which("osascript"):
            return
        safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
        safe_body = body.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{safe_body}" with title "MeetNote" subtitle "{safe_title}"'
        try:
            subprocess.Popen(
                ["osascript", "-e", script],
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

    def list_audio_devices(self) -> list[AudioDevice]:
        if not shutil.which("ffmpeg"):
            return []
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            return parse_avfoundation_audio_devices(proc.stderr)
        except (OSError, subprocess.SubprocessError):
            return []

    def get_default_mic_device(self) -> str | None:
        devices = self.list_audio_devices()
        for d in devices:
            if d.kind == "source" and d.is_default:
                return d.name
        for d in devices:
            if d.kind == "source":
                return d.name
        return None

    def get_default_system_monitor(self) -> str | None:
        devices = self.list_audio_devices()
        for d in devices:
            if d.kind == "monitor" and d.is_default:
                return d.name
        for d in devices:
            if d.kind == "monitor":
                return d.name
        return None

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
            raise RuntimeError("ffmpeg is required for audio recording on macOS (`brew install ffmpeg`)")

        # AVFoundation audio input syntax is `:<index_or_name>`
        av_input = device if device.startswith(":") else f":{device}"
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "avfoundation",
            "-i",
            av_input,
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
            hints.append("Install ffmpeg via Homebrew: `brew install ffmpeg`.")
        if info["monitor_count"] == 0:
            hints.append(
                "No macOS loopback device detected for speaker capture. Install BlackHole "
                "(`brew install blackhole-2ch`) and create a Multi-Output Device in Audio MIDI Setup "
                "(combining your speakers/headphones + BlackHole 2ch)."
            )
        info["audio_backend"] = "avfoundation (ffmpeg + BlackHole/loopback)"
        info["hints"] = hints
        return info
