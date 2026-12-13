"""Unit tests for upgraded MFCC+Pitch/Auto-K diarization, sherpa-onnx registry, and expanded MCP server."""

from __future__ import annotations

import json
import math
import struct
import wave
from pathlib import Path

import pytest

from meetnote.config import AppConfig, ConfigManager
from meetnote.mcp_server import create_mcp_server
from meetnote.models import (
    ActionItem,
    DecisionItem,
    MeetingNotes,
    MeetingStatus,
    SaveNotesRequest,
    TranscriptSegment,
)
from meetnote.providers import ProviderHub
from meetnote.providers.diarization import (
    LightweightDiarizationProvider,
    _smooth_short_speaker_flips,
)
from meetnote.service import MeetNoteService


def _synth_voice_samples(
    f0_hz: float,
    formants_hz: tuple[float, ...],
    duration_sec: float,
    *,
    amplitude: float = 0.4,
    rate: int = 16000,
) -> list[int]:
    """Generate a synthetic harmonic voice with distinct fundamental pitch + formant spectrum."""
    n = int(duration_sec * rate)
    samples: list[int] = []
    for i in range(n):
        t = i / float(rate)
        val = 0.0
        for h in range(1, 14):
            freq = f0_hz * h
            if freq >= rate / 2.0:
                break
            # Shape harmonic energy around vocal formants
            weight = sum(math.exp(-((freq - fm) / 220.0) ** 2) for fm in formants_hz) + 0.05
            val += weight * math.sin(2.0 * math.pi * freq * t)
        val = max(-1.0, min(1.0, val * amplitude * 0.25))
        samples.append(int(val * 32767))
    return samples


def _write_pcm_wav(path: Path, samples: list[int], rate: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))


