"""Windows platform backend (native WASAPI loopback via PyAudioWPatch + DirectShow ffmpeg fallback)."""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any

from meetnote.models import AudioDevice
from meetnote.platform.base import FFmpegTrackHandle, PlatformBackend, TrackCaptureHandle

logger = logging.getLogger(__name__)

_WIN_LOOPBACK_PATTERNS = (
    "stereo mix",
    "what u hear",
    "loopback",
    "cable output",
    "voicemeeter",
    "virtual audio",
)


def _has_pyaudiowpatch() -> bool:
    return importlib.util.find_spec("pyaudiowpatch") is not None


def _resample_int16_mono(
    raw_bytes: bytes,
    src_rate: int,
    src_channels: int,
    dst_rate: int = 16000,
) -> bytes:
    """Fast pure-stdlib/numpy downmix & linear resample from native WASAPI PCM to 16 kHz mono int16."""
    import array

    samples = array.array("h")
    samples.frombytes(raw_bytes)
    if not samples:
        return b""

    # Downmix multi-channel to mono
    if src_channels > 1:
        frame_count = len(samples) // src_channels
        mono = array.array(
            "h",
            (
                sum(samples[i * src_channels : (i + 1) * src_channels]) // src_channels
                for i in range(frame_count)
            ),
        )
    else:
        mono = samples

    if src_rate == dst_rate or len(mono) <= 1:
        return mono.tobytes()

    # Fast integer/linear resample
    ratio = src_rate / float(dst_rate)
    out_len = max(1, int(len(mono) / ratio))
    out = array.array("h")
    max_idx = len(mono) - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx >= max_idx:
            out.append(mono[max_idx])
        else:
            val = int(mono[idx] * (1.0 - frac) + mono[idx + 1] * frac)
            out.append(max(-32768, min(32767, val)))
    return out.tobytes()


