"""End-to-end tests for MeetNote: storage, merge/dedup, pluggable providers, REST API, CLI, and MCP server."""

from __future__ import annotations

import json
import struct
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meetnote.config import AppConfig, ConfigManager
from meetnote.mcp_server import create_mcp_server
from meetnote.models import (
    ActionItem,
    DecisionItem,
    MeetingNotes,
    MeetingStatus,
    ProcessRequest,
    SaveNotesRequest,
    TopicBreakdown,
    TranscriptSegment,
)
from meetnote.pipeline import merge_and_deduplicate_tracks
from meetnote.providers import ProviderHub
from meetnote.providers.base import DiarizationProvider, LLMProvider, STTProvider
from meetnote.server import create_app
from meetnote.service import MeetNoteService


def _write_dummy_wav(path: Path, duration_sec: float = 1.0, rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * n_frames, *([0] * n_frames)))


class _FakeSTT(STTProvider):
    name = "fake-stt"
    description = "Deterministic mock STT for testing"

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
        if track == "mic":
            return [
                TranscriptSegment(
                    start=1.0,
                    end=4.5,
                    speaker=speaker,
                    track="mic",
                    text="Let's use SQLite with FTS5 for local search.",
                ),
                # Simulated acoustic bleed from remote track
                TranscriptSegment(
                    start=5.2,
                    end=8.9,
                    speaker=speaker,
                    track="mic",
                    text="Agreed, SQLite FTS5 is fast and has zero external dependencies.",
                ),
            ]
        return [
            TranscriptSegment(
                start=5.0,
                end=9.0,
                speaker=speaker,
                track="system",
                text="Agreed, SQLite FTS5 is fast and has zero external dependencies.",
            ),
            TranscriptSegment(
                start=12.0,
                end=16.0,
                speaker=speaker,
                track="system",
                text="I will benchmark faster-whisper int8 by Friday.",
            ),
        ]


class _FakeDiarizer(DiarizationProvider):
    name = "fake-diar"
    description = "Deterministic mock diarizer"

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        return True, None

    def diarize(
        self,
        audio_path: Path,
        segments: list[TranscriptSegment],
        *,
        config: AppConfig,
        base_label: str = "Remote",
    ) -> list[TranscriptSegment]:
        out = []
        for idx, seg in enumerate(segments):
            out.append(seg.model_copy(update={"speaker": f"{base_label} {(idx % 2) + 1}"}))
        return out


class _FakeLLM(LLMProvider):
    name = "fake-llm"
    description = "Deterministic mock LLM"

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
        on_progress=None,
    ) -> MeetingNotes | None:
        return MeetingNotes(
            overview="Team finalized storage and STT benchmark ownership.",
            topics=[
                TopicBreakdown(
                    title="Local Search Architecture",
                    start_time="00:01",
                    end_time="00:09",
                    summary="Discussed SQLite FTS5 vs external search services.",
                    key_points=["[00:01] Me proposed SQLite FTS5", "[00:05] Remote 1 agreed"],
                    speakers=["Me", "Remote 1"],
                )
            ],
            decisions=[
                DecisionItem(
                    decision="Use SQLite with FTS5 for local full-text search",
                    timestamp="00:05",
                    rationale="Fast and zero external dependencies",
                    decided_by=["Me", "Remote 1"],
                )
            ],
            action_items=[
                ActionItem(
                    task="Benchmark faster-whisper int8 on CPU",
                    owner="Remote 2",
                    deadline="Friday",
                    timestamp="00:12",
                )
            ],
            generated_by="fake-llm",
        )


@pytest.fixture()
def service(tmp_path: Path) -> MeetNoteService:
    cfg_path = tmp_path / "config.toml"
    cfg_mgr = ConfigManager(path=cfg_path)
    cfg = AppConfig(data_dir=str(tmp_path / "data"))
    cfg.audio.notify = False
    cfg_mgr.save(cfg)

    hub = ProviderHub()
    hub.stt.register("fake-stt", _FakeSTT())
    hub.diarization.register("fake-diar", _FakeDiarizer())
    hub.llm.register("fake-llm", _FakeLLM())
    return MeetNoteService(config_manager=cfg_mgr, providers=hub)


