"""Tests for Mid-Meeting Bookmarks, Pause/Resume Recording, and Manual Audio/Video Import."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meetnote.audio import AudioRecorder, get_wav_duration
from meetnote.config import AppConfig, AudioConfig, ConfigManager
from meetnote.mcp_server import create_mcp_server
from meetnote.models import (
    AudioDevice,
    Bookmark,
    MeetingNotes,
    MeetingStatus,
    ProcessRequest,
    SaveNotesRequest,
    StartRecordingRequest,
    TranscriptSegment,
)
from meetnote.platform.base import PlatformBackend, TrackCaptureHandle
from meetnote.providers import ProviderHub
from meetnote.providers.base import LLMProvider, STTProvider
from meetnote.providers.llm import build_extraction_prompt
from meetnote.server import create_app
from meetnote.service import MeetNoteService
from meetnote.storage import render_notes_markdown, render_transcript_markdown


def _write_wav(path: Path, duration_sec: float = 0.5, rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(round(duration_sec * rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * n_frames, *([0] * n_frames)))


class _SegmentDummyHandle(TrackCaptureHandle):
    """Writes a deterministic WAV segment of `segment_duration` seconds on stop."""

    def __init__(self, output_path: Path, segment_duration: float = 0.5) -> None:
        self.output_path = output_path
        self.segment_duration = segment_duration
        self._alive = True

    def is_alive(self) -> bool:
        return self._alive

    def stop(self, timeout: float = 5.0) -> None:
        if self._alive:
            _write_wav(self.output_path, duration_sec=self.segment_duration)
            self._alive = False

    def get_error(self) -> str:
        return ""


class _MockPlatform(PlatformBackend):
    os_name = "mock-os"

    def __init__(self, segment_duration: float = 0.5) -> None:
        self.segment_duration = segment_duration
        self.notifications: list[tuple[str, str]] = []
        self.capture_paths: list[Path] = []

    def default_data_dir(self) -> Path:
        return Path("/tmp/mock-data")

    def default_config_path(self) -> Path:
        return Path("/tmp/mock-config.toml")

    def send_notification(
        self, title: str, body: str, *, enabled: bool = True, urgency: str = "normal"
    ) -> None:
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

    def start_track_capture(
        self,
        device: str,
        kind: str,
        output_path: Path,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> TrackCaptureHandle:
        self.capture_paths.append(output_path)
        return _SegmentDummyHandle(output_path, segment_duration=self.segment_duration)


class _SimpleSTT(STTProvider):
    name = "simple-stt"
    description = "Simple test STT"

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        return True, None

    def transcribe(
        self,
        audio_path: Path,
        *,
        track: str,
        speaker: str,
        config: AppConfig,
        model_override: str | None = None,
        language_override: str | None = None,
        on_progress=None,
    ) -> list[TranscriptSegment]:
        return [
            TranscriptSegment(
                start=12.0,
                end=18.0,
                speaker=speaker,
                track=track,
                text="We approved the Q4 budget of 250k.",
            )
        ]


class _BookmarkCapturingLLM(LLMProvider):
    name = "bookmark-llm"
    description = "Captures bookmarks passed from pipeline"

    def __init__(self) -> None:
        self.received_bookmarks: list[Bookmark] = []
        self.last_prompt: str = ""

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        return True, None

    async def extract_notes(
        self,
        *,
        meeting_title: str,
        segments: list[TranscriptSegment],
        config: AppConfig,
        model_override: str | None = None,
        extra_instructions: str | None = None,
        bookmarks: list[Bookmark] | None = None,
        on_progress=None,
    ) -> MeetingNotes | None:
        self.received_bookmarks = list(bookmarks or [])
        transcript_text = "\n".join(f"[{s.start_formatted}] {s.speaker}: {s.text}" for s in segments)
        self.last_prompt = build_extraction_prompt(
            meeting_title,
            transcript_text,
            extra_instructions=extra_instructions,
            bookmarks=bookmarks,
        )
        return MeetingNotes(overview="Budget approved.", generated_by=self.name)


@pytest.fixture()
def mock_platform() -> _MockPlatform:
    return _MockPlatform(segment_duration=0.5)


@pytest.fixture()
def svc_bundle(tmp_path: Path, mock_platform: _MockPlatform):
    cfg_path = tmp_path / "config.toml"
    cfg_mgr = ConfigManager(path=cfg_path)
    cfg = AppConfig(data_dir=str(tmp_path / "data"))
    cfg.audio.notify = True
    cfg.audio.generate_mixed_opus = True
    cfg_mgr.save(cfg)

    llm = _BookmarkCapturingLLM()
    hub = ProviderHub()
    hub.stt.register("simple-stt", _SimpleSTT())
    hub.llm.register("bookmark-llm", llm)

    svc = MeetNoteService(config_manager=cfg_mgr, providers=hub)
    svc.recorder = AudioRecorder(svc.config.audio, backend=mock_platform)
    return svc, mock_platform, llm


# ----------------------------------------------------------------------
# 1. Mid-Meeting Bookmarks
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_live_and_retroactive_bookmarks_markdown_prompt_rest_mcp(svc_bundle) -> None:
    svc, plat, llm = svc_bundle

    # Start a live recording and add a live bookmark (meeting_id=None)
    rec = svc.start_recording(StartRecordingRequest(title="Q4 Budget Sync"))
    assert rec.is_recording and rec.meeting_id is not None
    meeting_id = rec.meeting_id

    live_bm = svc.add_bookmark(label="Q4 budget sign-off")
    assert live_bm.label == "Q4 budget sign-off"
    assert live_bm.timestamp_seconds >= 0.0
    assert any(n[0].startswith("Bookmark Added [") for n in plat.notifications)

    # Stop recording
    meeting = svc.stop_recording()
    assert len(meeting.bookmarks) == 1

    # Persisted inside meeting.json
    meta_json = json.loads((Path(meeting.directory) / "meeting.json").read_text(encoding="utf-8"))
    assert len(meta_json["bookmarks"]) == 1
    assert meta_json["bookmarks"][0]["label"] == "Q4 budget sign-off"

    # Retroactive bookmark at explicit timestamp via service
    retro_bm = svc.add_bookmark(meeting_id=meeting_id, label="Action owner assigned", timestamp_seconds=75.0)
    assert retro_bm.timestamp_formatted == "01:15"

    detail = svc.get_meeting_detail(meeting_id)
    assert len(detail.bookmarks) == 2
    assert [b.label for b in detail.bookmarks] == ["Q4 budget sign-off", "Action owner assigned"]

    # Pipeline passes bookmarks into LLM provider & prompt
    processed = await svc.process_meeting(
        meeting_id,
        ProcessRequest(stt_provider="simple-stt", llm_provider="bookmark-llm"),
    )
    assert len(llm.received_bookmarks) == 2
    assert "User-Bookmarked Key Moments" in llm.last_prompt
    assert "[01:15] Action owner assigned" in llm.last_prompt
    assert "Q4 budget sign-off" in llm.last_prompt

    # Markdown exports cleanly include Bookmarks section
    tr_md = render_transcript_markdown(processed.meeting, processed.transcript)
    notes_md = render_notes_markdown(processed.meeting, processed.notes)
    assert "## Bookmarks" in tr_md
    assert "**[01:15]** Action owner assigned" in tr_md
    assert "## Bookmarks" in notes_md
    assert "**[01:15]** Action owner assigned" in notes_md

    # MCP tools add_bookmark, list_bookmarks, and analyze_meeting prompt
    mcp = create_mcp_server(service=svc)
    add_res = await mcp.call_tool(
        "add_bookmark",
        {"meeting_id": meeting_id, "label": "Security follow-up", "timestamp_seconds": 130.0},
    )
    added = json.loads(add_res.content[0].text)
    assert added["label"] == "Security follow-up"

    list_res = await mcp.call_tool("list_bookmarks", {"meeting_id": meeting_id})
    listed = json.loads(list_res.content[0].text)
    assert len(listed) == 3
    assert any(b["label"] == "Security follow-up" for b in listed)

    prompt = await mcp.get_prompt("analyze_meeting", {"meeting_id": meeting_id})
    prompt_text = "".join(getattr(m.content, "text", "") for m in prompt.messages)
    assert "User-Bookmarked Key Moments" in prompt_text
    assert "[02:10] Security follow-up" in prompt_text

    # REST API: add & delete bookmarks on meeting, plus live recording bookmark
    app = create_app(service=svc)
    client = TestClient(app)

    r_add = client.post(
        f"/api/meetings/{meeting_id}/bookmarks",
        json={"label": "REST bookmark", "timestamp_seconds": 42.0},
    )
    assert r_add.status_code == 200
    rest_bm_id = r_add.json()["id"]

    r_del = client.delete(f"/api/meetings/{meeting_id}/bookmarks/{rest_bm_id}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert all(b["id"] != rest_bm_id for b in r_del.json()["meeting"]["bookmarks"])

    # Live bookmark via REST while not recording -> 409
    assert client.post("/api/recording/bookmark", json={"label": "Nope"}).status_code == 409

    # Live bookmark via REST while recording -> 200
    assert client.post("/api/recording/start", json={"title": "Live REST Mark"}).status_code == 200
    r_live = client.post("/api/recording/bookmark", json={"label": "Hot moment"})
    assert r_live.status_code == 200
    assert r_live.json()["label"] == "Hot moment"
    assert client.post("/api/recording/stop", json={}).status_code == 200


# ----------------------------------------------------------------------
# 2. Pause / Resume Multi-Segment Recording & WAV Concatenation
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_pause_resume_concatenation_and_elapsed_clock(tmp_path: Path) -> None:
    plat = _MockPlatform(segment_duration=0.5)
    cfg = AudioConfig(generate_mixed_opus=False, notify=True)
    rec = AudioRecorder(cfg, backend=plat)

    # Start segment 0
    st0 = rec.start("m_pause", "Pause Test", tmp_path)
    assert st0.is_recording and not st0.is_paused
    time.sleep(0.1)

    # Pause -> freezes elapsed clock, repairs part0
    st_paused = rec.pause()
    assert st_paused.is_recording and st_paused.is_paused
    frozen_elapsed = st_paused.elapsed_seconds
    time.sleep(0.35)
    st_still_paused = rec.status()
    assert st_still_paused.is_paused is True
    assert st_still_paused.elapsed_seconds == frozen_elapsed

    # Resume -> starts part1, unfreezes elapsed clock
    st_resumed = rec.resume()
    assert st_resumed.is_recording and not st_resumed.is_paused
    assert st_resumed.elapsed_seconds >= frozen_elapsed
    # Verify pause duration (0.35s) was NOT added to elapsed_seconds
    assert st_resumed.elapsed_seconds < frozen_elapsed + 0.30

    # Stop while active -> concatenates part0 (0.5s) + part1 (0.5s) = 1.0s
    res = rec.stop()
    mic_wav = Path(res["mic_path"])
    sys_wav = Path(res["system_path"])
    assert mic_wav.name == "mic.wav" and mic_wav.exists()
    assert sys_wav.name == "system.wav" and sys_wav.exists()
    assert get_wav_duration(mic_wav) == pytest.approx(1.0, abs=0.01)
    assert get_wav_duration(sys_wav) == pytest.approx(1.0, abs=0.01)
    assert res["duration_seconds"] == pytest.approx(1.0, abs=0.05)

    # Temporary part files must be cleaned up
    assert list(tmp_path.glob("*_part*.wav")) == []
    assert [n[0] for n in plat.notifications] == [
        "Recording Started",
        "Recording Paused",
        "Recording Resumed",
        "Recording Saved",
    ]


@pytest.mark.asyncio
async def test_stop_while_paused_and_rest_mcp_pause_controls(svc_bundle) -> None:
    svc, plat, _ = svc_bundle
    app = create_app(service=svc)
    client = TestClient(app)

    # Start -> Pause -> Stop while paused via REST API
    assert client.post("/api/recording/start", json={"title": "Stop While Paused"}).status_code == 200
    r_pause = client.post("/api/recording/pause")
    assert r_pause.status_code == 200
    assert r_pause.json()["is_paused"] is True

    # Health reflects paused state
    r_health = client.get("/api/health")
    assert r_health.json()["recording"] is True
    assert r_health.json()["paused"] is True

    # Pausing again -> 409
    assert client.post("/api/recording/pause").status_code == 409

    # Stop while paused works cleanly
    r_stop = client.post("/api/recording/stop", json={})
    assert r_stop.status_code == 200
    stopped = r_stop.json()
    assert stopped["status"] == "recorded"
    assert get_wav_duration(Path(stopped["audio"]["mic_path"])) == pytest.approx(0.5, abs=0.01)
    assert list(Path(stopped["directory"]).glob("*_part*.wav")) == []

    # Toggle-pause and MCP pause_recording / resume_recording
    mcp = create_mcp_server(service=svc)
    assert client.post("/api/recording/start", json={"title": "MCP Pause Test"}).status_code == 200

    p_res = await mcp.call_tool("pause_recording", {})
    assert json.loads(p_res.content[0].text)["is_paused"] is True

    res_res = await mcp.call_tool("resume_recording", {})
    assert json.loads(res_res.content[0].text)["is_paused"] is False

    tp1 = client.post("/api/recording/toggle-pause")
    assert tp1.status_code == 200 and tp1.json()["is_paused"] is True
    tp2 = client.post("/api/recording/toggle-pause")
    assert tp2.status_code == 200 and tp2.json()["is_paused"] is False

    final = client.post("/api/recording/stop", json={}).json()
    # 3 segments (start + resume + toggle-pause resume) * 0.5s = 1.5s
    assert get_wav_duration(Path(final["audio"]["mic_path"])) == pytest.approx(1.5, abs=0.02)


def test_cli_waybar_status_when_paused(monkeypatch, capsys) -> None:
    from meetnote import cli

    monkeypatch.setattr(cli, "_daemon_is_up", lambda url: True)

    def fake_http(url: str, **kwargs):
        if url.endswith("/api/recording/status"):
            return {
                "is_recording": True,
                "is_paused": True,
                "meeting_id": "abc123",
                "title": "Design Review",
                "elapsed_seconds": 125.0,
            }
        return {"state": "IDLE", "provider": None}

    monkeypatch.setattr(cli, "_http_json", fake_http)
    rc = cli.main(["status", "--waybar"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["text"] == "⏸ PAUSED 02:05"
    assert payload["class"] == "paused"


# ----------------------------------------------------------------------
# 3. Manual Audio/Video Import
# ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_import_audio_service_rest_upload_and_mcp(tmp_path: Path, svc_bundle) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not available")

    svc, _, _ = svc_bundle

    # Create a real external audio file (Ogg/Opus or MP3 via ffmpeg sine generator, 1.5s)
    ext_file = tmp_path / "external_call.ogg"
    res = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1.5",
            "-c:a",
            "libopus",
            str(ext_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0 and ext_file.exists(), res.stderr

    # 1. Direct service import (default system track)
    imported = svc.import_audio(ext_file, title="Customer Interview")
    assert imported.status == MeetingStatus.RECORDED
    assert imported.title == "Customer Interview"
    assert imported.audio.system_path is not None
    assert imported.audio.mic_path is None
    sys_wav = Path(imported.audio.system_path)
    assert sys_wav.exists()
    with wave.open(str(sys_wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
    assert imported.duration_seconds == pytest.approx(1.5, abs=0.15)
    assert imported.audio.mixed_path is not None and Path(imported.audio.mixed_path).exists()

    # 2. REST API multipart upload (/api/meetings/import) and path import (/api/meetings/import-path)
    app = create_app(service=svc)
    client = TestClient(app)

    with ext_file.open("rb") as fh:
        r_up = client.post(
            "/api/meetings/import",
            files={"file": ("uploaded_sync.ogg", fh, "audio/ogg")},
            data={"title": "Uploaded Sync", "track": "mic"},
        )
    assert r_up.status_code == 200, r_up.text
    up_body = r_up.json()
    assert up_body["title"] == "Uploaded Sync"
    assert up_body["status"] == "recorded"
    assert up_body["audio"]["mic_path"] is not None
    assert Path(up_body["audio"]["mic_path"]).exists()
    assert up_body["duration_seconds"] == pytest.approx(1.5, abs=0.15)

    r_path = client.post(
        "/api/meetings/import-path",
        json={"file_path": str(ext_file), "title": "Path Imported"},
    )
    assert r_path.status_code == 200
    assert r_path.json()["title"] == "Path Imported"

    # 3. MCP tool import_audio
    mcp = create_mcp_server(service=svc)
    mcp_res = await mcp.call_tool(
        "import_audio",
        {"file_path": str(ext_file), "title": "MCP Imported Call", "track": "system"},
    )
    mcp_meeting = json.loads(mcp_res.content[0].text)
    assert mcp_meeting["title"] == "MCP Imported Call"
    assert mcp_meeting["status"] == "recorded"
    assert Path(mcp_meeting["audio"]["system_path"]).exists()

    # 4. Web GUI HTML includes bookmark, pause, and import controls
    r_html = client.get("/")
    assert r_html.status_code == 200
    for elem_id in ("recMarkBtn", "recPauseBtn", "importAudioBtn", "importFileInput", "bookmarksBar"):
        assert elem_id in r_html.text
