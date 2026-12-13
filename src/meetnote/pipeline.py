"""Processing pipeline: dual-track STT -> remote diarization -> chronological merge & bleed dedup -> LLM extraction."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import Callable
from difflib import SequenceMatcher
from pathlib import Path

from meetnote.audio import archive_wav_to_opus, repair_wav_header, send_notification
from meetnote.config import AppConfig
from meetnote.models import (
    MeetingDetail,
    MeetingStatus,
    ProcessingProgress,
    ProcessRequest,
    TranscriptSegment,
)
from meetnote.providers import ProviderHub
from meetnote.storage import MeetingStore

logger = logging.getLogger(__name__)

ProgressListener = Callable[[ProcessingProgress], None]


def _normalize_text(text: str) -> str:
    return re.sub(r"[^a-z0-9\s]+", "", text.lower()).strip()


def merge_and_deduplicate_tracks(
    mic_segments: list[TranscriptSegment],
    system_segments: list[TranscriptSegment],
    *,
    dedup_bleed: bool = True,
    max_time_delta: float = 1.5,
    similarity_threshold: float = 0.78,
) -> list[TranscriptSegment]:
    """
    Merge mic ('Me') and system ('Remote*') tracks chronologically.
    Optionally suppresses speaker-to-mic acoustic bleed where the mic picks up
    nearly identical words from the remote speaker within ±max_time_delta seconds.
    """
    filtered_mic: list[TranscriptSegment] = []
    if dedup_bleed and mic_segments and system_segments:
        norm_sys = [(_normalize_text(s.text), s) for s in system_segments]
        for m in mic_segments:
            m_norm = _normalize_text(m.text)
            is_bleed = False
            if len(m_norm) >= 6:
                for s_norm, s in norm_sys:
                    if not s_norm:
                        continue
                    # Check overlapping or near-adjacent timestamps
                    if abs(m.start - s.start) <= max_time_delta or (
                        m.start <= s.end + 0.5 and m.end >= s.start - 0.5
                    ):
                        ratio = SequenceMatcher(None, m_norm, s_norm).ratio()
                        if ratio >= similarity_threshold or (
                            len(m_norm) >= 12 and m_norm in s_norm
                        ):
                            is_bleed = True
                            break
            if not is_bleed:
                filtered_mic.append(m)
    else:
        filtered_mic = list(mic_segments)

    merged = sorted(
        [*filtered_mic, *system_segments],
        key=lambda seg: (seg.start, seg.end, 0 if seg.track == "mic" else 1),
    )
    return [seg.model_copy(update={"id": idx}) for idx, seg in enumerate(merged, start=1)]


async def run_processing_pipeline(
    meeting_id: str,
    *,
    store: MeetingStore,
    providers: ProviderHub,
    config: AppConfig,
    request: ProcessRequest | None = None,
    on_progress: ProgressListener | None = None,
) -> MeetingDetail:
    req = request or ProcessRequest()
    meeting = store.get_meeting(meeting_id)
    if not meeting:
        raise KeyError(f"Meeting not found: {meeting_id}")

    def emit(stage: str, progress: float, message: str, error: str | None = None) -> None:
        if on_progress:
            on_progress(
                ProcessingProgress(
                    meeting_id=meeting_id,
                    stage=stage,
                    progress=round(max(0.0, min(1.0, progress)), 3),
                    message=message,
                    error=error,
                )
            )

    stt_name = req.stt_provider or config.stt.provider
    diar_name = req.diarization_provider or config.diarization.provider
    llm_name = "none" if req.skip_llm else (req.llm_provider or config.llm.provider)

    meeting.status = MeetingStatus.PROCESSING
    meeting.error_message = None
    store.save_meeting(meeting)
    emit("queued", 0.02, "Starting processing pipeline...")

    try:
        # 1. Transcription + Optional Diarization
        if req.skip_stt:
            segments = store.get_transcript(meeting_id)
            if not segments:
                raise RuntimeError("skip_stt=True but no existing transcript found for this meeting")
            emit("merging", 0.65, f"Loaded {len(segments)} existing transcript segments")
        else:
            stt_provider = providers.stt.get(stt_name)
            avail, reason = stt_provider.is_available(config)
            if not avail:
                raise RuntimeError(f"STT provider '{stt_name}' unavailable: {reason}")

            mic_path = Path(meeting.audio.mic_path) if meeting.audio.mic_path else None
            sys_path = Path(meeting.audio.system_path) if meeting.audio.system_path else None

            mic_segments: list[TranscriptSegment] = []
            sys_segments: list[TranscriptSegment] = []

            if mic_path and mic_path.exists() and mic_path.stat().st_size > 100:
                repair_wav_header(mic_path)
                emit("transcribing_mic", 0.08, f"Transcribing microphone ({stt_name})...")
                mic_segments = await asyncio.to_thread(
                    stt_provider.transcribe,
                    mic_path,
                    track="mic",
                    speaker=config.audio.user_speaker_label,
                    config=config,
                    model_override=req.stt_model,
                    language_override=req.language,
                    on_progress=lambda p, m: emit("transcribing_mic", 0.08 + p * 0.27, m),
                )

            if sys_path and sys_path.exists() and sys_path.stat().st_size > 100:
                repair_wav_header(sys_path)
                emit("transcribing_system", 0.36, f"Transcribing system audio ({stt_name})...")
                sys_segments = await asyncio.to_thread(
                    stt_provider.transcribe,
                    sys_path,
                    track="system",
                    speaker=config.audio.remote_speaker_label,
                    config=config,
                    model_override=req.stt_model,
                    language_override=req.language,
                    on_progress=lambda p, m: emit("transcribing_system", 0.36 + p * 0.27, m),
                )

                # Optional remote-track diarization
                if sys_segments and diar_name != "none":
                    diar_provider = providers.diarization.get(diar_name)
                    d_avail, d_reason = diar_provider.is_available(config)
                    if d_avail:
                        emit("diarizing", 0.65, f"Separating remote speakers ({diar_name})...")
                        sys_segments = await asyncio.to_thread(
                            diar_provider.diarize,
                            sys_path,
                            sys_segments,
                            config=config,
                            base_label=config.audio.remote_speaker_label,
                        )
                    else:
                        logger.warning("Diarization '%s' skipped: %s", diar_name, d_reason)

            emit("merging", 0.72, "Merging mic and system tracks chronologically...")
            segments = merge_and_deduplicate_tracks(
                mic_segments,
                sys_segments,
                dedup_bleed=config.audio.bleed_dedup,
            )

            # Re-apply any saved speaker renames
            if meeting.speaker_map:
                segments = [
                    seg.model_copy(update={"speaker": meeting.speaker_map.get(seg.speaker, seg.speaker)})
                    for seg in segments
                ]

            meeting.stt_provider = stt_name
            meeting.diarization_provider = diar_name
            if config.audio.archive_wav_after_transcription:
                if mic_path and mic_path.exists() and mic_path.suffix.lower() == ".wav":
                    archived_mic = await asyncio.to_thread(archive_wav_to_opus, mic_path)
                    if archived_mic:
                        meeting.audio.mic_path = str(archived_mic)
                if sys_path and sys_path.exists() and sys_path.suffix.lower() == ".wav":
                    archived_sys = await asyncio.to_thread(archive_wav_to_opus, sys_path)
                    if archived_sys:
                        meeting.audio.system_path = str(archived_sys)
            store.save_meeting(meeting)
            segments = store.save_transcript(meeting_id, segments)

        # 2. Optional LLM Note Extraction (skipped cleanly if llm_name == 'none' for MCP agent workflow)
        notes = store.get_notes(meeting_id)
        if llm_name != "none":
            llm_provider = providers.llm.get(llm_name)
            l_avail, l_reason = llm_provider.is_available(config)
            if not l_avail:
                raise RuntimeError(f"LLM provider '{llm_name}' unavailable: {l_reason}")

            emit("extracting_notes", 0.78, f"Extracting timestamped breakdown & decisions ({llm_name})...")
            latest_meeting = store.get_meeting(meeting_id) or meeting
            extract_kwargs: dict[str, object] = {
                "meeting_title": latest_meeting.title,
                "segments": segments,
                "config": config,
                "model_override": req.llm_model,
                "extra_instructions": req.extra_instructions,
                "on_progress": lambda p, m: emit("extracting_notes", 0.78 + p * 0.20, m),
            }
            sig = inspect.signature(llm_provider.extract_notes)
            accepts_bookmarks = "bookmarks" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_bookmarks:
                extract_kwargs["bookmarks"] = latest_meeting.bookmarks
            notes = await llm_provider.extract_notes(**extract_kwargs)  # type: ignore[arg-type]
            if notes is not None:
                meeting.llm_provider = llm_name
                store.save_meeting(meeting)
                store.save_notes(meeting_id, notes)
                emit("completed", 1.0, "Transcript and structured notes ready!")
                send_notification(
                    "Meeting Notes Ready",
                    f"{meeting.title}: {len(notes.decisions)} decisions, {len(notes.action_items)} action items",
                    enabled=config.audio.notify,
                )
        else:
            meeting = store.get_meeting(meeting_id) or meeting
            meeting.status = MeetingStatus.COMPLETED if notes else MeetingStatus.TRANSCRIBED
            store.save_meeting(meeting)
            emit("completed", 1.0, f"Transcript ready ({len(segments)} segments). Ready for MCP agent or LLM!")
            send_notification(
                "Transcript Ready",
                f"{meeting.title}: {len(segments)} timestamped segments ready",
                enabled=config.audio.notify,
            )

        detail = store.get_detail(meeting_id)
        assert detail is not None
        return detail

    except Exception as exc:
        logger.exception("Processing failed for meeting %s", meeting_id)
        meeting = store.get_meeting(meeting_id) or meeting
        meeting.status = MeetingStatus.FAILED
        meeting.error_message = str(exc)
        store.save_meeting(meeting)
        emit("failed", 1.0, f"Processing failed: {exc}", error=str(exc))
        send_notification(
            "Processing Failed",
            f"{meeting.title}: {exc}",
            enabled=config.audio.notify,
            urgency="critical",
        )
        raise