def test_merge_and_dedup_bleed() -> None:
    mic = [
        TranscriptSegment(start=1.0, end=3.0, speaker="Me", track="mic", text="Hello everyone"),
        TranscriptSegment(start=4.1, end=7.0, speaker="Me", track="mic", text="We should ship this on Monday"),
    ]
    sys = [
        TranscriptSegment(start=4.0, end=7.1, speaker="Remote 1", track="system", text="We should ship this on Monday."),
        TranscriptSegment(start=8.0, end=10.0, speaker="Remote 2", track="system", text="Sounds good to me."),
    ]
    merged = merge_and_deduplicate_tracks(mic, sys, dedup_bleed=True)
    assert len(merged) == 3
    assert [s.speaker for s in merged] == ["Me", "Remote 1", "Remote 2"]
    assert [s.id for s in merged] == [1, 2, 3]


@pytest.mark.asyncio
async def test_full_pipeline_and_speaker_rename(service: MeetNoteService) -> None:
    meeting = service.store.create_meeting(title="Architecture Sync", status=MeetingStatus.RECORDED)
    _write_dummy_wav(Path(meeting.audio.mic_path), 1.0)
    _write_dummy_wav(Path(meeting.audio.system_path), 1.0)
    meeting.duration_seconds = 16.0
    service.store.save_meeting(meeting)

    detail = await service.process_meeting(
        meeting.id,
        ProcessRequest(
            stt_provider="fake-stt",
            diarization_provider="fake-diar",
            llm_provider="fake-llm",
        ),
    )

    assert detail.meeting.status == MeetingStatus.COMPLETED
    # Mic bleed duplicate removed -> 3 clean segments
    assert len(detail.transcript) == 3
    assert detail.transcript[0].speaker == "Me"
    assert detail.transcript[1].speaker == "Remote 1"
    assert detail.transcript[2].speaker == "Remote 2"
    assert detail.notes is not None
    assert len(detail.notes.decisions) == 1
    assert detail.notes.action_items[0].owner == "Remote 2"

    # Rename Remote 2 -> Priya across transcript AND notes
    renamed = service.store.rename_speaker(meeting.id, "Remote 2", "Priya")
    assert renamed.transcript[2].speaker == "Priya"
    assert renamed.notes is not None
    assert renamed.notes.action_items[0].owner == "Priya"

    # Full-text search hits both transcript and notes
    hits = service.search("FTS5")
    assert any(h.meeting_id == meeting.id for h in hits)

    # Exports work cleanly
    srt = service.export_meeting(meeting.id, fmt="srt")
    assert "00:00:01,000 --> 00:00:04,500" in srt
    md = service.export_meeting(meeting.id, fmt="md")
    assert "Use SQLite with FTS5" in md
    assert "Priya" in md


@pytest.mark.asyncio
async def test_mcp_server_two_way_agent_workflow(service: MeetNoteService) -> None:
    """Verify an MCP agent can transcribe, read sliced transcripts, and save structured notes back."""
    meeting = service.store.create_meeting(title="Sprint Planning", status=MeetingStatus.RECORDED)
    _write_dummy_wav(Path(meeting.audio.mic_path), 1.0)
    _write_dummy_wav(Path(meeting.audio.system_path), 1.0)
    service.store.save_meeting(meeting)

    mcp = create_mcp_server(service=service)

    # 1. Agent triggers local transcription only (no LLM needed inside MeetNote)
    trans_res = await mcp.call_tool(
        "transcribe_meeting",
        {"meeting_id": meeting.id, "stt_provider": "fake-stt", "diarization_provider": "fake-diar"},
    )
    trans_text = trans_res.content[0].text
    trans_payload = json.loads(trans_text)
    assert trans_payload["status"] == "transcribed"
    assert trans_payload["segment_count"] == 3

    # 2. Agent reads a filtered time slice of the exact timestamped transcript
    slice_res = await mcp.call_tool(
        "get_transcript",
        {"meeting_id": meeting.id, "start_sec": 10.0, "end_sec": 20.0},
    )
    slice_text = slice_res.content[0].text
    assert "faster-whisper int8 by Friday" in slice_text
    assert "SQLite" not in slice_text

    # 3. Agent saves its own structured timestamped breakdown & decisions back into MeetNote
    await mcp.call_tool(
        "save_notes",
        {
            "meeting_id": meeting.id,
            "overview": "Decided on SQLite FTS5 and scheduled CPU benchmarks.",
            "decisions": [
                {
                    "decision": "Adopt SQLite FTS5",
                    "timestamp": "00:05",
                    "rationale": "Zero external dependencies",
                    "decided_by": ["Me", "Remote 1"],
                }
            ],
            "action_items": [
                {
                    "task": "Benchmark faster-whisper int8",
                    "owner": "Remote 2",
                    "deadline": "Friday",
                    "timestamp": "00:12",
                }
            ],
            "generated_by": "claude-code-mcp",
        },
    )

    # 4. Verify saved notes are immediately visible in core service / GUI / Markdown files
    detail = service.get_meeting_detail(meeting.id)
    assert detail.meeting.status == MeetingStatus.COMPLETED
    assert detail.meeting.llm_provider == "claude-code-mcp"
    assert detail.notes is not None
    assert detail.notes.decisions[0].decision == "Adopt SQLite FTS5"
    assert (Path(meeting.directory) / "notes.md").exists()

    # 5. Verify MCP prompt template includes exact transcript
    prompt = await mcp.get_prompt("analyze_meeting", {"meeting_id": meeting.id})
    prompt_text = "".join(
        getattr(m.content, "text", "") for m in prompt.messages
    )
    assert "SQLite FTS5" in prompt_text
    assert "save_notes" in prompt_text