def test_lightweight_diarizer_separates_two_distinct_voices(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("scipy")

    # Speaker A (deep voice: 115 Hz, low formants) vs Speaker B (high voice: 265 Hz, high formants)
    a1 = _synth_voice_samples(115.0, (450.0, 1100.0, 2400.0), 1.5, amplitude=0.5)
    b1 = _synth_voice_samples(265.0, (750.0, 2100.0, 3200.0), 1.5, amplitude=0.5)
    a2 = _synth_voice_samples(118.0, (460.0, 1120.0, 2420.0), 1.5, amplitude=0.35)
    b2 = _synth_voice_samples(260.0, (740.0, 2080.0, 3180.0), 1.5, amplitude=0.65)

    wav_path = tmp_path / "two_speakers.wav"
    _write_pcm_wav(wav_path, a1 + b1 + a2 + b2)

    segs = [
        TranscriptSegment(start=0.0, end=1.5, speaker="Remote", track="system", text="First turn A"),
        TranscriptSegment(start=1.5, end=3.0, speaker="Remote", track="system", text="First turn B"),
        TranscriptSegment(start=3.0, end=4.5, speaker="Remote", track="system", text="Second turn A"),
        TranscriptSegment(start=4.5, end=6.0, speaker="Remote", track="system", text="Second turn B"),
    ]
    cfg = AppConfig()
    cfg.diarization.min_speakers = 1
    cfg.diarization.max_speakers = 4

    out = LightweightDiarizationProvider().diarize(wav_path, segs, config=cfg)
    assert out[0].speaker == "Remote 1"
    assert out[1].speaker == "Remote 2"
    assert out[2].speaker == "Remote 1"
    assert out[3].speaker == "Remote 2"


def test_lightweight_diarizer_volume_invariant_single_speaker(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("scipy")

    # Same speaker speaking across 4 segments at wildly different loudness levels (0.2x vs 0.8x)
    s1 = _synth_voice_samples(140.0, (550.0, 1500.0, 2600.0), 1.5, amplitude=0.25)
    s2 = _synth_voice_samples(141.0, (555.0, 1510.0, 2610.0), 1.5, amplitude=0.75)
    s3 = _synth_voice_samples(139.0, (545.0, 1495.0, 2590.0), 1.5, amplitude=0.35)
    s4 = _synth_voice_samples(140.5, (550.0, 1505.0, 2600.0), 1.5, amplitude=0.60)

    wav_path = tmp_path / "one_speaker.wav"
    _write_pcm_wav(wav_path, s1 + s2 + s3 + s4)

    segs = [
        TranscriptSegment(start=0.0, end=1.5, speaker="Remote", track="system", text="Turn 1"),
        TranscriptSegment(start=1.5, end=3.0, speaker="Remote", track="system", text="Turn 2"),
        TranscriptSegment(start=3.0, end=4.5, speaker="Remote", track="system", text="Turn 3"),
        TranscriptSegment(start=4.5, end=6.0, speaker="Remote", track="system", text="Turn 4"),
    ]
    cfg = AppConfig()
    out = LightweightDiarizationProvider().diarize(wav_path, segs, config=cfg)
    assert len({s.speaker for s in out}) == 1


def test_temporal_smoothing_and_sherpa_onnx_registration() -> None:
    segs = [
        TranscriptSegment(start=0.0, end=4.0, speaker="Remote 1", track="system", text="Main point"),
        TranscriptSegment(start=4.2, end=5.0, speaker="Remote 2", track="system", text="yeah"),
        TranscriptSegment(start=5.2, end=9.0, speaker="Remote 1", track="system", text="continuing"),
    ]
    smoothed = _smooth_short_speaker_flips(segs, ["Remote 1", "Remote 2", "Remote 1"])
    assert smoothed == ["Remote 1", "Remote 1", "Remote 1"]

    hub = ProviderHub()
    assert "sherpa-onnx" in hub.diarization.names()


@pytest.mark.asyncio
async def test_expanded_mcp_tools_resources_and_template_prompts(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(path=tmp_path / "config.toml")
    cfg = AppConfig(data_dir=str(tmp_path / "data"))
    cfg.audio.notify = False
    cfg_mgr.save(cfg)
    svc = MeetNoteService(cfg_mgr)

    m = svc.store.create_meeting(title="Meeting 2026-12-13 09:00", status=MeetingStatus.TRANSCRIBED)
    svc.store.save_transcript(
        m.id,
        [
            TranscriptSegment(start=5.0, end=15.0, speaker="Me", track="mic", text="Welcome everyone, hey Priya!"),
            TranscriptSegment(start=16.0, end=36.0, speaker="Remote 1", track="system", text="Thanks! Let's finalize the Postgres migration plan today."),
            TranscriptSegment(start=120.0, end=130.0, speaker="Me", track="mic", text="Great, we will ship the new schema on Tuesday."),
        ],
    )
    svc.add_bookmark(meeting_id=m.id, label="Schema deadline", timestamp_seconds=122.0)
    svc.save_notes(
        m.id,
        SaveNotesRequest(
            notes=MeetingNotes(
                overview="Finalized Postgres migration.",
                decisions=[
                    DecisionItem(
                        decision="Migrate analytics table to Postgres 17",
                        timestamp="00:16",
                        rationale="Better JSONB indexing",
                        decided_by=["Me", "Remote 1"],
                    )
                ],
                action_items=[
                    ActionItem(
                        task="Write schema migration script",
                        owner="Me",
                        deadline="Tuesday",
                        timestamp="02:00",
                        status="open",
                    )
                ],
                generated_by="test-agent",
            )
        ),
    )

    mcp = create_mcp_server(service=svc)

    # 1. One-shot get_latest_meeting
    latest_res = await mcp.call_tool("get_latest_meeting", {})
    latest = json.loads(latest_res.content[0].text)
    assert latest["meeting"]["id"] == m.id
    assert len(latest["bookmarks"]) == 1
    assert len(latest["speaker_stats"]) == 2
    assert "Postgres migration" in latest["transcript_markdown"]

    # 2. Focused get_context_window around bookmark at 122s (±20s excludes 5s-36s!)
    ctx_res = await mcp.call_tool(
        "get_context_window",
        {"meeting_id": m.id, "timestamp_seconds": 122.0, "window_seconds": 20.0},
    )
    ctx_txt = ctx_res.content[0].text
    assert "ship the new schema" in ctx_txt
    assert "Welcome everyone" not in ctx_txt

    # 3. Speaker stats
    stats_res = await mcp.call_tool("get_speaker_stats", {"meeting_id": m.id})
    stats = json.loads(stats_res.content[0].text)
    assert stats[0]["speaker"] in ("Me", "Remote 1")
    assert round(sum(s["share_percent"] for s in stats), 0) == 100.0

    # 4. update_meeting (auto-title + tags)
    upd_res = await mcp.call_tool(
        "update_meeting",
        {"meeting_id": m.id, "title": "Postgres 17 Migration Review", "tags": ["engineering", "db"]},
    )
    upd = json.loads(upd_res.content[0].text)
    assert upd["title"] == "Postgres 17 Migration Review"
    assert upd["tags"] == ["engineering", "db"]

    # 5. Cross-meeting open action items + marking done
    act_res = await mcp.call_tool("list_open_action_items", {"owner": "Me"})
    open_acts = json.loads(act_res.content[0].text)
    assert len(open_acts) == 1
    assert open_acts[0]["task"] == "Write schema migration script"

    await mcp.call_tool(
        "update_action_item_status",
        {"meeting_id": m.id, "index": 0, "status": "done"},
    )
    act_after = json.loads((await mcp.call_tool("list_open_action_items", {})).content[0].text)
    assert act_after == []

    # 6. Cross-meeting decisions ledger + export_meeting
    dec_res = await mcp.call_tool("list_decisions", {"query": "Postgres"})
    decs = json.loads(dec_res.content[0].text)
    assert len(decs) == 1
    assert "Postgres 17" in decs[0]["decision"]

    srt_res = await mcp.call_tool("export_meeting", {"meeting_id": m.id, "format": "srt"})
    assert "00:00:05,000 --> 00:00:15,000" in srt_res.content[0].text

    # 7. Prompts: engineering template, identify_speakers, weekly_digest
    p_eng = await mcp.get_prompt("analyze_meeting", {"meeting_id": m.id, "template": "engineering"})
    p_eng_txt = "".join(getattr(msg.content, "text", "") for msg in p_eng.messages)
    assert "Engineering / Architecture template" in p_eng_txt
    assert "Schema deadline" in p_eng_txt
    assert "Speaker Talk-Time Breakdown" in p_eng_txt

    p_spk = await mcp.get_prompt("identify_speakers", {"meeting_id": m.id})
    p_spk_txt = "".join(getattr(msg.content, "text", "") for msg in p_spk.messages)
    assert "rename_speaker" in p_spk_txt

    p_wk = await mcp.get_prompt("weekly_digest", {"limit": 10})
    p_wk_txt = "".join(getattr(msg.content, "text", "") for msg in p_wk.messages)
    assert "Postgres 17" in p_wk_txt
