"""Cross-platform backend tests (Linux, macOS AVFoundation, Windows WASAPI/DirectShow, AudioRecorder)."""

from __future__ import annotations

import array
import struct
import wave
from pathlib import Path

from fastapi.testclient import TestClient

from meetnote.audio import AudioRecorder, get_wav_duration
from meetnote.config import AppConfig, AudioConfig, ConfigManager
from meetnote.models import AudioDevice
from meetnote.platform import (
    LinuxPlatformBackend,
    MacOSPlatformBackend,
    PlatformBackend,
    TrackCaptureHandle,
    WindowsPlatformBackend,
    create_platform_backend,
)
from meetnote.platform.macos import parse_avfoundation_audio_devices
from meetnote.platform.windows import _resample_int16_mono, parse_dshow_audio_devices
from meetnote.server import create_app
from meetnote.service import MeetNoteService


def test_platform_factory_selection() -> None:
    assert isinstance(create_platform_backend("linux"), LinuxPlatformBackend)
    assert isinstance(create_platform_backend("darwin"), MacOSPlatformBackend)
    assert isinstance(create_platform_backend("win32"), WindowsPlatformBackend)


def test_macos_paths_and_avfoundation_parser() -> None:
    mac = MacOSPlatformBackend()
    assert "Library/Application Support/MeetNote" in mac.default_config_path().as_posix()
    assert mac.default_config_path().name == "config.toml"
    assert "Library/Application Support/MeetNote/data" in mac.default_data_dir().as_posix()

    sample_stderr = """
[AVFoundation indev @ 0x7f] AVFoundation video devices:
[AVFoundation indev @ 0x7f] [0] FaceTime HD Camera
[AVFoundation indev @ 0x7f] AVFoundation audio devices:
[AVFoundation indev @ 0x7f] [0] MacBook Pro Microphone
[AVFoundation indev @ 0x7f] [1] BlackHole 2ch
[AVFoundation indev @ 0x7f] [2] External USB Mic
"""
    devices = parse_avfoundation_audio_devices(sample_stderr)
    assert len(devices) == 3
    assert devices[0] == AudioDevice(
        name=":0",
        description="MacBook Pro Microphone",
        kind="source",
        state="AVAILABLE",
        is_default=True,
    )
    assert devices[1] == AudioDevice(
        name=":1",
        description="BlackHole 2ch",
        kind="monitor",
        state="AVAILABLE",
        is_default=True,
    )
    assert devices[2].kind == "source" and not devices[2].is_default


def test_windows_paths_dshow_parser_and_wasapi_resampler(monkeypatch) -> None:
    monkeypatch.setenv("APPDATA", "/fake/roaming")
    monkeypatch.setenv("LOCALAPPDATA", "/fake/local")
    win = WindowsPlatformBackend()
    assert win.default_config_path() == Path("/fake/roaming/MeetNote/config.toml")
    assert win.default_data_dir() == Path("/fake/local/MeetNote")

    sample_dshow = """
[dshow @ 000001] "HD Pro Webcam C920" (video)
[dshow @ 000001] "Microphone (Realtek High Definition Audio)" (audio)
[dshow @ 000001] "Stereo Mix (Realtek High Definition Audio)" (audio)
"""
    devices = parse_dshow_audio_devices(sample_dshow)
    assert len(devices) == 2
    assert devices[0].name == "dshow:Microphone (Realtek High Definition Audio)"
    assert devices[0].kind == "source" and devices[0].is_default
    assert devices[1].name == "dshow:Stereo Mix (Realtek High Definition Audio)"
    assert devices[1].kind == "monitor" and devices[1].is_default

    # 48 kHz stereo -> 16 kHz mono (exact 3:1 downsampling + stereo average)
    frames_48k = 4800  # 0.1s
    stereo = array.array("h", [1000, 3000] * frames_48k)
    mono_16k_bytes = _resample_int16_mono(stereo.tobytes(), src_rate=48000, src_channels=2, dst_rate=16000)
    mono_samples = array.array("h")
    mono_samples.frombytes(mono_16k_bytes)
    assert len(mono_samples) == 1600
    assert mono_samples[10] == 2000


class _DummyHandle(TrackCaptureHandle):
    def __init__(self, out_path: Path) -> None:
        self.out_path = out_path
        self.alive = True
        self.stopped = False

    def is_alive(self) -> bool:
        return self.alive

    def get_error(self) -> str:
        return ""

    def stop(self, timeout: float = 5.0) -> None:
        self.alive = False
        self.stopped = True
        with wave.open(str(self.out_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(struct.pack("<" + "h" * 8000, *([0] * 8000)))


class _DummyPlatform(PlatformBackend):
    os_name = "mock-os"

    def __init__(self) -> None:
        self.notifications: list[tuple[str, str]] = []

    def default_data_dir(self) -> Path:
        return Path("/tmp/mock-data")

    def default_config_path(self) -> Path:
        return Path("/tmp/mock-config.toml")

    def send_notification(self, title: str, body: str, *, enabled: bool = True, urgency: str = "normal") -> None:
        if enabled:
            self.notifications.append((title, body))

    def spawn_detached_daemon(self, python_executable: str, host: str, port: int) -> None:
        pass

    def list_audio_devices(self) -> list[AudioDevice]:
        return [
            AudioDevice(name="mock-mic", description="Mock Mic", kind="source", is_default=True),
            AudioDevice(name="mock-spk", description="Mock Loopback", kind="monitor", is_default=True),
        ]

    def get_default_mic_device(self) -> str | None:
        return "mock-mic"

    def get_default_system_monitor(self) -> str | None:
        return "mock-spk"

    def start_track_capture(self, device: str, kind: str, output_path: Path, *, sample_rate: int = 16000, channels: int = 1) -> TrackCaptureHandle:
        return _DummyHandle(output_path)


def test_audio_recorder_uses_platform_backend(tmp_path: Path) -> None:
    plat = _DummyPlatform()
    cfg = AudioConfig(generate_mixed_opus=False, notify=True)
    rec = AudioRecorder(cfg, backend=plat)

    st = rec.start("m1", "Cross-Platform Test", tmp_path)
    assert st.is_recording
    assert st.mic_device == "mock-mic"
    assert st.system_device == "mock-spk"

    res = rec.stop()
    assert res["meeting_id"] == "m1"
    assert get_wav_duration(Path(res["mic_path"])) == 0.5
    assert get_wav_duration(Path(res["system_path"])) == 0.5
    assert [n[0] for n in plat.notifications] == ["Recording Started", "Recording Saved"]


def test_doctor_endpoint(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(path=tmp_path / "config.toml")
    cfg_mgr.save(AppConfig(data_dir=str(tmp_path / "data")))
    app = create_app(MeetNoteService(cfg_mgr))
    client = TestClient(app)

    r = client.get("/api/doctor")
    assert r.status_code == 200
    body = r.json()
    assert body["os"] in ("linux", "macos", "windows")
    assert "audio_backend" in body
    assert "providers" in body