def test_rest_api_matches_core_service(service: MeetNoteService) -> None:
    app = create_app(service=service)
    client = TestClient(app)

    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    # Providers endpoint lists built-in + custom pluggable providers
    provs = client.get("/api/providers").json()
    names = {p["name"] for p in provs}
    assert {"faster-whisper", "whisper-cpp", "openai-compatible", "ollama", "anthropic", "mcp-tool", "none"}.issubset(names)

    # Create meeting, save notes via REST API, verify export & GUI HTML
    meeting = service.store.create_meeting(title="API Test Meet", status=MeetingStatus.RECORDED)
    save_req = SaveNotesRequest(markdown="## Summary\n- [00:02] Decided to ship v0.1", generated_by="external-agent")
    r_put = client.put(f"/api/meetings/{meeting.id}/notes", json=save_req.model_dump(mode="json"))
    assert r_put.status_code == 200

    r_exp = client.get(f"/api/meetings/{meeting.id}/export?fmt=notes_md")
    assert r_exp.status_code == 200
    assert "Decided to ship v0.1" in r_exp.text

    r_ui = client.get("/")
    assert r_ui.status_code == 200
    assert "MeetNote" in r_ui.text


def test_archive_wav_to_opus_and_stt_optimization_defaults(tmp_path: Path) -> None:
    import shutil

    from meetnote.audio import archive_wav_to_opus

    cfg = AppConfig()
    assert cfg.stt.isolate_subprocess is True
    assert cfg.stt.low_priority is True
    assert cfg.detector.event_driven is True
    assert cfg.detector.idle_poll_interval_seconds >= cfg.detector.poll_interval_seconds

    if shutil.which("ffmpeg"):
        wav = tmp_path / "mic.wav"
        _write_dummy_wav(wav, duration_sec=0.5)
        archived = archive_wav_to_opus(wav)
        assert archived is not None
        assert archived.exists()
        assert archived.suffix == ".opus"
        assert not wav.exists()


def test_stt_model_switching_service_and_api(service: MeetNoteService) -> None:
    app = create_app(service=service)
    client = TestClient(app)

    # Default config starts on base.en / en
    r = client.get("/api/stt/models")
    assert r.status_code == 200
    data = r.json()
    assert data["active_model"] == "base.en"
    assert data["active_language"] == "en"
    preset_ids = {m["id"] for m in data["models"]}
    assert {"large-v3-turbo", "small", "base.en"}.issubset(preset_ids)

    # Switching from .en to multilingual automatically unlocks auto-detect (None)
    r2 = client.put("/api/stt/model", json={"model": "large-v3-turbo"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["active_model"] == "large-v3-turbo"
    assert d2["active_language"] is None

    # Explicit Hindi language lock
    r3 = client.put("/api/stt/model", json={"model": "large-v3-turbo", "language": "hi"})
    assert r3.status_code == 200
    assert r3.json()["active_language"] == "hi"

    # Switching to an English-only model restores 'en' automatically
    r4 = client.put("/api/stt/model", json={"model": "base.en"})
    assert r4.status_code == 200
    assert r4.json()["active_model"] == "base.en"
    assert r4.json()["active_language"] == "en"

    # Explicit 'auto' clears language
    r5 = client.put("/api/stt/model", json={"model": "small", "language": "auto"})
    assert r5.status_code == 200
    assert r5.json()["active_model"] == "small"
    assert r5.json()["active_language"] is None