class _WASAPITrackHandle(TrackCaptureHandle):
    """Background thread capturing native Windows WASAPI mic or speaker loopback directly to 16 kHz WAV."""

    def __init__(
        self,
        device_index: int,
        output_path: Path,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> None:
        self.device_index = device_index
        self.output_path = output_path
        self.target_rate = sample_rate
        self.target_channels = channels
        self._stop_event = threading.Event()
        self._error: str = ""
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def _run(self) -> None:
        import pyaudiowpatch as pyaudio  # type: ignore[import-not-found]

        pa = pyaudio.PyAudio()
        stream = None
        wf = None
        try:
            dev_info = pa.get_device_info_by_index(self.device_index)
            native_rate = int(dev_info.get("defaultSampleRate", 48000))
            native_channels = max(1, int(dev_info.get("maxInputChannels", 2)))
            frames_per_buffer = max(512, int(native_rate * 0.05))  # 50ms chunks

            wf = wave.open(str(self.output_path), "wb")
            wf.setnchannels(self.target_channels)
            wf.setsampwidth(2)
            wf.setframerate(self.target_rate)

            stream = pa.open(
                format=pyaudio.paInt16,
                channels=native_channels,
                rate=native_rate,
                input=True,
                input_device_index=self.device_index,
                frames_per_buffer=frames_per_buffer,
            )
            self._ready.set()

            while not self._stop_event.is_set():
                data = stream.read(frames_per_buffer, exception_on_overflow=False)
                pcm = _resample_int16_mono(
                    data, native_rate, native_channels, dst_rate=self.target_rate
                )
                if pcm:
                    wf.writeframes(pcm)
        except Exception as exc:
            self._error = str(exc)
            self._ready.set()
            logger.error("WASAPI capture error on device %s: %s", self.device_index, exc)
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
            try:
                pa.terminate()
            except Exception:
                pass

    def is_alive(self) -> bool:
        return self._thread.is_alive() and not self._error

    def get_error(self) -> str:
        return self._error or "WASAPI capture stopped unexpectedly"

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._thread.join(timeout=timeout)


def parse_dshow_audio_devices(ffmpeg_stderr: str) -> list[AudioDevice]:
    """Parse `ffmpeg -f dshow -list_devices true -i dummy` output into AudioDevices."""
    devices: list[AudioDevice] = []
    first_mic = False
    first_mon = False

    for line in ffmpeg_stderr.splitlines():
        m = re.search(r'"([^"]+)"\s*\(audio\)', line)
        if not m:
            continue
        name = m.group(1).strip()
        is_loopback = any(pat in name.lower() for pat in _WIN_LOOPBACK_PATTERNS)
        kind = "monitor" if is_loopback else "source"
        is_default = False
        if kind == "monitor" and not first_mon:
            is_default = True
            first_mon = True
        elif kind == "source" and not first_mic:
            is_default = True
            first_mic = True
        devices.append(
            AudioDevice(
                name=f"dshow:{name}",
                description=name,
                kind=kind,
                state="AVAILABLE",
                is_default=is_default,
            )
        )
    return devices


class WindowsPlatformBackend(PlatformBackend):
    os_name = "windows"

    def default_data_dir(self) -> Path:
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "MeetNote"

    def default_config_path(self) -> Path:
        base = os.environ.get("APPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Roaming") / "MeetNote" / "config.toml"

    def send_notification(
        self,
        title: str,
        body: str,
        *,
        enabled: bool = True,
        urgency: str = "normal",
    ) -> None:
        if not enabled or not shutil.which("powershell"):
            return
        safe_title = title.replace("'", "''")
        safe_body = body.replace("'", "''")
        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
            "ContentType = WindowsRuntime] | Out-Null; "
            "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
            "$nodes = $xml.GetElementsByTagName('text'); "
            f"$nodes.Item(0).AppendChild($xml.CreateTextNode('MeetNote: {safe_title}')) | Out-Null; "
            f"$nodes.Item(1).AppendChild($xml.CreateTextNode('{safe_body}')) | Out-Null; "
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('MeetNote').Show($toast)"
        )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
        except OSError:
            pass

    def daemon_log_path(self) -> Path:
        log_dir = self.default_data_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / "daemon.log"

    def spawn_detached_daemon(self, python_executable: str, host: str, port: int) -> None:
        flags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        log_file = None
        try:
            log_path = self.daemon_log_path()
            # Simple rotation: keep previous log if current exceeds 5 MB
            if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
                backup = log_path.with_suffix(".log.1")
                if backup.exists():
                    backup.unlink(missing_ok=True)
                log_path.rename(backup)
            log_file = log_path.open("ab")
        except OSError as exc:
            logger.debug("Could not open daemon log file: %s", exc)

        out_target = log_file if log_file is not None else subprocess.DEVNULL
        try:
            subprocess.Popen(
                [python_executable, "-m", "meetnote", "daemon", "--host", host, "--port", str(port)],
                stdin=subprocess.DEVNULL,
                stdout=out_target,
                stderr=subprocess.STDOUT if log_file is not None else subprocess.DEVNULL,
                creationflags=flags,
            )
        finally:
            if log_file is not None:
                log_file.close()

    def _list_wasapi_devices(self) -> list[AudioDevice]:
        import pyaudiowpatch as pyaudio  # type: ignore[import-not-found]

        devices: list[AudioDevice] = []
        pa = pyaudio.PyAudio()
        try:
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_in_idx = int(wasapi_info.get("defaultInputDevice", -1))
            default_out_idx = int(wasapi_info.get("defaultOutputDevice", -1))
            default_out_name = (
                str(pa.get_device_info_by_index(default_out_idx).get("name", ""))
                if default_out_idx >= 0
                else ""
            )

            for i in range(pa.get_device_count()):
                info = pa.get_device_info_by_index(i)
                if info.get("hostApi") != wasapi_info["index"]:
                    continue
                if int(info.get("maxInputChannels", 0)) <= 0:
                    continue
                is_loopback = bool(info.get("isLoopbackDevice", False))
                name = str(info.get("name", f"Device {i}"))
                kind = "monitor" if is_loopback else "source"
                if is_loopback:
                    is_default = bool(default_out_name and default_out_name in name)
                else:
                    is_default = i == default_in_idx
                devices.append(
                    AudioDevice(
                        name=f"wasapi:{i}",
                        description=name,
                        kind=kind,
                        state="AVAILABLE",
                        is_default=is_default,
                    )
                )
        except Exception as exc:
            logger.warning("WASAPI device enumeration failed: %s", exc)
        finally:
            pa.terminate()
        return devices

    def list_audio_devices(self) -> list[AudioDevice]:
        if _has_pyaudiowpatch():
            wasapi = self._list_wasapi_devices()
            if wasapi:
                return wasapi
        if not shutil.which("ffmpeg"):
            return []
        try:
            proc = subprocess.run(
                ["ffmpeg", "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            return parse_dshow_audio_devices(proc.stderr)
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
        if device.startswith("wasapi:"):
            if not _has_pyaudiowpatch():
                raise RuntimeError("Install Windows WASAPI support: `uv sync --extra windows`")
            idx = int(device.split(":", 1)[1])
            return _WASAPITrackHandle(
                idx, output_path, sample_rate=sample_rate, channels=channels
            )

        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is required for DirectShow capture on Windows")
        dshow_name = device.split(":", 1)[1] if device.startswith("dshow:") else device
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "dshow",
            "-i",
            f"audio={dshow_name}",
            "-ac",
            str(channels),
            "-ar",
            str(sample_rate),
            "-c:a",
            "pcm_s16le",
            "-y",
            str(output_path),
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        return FFmpegTrackHandle(proc)

    def doctor(self) -> dict[str, Any]:
        info = super().doctor()
        has_wasapi = _has_pyaudiowpatch()
        hints: list[str] = []
        if not has_wasapi:
            hints.append(
                "Install native Windows WASAPI loopback support (zero virtual cables needed): "
                "`uv sync --extra windows` (installs PyAudioWPatch)."
            )
        if not info["ffmpeg_available"]:
            hints.append("Install ffmpeg (`winget install Gyan.FFmpeg`) for mixed.opus playback generation.")
        info["audio_backend"] = (
            "WASAPI loopback (PyAudioWPatch)" if has_wasapi else "DirectShow (ffmpeg fallback)"
        )
        info["daemon_log"] = str(self.default_data_dir() / "logs" / "daemon.log")
        info["hints"] = hints
        return info
