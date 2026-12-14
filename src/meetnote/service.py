"""Unified core MeetNoteService shared identically by CLI, Daemon/Web GUI, and MCP Server."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from meetnote.audio import (
    AudioRecorder,
    build_mixed_audio,
    get_wav_duration,
    list_audio_devices,
    transcode_to_wav,
)
from meetnote.config import AppConfig, ConfigManager
from meetnote.detector.base import DetectorStatus
from meetnote.detector.manager import MeetingDetectorManager
from meetnote.models import (
    AudioDevice,
    Bookmark,
    CrossMeetingActionItem,
    CrossMeetingDecision,
    Meeting,
    MeetingDetail,
    MeetingNotes,
    MeetingStatus,
    ProcessingProgress,
    ProcessRequest,
    ProviderInfo,
    RecordingStatus,
    RenameSpeakerRequest,
    SaveNotesRequest,
    SearchResult,
    SpeakerStats,
    StartRecordingRequest,
    StopRecordingRequest,
    TranscriptSegment,
    UpdateMeetingRequest,
    utc_now,
)
from meetnote.pipeline import run_processing_pipeline
from meetnote.platform import get_platform_backend
from meetnote.providers import ProviderHub
from meetnote.providers.stt import STT_MODEL_PRESETS, is_stt_model_cached
from meetnote.storage import (
    MeetingStore,
    render_notes_markdown,
    render_transcript_markdown,
    render_transcript_srt,
)

logger = logging.getLogger(__name__)


class MeetNoteService:
    """Single source of truth for every MeetNote operation."""

    def __init__(
        self,
        config_manager: ConfigManager | None = None,
        providers: ProviderHub | None = None,
    ) -> None:
        self.config_manager = config_manager or ConfigManager()
        self.config: AppConfig = self.config_manager.load()
        self.store = MeetingStore(self.config.data_path)
        self.recorder = AudioRecorder(self.config.audio)
        self.providers = providers or ProviderHub()

        self._progress: dict[str, ProcessingProgress] = {}
        self._tasks: dict[str, asyncio.Task[MeetingDetail]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.detector = MeetingDetectorManager(
            self.config.detector,
            get_recording_active=lambda: self.recorder.status().is_recording,
            get_excluded_pids=lambda: {os.getpid()} | self.recorder.active_capture_pids(),
            on_start_recording=lambda title: self.start_recording(
                StartRecordingRequest(title=title), source="detector"
            ),
            on_stop_recording=lambda: self.stop_recording(
                StopRecordingRequest(), source="detector"
            ),
            on_event=self._emit_event,
        )

    # ------------------------------------------------------------------
    # Event broadcasting (for live Web GUI / SSE sync)
    # ------------------------------------------------------------------
    def _emit_event(self, event_type: str, payload: Any) -> None:
        msg = {"type": event_type, "data": payload}
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self._subscribers:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    async def subscribe_events(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._subscribers.add(queue)
        try:
            yield {
                "type": "recording_status",
                "data": self.get_recording_status().model_dump(mode="json"),
            }
            yield {
                "type": "detector_status",
                "data": self.detector.status().model_dump(mode="json"),
            }
            while True:
                item = await queue.get()
                yield item
        finally:
            self._subscribers.discard(queue)

    # ------------------------------------------------------------------
    # Configuration & Discovery
    # ------------------------------------------------------------------
    def get_config(self) -> AppConfig:
        return self.config

    def update_config(self, new_config: AppConfig) -> AppConfig:
        self.config = self.config_manager.save(new_config)
        self.store = MeetingStore(self.config.data_path)
        self.recorder.update_config(self.config.audio)
        self.detector.update_config(self.config.detector)
        self._emit_event("config_updated", self.config.model_dump(mode="json"))
        return self.config

    def get_detector_status(self) -> DetectorStatus:
        return self.detector.status()

    def ingest_browser_rtc_signal(
        self,
        *,
        active: bool,
        origin: str,
        provider: str | None = None,
        has_audio: bool = True,
        has_video: bool = False,
        ice_state: str = "connected",
    ) -> DetectorStatus:
        return self.detector.ingest_browser_rtc_signal(
            active=active,
            origin=origin,
            provider=provider,
            has_audio=has_audio,
            has_video=has_video,
            ice_state=ice_state,
        )

    def respond_to_detector_prompt(self, action: str) -> DetectorStatus:
        act = action.strip().lower()
        if act in ("confirm", "record", "yes"):
            self.detector.confirm_prompt()
        elif act in ("dismiss", "no", "cancel"):
            self.detector.dismiss_prompt()
        elif act in ("confirm_stop", "stop", "stop_recording"):
            self.detector.confirm_stop_prompt()
        elif act in ("keep", "keep_recording"):
            self.detector.keep_recording_prompt()
        else:
            raise ValueError(f"Unknown detector prompt action: {action}")
        return self.detector.status()

    def list_devices(self) -> list[AudioDevice]:
        return list_audio_devices()

    def list_providers(self) -> list[ProviderInfo]:
        return self.providers.list_all(self.config)

    def list_stt_models(self) -> dict[str, Any]:
        """Return active STT model settings plus curated local presets with cache status."""
        active_model = self.config.stt.model
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for preset in STT_MODEL_PRESETS:
            mid = str(preset["id"])
            seen.add(mid)
            models.append(
                {
                    "id": mid,
                    "label": preset["label"],
                    "multilingual": bool(preset["multilingual"]),
                    "size": preset["size"],
                    "cached": is_stt_model_cached(mid),
                    "active": mid == active_model,
                }
            )
        if active_model and active_model not in seen:
            models.insert(
                0,
                {
                    "id": active_model,
                    "label": f"{active_model} (Custom)",
                    "multilingual": not active_model.endswith(".en"),
                    "size": "custom",
                    "cached": is_stt_model_cached(active_model),
                    "active": True,
                },
            )
        return {
            "active_provider": self.config.stt.provider,
            "active_model": active_model,
            "active_language": self.config.stt.language,
            "models": models,
        }

    def set_stt_model(
        self,
        model: str,
        *,
        language: str | None = "__UNSET__",
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Switch the active STT model (and optionally language/provider) and persist to config."""
        clean_model = (model or "").strip()
        if not clean_model:
            raise ValueError("STT model name cannot be empty")

        cfg = self.config.model_copy(deep=True)
        prev_model = cfg.stt.model
        if provider is not None:
            clean_provider = provider.strip()
            if clean_provider not in self.providers.stt.names():
                raise ValueError(
                    f"Unknown STT provider '{clean_provider}'. Available: {', '.join(self.providers.stt.names())}"
                )
            cfg.stt.provider = clean_provider

        cfg.stt.model = clean_model
        if language != "__UNSET__":
            norm = (language or "").strip().lower()
            cfg.stt.language = None if norm in ("", "auto", "none") else norm
        else:
            if clean_model.endswith(".en"):
                cfg.stt.language = "en"
            elif prev_model.endswith(".en") and cfg.stt.language == "en":
                # Switching from English-only to a multilingual model: unlock auto-detect for Hindi/Hinglish
                cfg.stt.language = None

        self.update_config(cfg)
        return self.list_stt_models()

    def doctor(self) -> dict[str, Any]:
        info = get_platform_backend().doctor()
        info["config_path"] = str(self.config_manager.path)
        info["data_dir"] = str(self.config.data_path)
        info["providers"] = [p.model_dump(mode="json") for p in self.list_providers()]
        return info

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------
    def get_recording_status(self) -> RecordingStatus:
        return self.recorder.status()

    def start_recording(
        self,
        req: StartRecordingRequest | None = None,
        *,
        source: str = "manual",
    ) -> RecordingStatus:
        req = req or StartRecordingRequest()
        meeting = self.store.create_meeting(
            title=req.title,
            mic_device=req.mic_device,
            system_device=req.system_device,
            status=MeetingStatus.RECORDING,
            tags=req.tags,
        )
        try:
            status = self.recorder.start(
                meeting_id=meeting.id,
                title=meeting.title,
                meeting_dir=Path(meeting.directory),
                mic_device=req.mic_device,
                system_device=req.system_device,
            )
        except Exception:
            self.store.delete_meeting(meeting.id, delete_files=True)
            raise

        meeting.mic_device = status.mic_device
        meeting.system_device = status.system_device
        self.store.save_meeting(meeting)
        if source == "manual":
            self.detector.notify_manual_start()
        self._emit_event("recording_status", status.model_dump(mode="json"))
        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        return status

    def stop_recording(
        self,
        req: StopRecordingRequest | None = None,
        *,
        source: str = "manual",
    ) -> Meeting:
        req = req or StopRecordingRequest()
        result = self.recorder.stop()
        meeting_id = str(result["meeting_id"])
        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Recorded meeting vanished from store: {meeting_id}")

        meeting.ended_at = result["ended_at"]  # type: ignore[assignment]
        meeting.duration_seconds = float(result["duration_seconds"])  # type: ignore[arg-type]
        meeting.audio.mic_path = result["mic_path"]  # type: ignore[assignment]
        meeting.audio.system_path = result["system_path"]  # type: ignore[assignment]
        meeting.audio.mixed_path = result["mixed_path"]  # type: ignore[assignment]
        meeting.status = MeetingStatus.RECORDED
        self.store.save_meeting(meeting)

        if source == "manual":
            self.detector.notify_manual_stop()
        self._emit_event("recording_status", self.get_recording_status().model_dump(mode="json"))
        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))

        should_process = (
            req.auto_process
            if req.auto_process is not None
            else self.config.processing.auto_process_on_stop
        )
        if should_process:
            skip_llm = req.skip_llm or (
                self.config.processing.auto_transcribe_only and self.config.llm.provider == "none"
            )
            try:
                self.start_processing_job(meeting.id, ProcessRequest(skip_llm=skip_llm))
            except RuntimeError:
                # No running event loop (e.g. synchronous CLI call without daemon)
                pass

        return meeting

    def toggle_recording(
        self,
        *,
        title: str | None = None,
        auto_process: bool | None = None,
        skip_llm: bool = False,
    ) -> dict[str, Any]:
        status = self.get_recording_status()
        if status.is_recording:
            meeting = self.stop_recording(
                StopRecordingRequest(auto_process=auto_process, skip_llm=skip_llm)
            )
            return {
                "action": "stopped",
                "meeting": meeting.model_dump(mode="json"),
                "recording": self.get_recording_status().model_dump(mode="json"),
            }
        started = self.start_recording(StartRecordingRequest(title=title))
        return {
            "action": "started",
            "recording": started.model_dump(mode="json"),
        }

    def pause_recording(self) -> RecordingStatus:
        status = self.recorder.pause()
        self._emit_event("recording_status", status.model_dump(mode="json"))
        return status

    def resume_recording(self) -> RecordingStatus:
        status = self.recorder.resume()
        self._emit_event("recording_status", status.model_dump(mode="json"))
        return status

    def toggle_pause(self) -> RecordingStatus:
        status = self.get_recording_status()
        if not status.is_recording:
            raise RuntimeError("No active recording to pause or resume")
        if status.is_paused:
            return self.resume_recording()
        return self.pause_recording()

    # ------------------------------------------------------------------
    # Bookmarks & Audio/Video Import
    # ------------------------------------------------------------------
    def add_bookmark(
        self,
        meeting_id: str | None = None,
        label: str = "",
        timestamp_seconds: float | None = None,
    ) -> Bookmark:
        rec_status = self.get_recording_status()
        targeted_active = False

        if meeting_id is None:
            if not rec_status.is_recording or not rec_status.meeting_id:
                raise RuntimeError("No active recording to bookmark")
            meeting_id = rec_status.meeting_id
            targeted_active = True
            if timestamp_seconds is None:
                timestamp_seconds = rec_status.elapsed_seconds
        else:
            if rec_status.is_recording and rec_status.meeting_id == meeting_id:
                targeted_active = True
                if timestamp_seconds is None:
                    timestamp_seconds = rec_status.elapsed_seconds

        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Meeting not found: {meeting_id}")

        ts = 0.0 if timestamp_seconds is None else max(0.0, float(timestamp_seconds))
        bm = Bookmark(
            timestamp_seconds=round(ts, 2),
            label=(label or "").strip(),
        )
        meeting.bookmarks.append(bm)
        meeting.bookmarks.sort(key=lambda b: b.timestamp_seconds)
        self.store.save_meeting(meeting)
        self.store.refresh_markdown_artifacts(meeting.id)

        if targeted_active:
            self.recorder.backend.send_notification(
                f"Bookmark Added [{bm.timestamp_formatted}]",
                bm.label or meeting.title,
                enabled=self.config.audio.notify,
            )

        self._emit_event(
            "bookmark_added",
            {"meeting_id": meeting.id, "bookmark": bm.model_dump(mode="json")},
        )
        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        return bm

    def delete_bookmark(self, meeting_id: str, bookmark_id: str) -> Meeting:
        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Meeting not found: {meeting_id}")
        before = len(meeting.bookmarks)
        meeting.bookmarks = [b for b in meeting.bookmarks if b.id != bookmark_id]
        if len(meeting.bookmarks) == before:
            raise KeyError(f"Bookmark not found: {bookmark_id}")
        self.store.save_meeting(meeting)
        self.store.refresh_markdown_artifacts(meeting.id)
        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        return meeting

    def import_audio(
        self,
        file_path: Path,
        *,
        title: str | None = None,
        track: str = "system",
        tags: list[str] | None = None,
    ) -> Meeting:
        track_norm = (track or "system").strip().lower()
        if track_norm not in ("system", "mic"):
            raise ValueError(f"Invalid track '{track}'. Expected 'system' or 'mic'.")

        src = Path(file_path).expanduser().resolve()
        if not src.exists() or not src.is_file():
            raise FileNotFoundError(f"Audio/video file not found: {file_path}")

        derived_title = src.stem.replace("_", " ").replace("-", " ").strip()
        final_title = (title or "").strip() or derived_title or "Imported Recording"

        meeting = self.store.create_meeting(
            title=final_title,
            status=MeetingStatus.RECORDED,
            tags=tags or [],
        )
        try:
            meeting_dir = Path(meeting.directory)
            target_wav = meeting_dir / ("mic.wav" if track_norm == "mic" else "system.wav")
            transcode_to_wav(
                src,
                target_wav,
                sample_rate=self.config.audio.sample_rate,
                channels=self.config.audio.channels,
            )
            duration = get_wav_duration(target_wav)

            meeting.audio.mic_path = str(target_wav) if track_norm == "mic" else None
            meeting.audio.system_path = str(target_wav) if track_norm == "system" else None
            meeting.audio.mixed_path = None

            if self.config.audio.generate_mixed_opus:
                mixed = build_mixed_audio(
                    Path(meeting.audio.mic_path) if meeting.audio.mic_path else None,
                    Path(meeting.audio.system_path) if meeting.audio.system_path else None,
                    meeting_dir / "mixed.opus",
                )
                if mixed and mixed.exists():
                    meeting.audio.mixed_path = str(mixed)

            meeting.duration_seconds = round(duration, 2)
            meeting.ended_at = meeting.created_at
            meeting.status = MeetingStatus.RECORDED
            self.store.save_meeting(meeting)
        except Exception:
            self.store.delete_meeting(meeting.id, delete_files=True)
            raise

        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        return meeting

    # ------------------------------------------------------------------
    # Meetings, Transcripts, Notes & Search
    # ------------------------------------------------------------------
    def list_meetings(
        self, limit: int = 50, status: MeetingStatus | None = None
    ) -> list[Meeting]:
        return self.store.list_meetings(limit=limit, status=status)

    def get_meeting_detail(self, meeting_id: str) -> MeetingDetail:
        detail = self.store.get_detail(meeting_id)
        if not detail:
            raise KeyError(f"Meeting not found: {meeting_id}")
        return detail

    def get_transcript(
        self,
        meeting_id: str,
        *,
        start_sec: float | None = None,
        end_sec: float | None = None,
        speaker: str | None = None,
    ) -> list[TranscriptSegment]:
        segments = self.store.get_transcript(meeting_id)
        if start_sec is not None:
            segments = [s for s in segments if s.end >= start_sec]
        if end_sec is not None:
            segments = [s for s in segments if s.start <= end_sec]
        if speaker:
            needle = speaker.strip().lower()
            segments = [s for s in segments if needle in s.speaker.lower()]
        return segments

    def get_notes(self, meeting_id: str) -> MeetingNotes | None:
        return self.store.get_notes(meeting_id)

    def save_notes(self, meeting_id: str, req: SaveNotesRequest) -> MeetingNotes:
        if req.notes is not None:
            notes = req.notes.model_copy(
                update={
                    "generated_by": req.notes.generated_by or req.generated_by,
                    "generated_at": utc_now(),
                }
            )
            if req.markdown and not notes.raw_markdown:
                notes.raw_markdown = req.markdown
        elif req.markdown is not None:
            notes = MeetingNotes(
                raw_markdown=req.markdown,
                generated_by=req.generated_by,
                generated_at=utc_now(),
            )
        else:
            raise ValueError("Provide either structured `notes` or `markdown`")

        saved = self.store.save_notes(meeting_id, notes)
        meeting = self.store.get_meeting(meeting_id)
        if meeting:
            meeting.llm_provider = saved.generated_by
            self.store.save_meeting(meeting)
            self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        self._emit_event("notes_updated", {"meeting_id": meeting_id})
        return saved

    def update_meeting(self, meeting_id: str, req: UpdateMeetingRequest) -> Meeting:
        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Meeting not found: {meeting_id}")
        if req.title is not None and req.title.strip():
            meeting.title = req.title.strip()
        if req.tags is not None:
            meeting.tags = req.tags
        self.store.save_meeting(meeting)
        self._emit_event("meeting_updated", meeting.model_dump(mode="json"))
        return meeting

    def rename_speaker(self, meeting_id: str, req: RenameSpeakerRequest) -> MeetingDetail:
        detail = self.store.rename_speaker(meeting_id, req.old_label, req.new_label)
        self._emit_event("meeting_updated", detail.meeting.model_dump(mode="json"))
        return detail

    def delete_meeting(self, meeting_id: str, delete_files: bool = True) -> bool:
        status = self.get_recording_status()
        if status.is_recording and status.meeting_id == meeting_id:
            raise RuntimeError("Cannot delete a meeting while it is actively recording")
        deleted = self.store.delete_meeting(meeting_id, delete_files=delete_files)
        if deleted:
            self._emit_event("meeting_deleted", {"meeting_id": meeting_id})
        return deleted

    def search(self, query: str, limit: int = 30) -> list[SearchResult]:
        return self.store.search(query, limit=limit)

    def get_speaker_stats(self, meeting_id: str) -> list[SpeakerStats]:
        segments = self.store.get_transcript(meeting_id)
        if not segments:
            return []
        totals: dict[str, dict[str, float]] = {}
        total_sec = 0.0
        for seg in segments:
            dur = max(0.0, seg.end - seg.start)
            total_sec += dur
            entry = totals.setdefault(seg.speaker, {"segs": 0.0, "words": 0.0, "sec": 0.0})
            entry["segs"] += 1
            entry["words"] += len(seg.text.split())
            entry["sec"] += dur
        stats = [
            SpeakerStats(
                speaker=spk,
                segment_count=int(v["segs"]),
                word_count=int(v["words"]),
                speaking_seconds=round(v["sec"], 2),
                share_percent=round((v["sec"] / total_sec) * 100.0, 1) if total_sec > 0 else 0.0,
            )
            for spk, v in totals.items()
        ]
        return sorted(stats, key=lambda s: s.speaking_seconds, reverse=True)

    def get_context_window(
        self,
        meeting_id: str,
        timestamp_seconds: float,
        *,
        window_seconds: float = 45.0,
    ) -> list[TranscriptSegment]:
        start_sec = max(0.0, timestamp_seconds - window_seconds)
        end_sec = timestamp_seconds + window_seconds
        return self.get_transcript(meeting_id, start_sec=start_sec, end_sec=end_sec)

    def list_action_items(
        self,
        *,
        owner: str | None = None,
        status: str | None = "open",
        limit: int = 50,
    ) -> list[CrossMeetingActionItem]:
        owner_needle = owner.strip().lower() if owner else None
        status_needle = status.strip().lower() if status else None
        items: list[CrossMeetingActionItem] = []
        for m in self.store.list_meetings(limit=200):
            notes = self.store.get_notes(m.id)
            if not notes or not notes.action_items:
                continue
            for idx, act in enumerate(notes.action_items):
                if status_needle and act.status.lower() != status_needle:
                    continue
                if owner_needle and owner_needle not in act.owner.lower():
                    continue
                items.append(
                    CrossMeetingActionItem(
                        meeting_id=m.id,
                        meeting_title=m.title,
                        created_at=m.created_at,
                        index=idx,
                        task=act.task,
                        owner=act.owner,
                        deadline=act.deadline,
                        timestamp=act.timestamp,
                        status=act.status,
                    )
                )
                if len(items) >= limit:
                    return items
        return items

    def update_action_item_status(
        self, meeting_id: str, index: int, status: str
    ) -> CrossMeetingActionItem:
        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Meeting not found: {meeting_id}")
        notes = self.store.get_notes(meeting_id)
        if not notes or index < 0 or index >= len(notes.action_items):
            raise IndexError(f"Action item index {index} out of range for meeting {meeting_id}")
        notes.action_items[index].status = status.strip().lower()
        self.store.save_notes(meeting_id, notes)
        act = notes.action_items[index]
        self._emit_event("notes_updated", {"meeting_id": meeting_id})
        return CrossMeetingActionItem(
            meeting_id=meeting.id,
            meeting_title=meeting.title,
            created_at=meeting.created_at,
            index=index,
            task=act.task,
            owner=act.owner,
            deadline=act.deadline,
            timestamp=act.timestamp,
            status=act.status,
        )

    def list_decisions(
        self, *, query: str | None = None, limit: int = 50
    ) -> list[CrossMeetingDecision]:
        needle = query.strip().lower() if query else None
        decisions: list[CrossMeetingDecision] = []
        for m in self.store.list_meetings(limit=200):
            notes = self.store.get_notes(m.id)
            if not notes or not notes.decisions:
                continue
            for dec in notes.decisions:
                if needle and needle not in dec.decision.lower() and needle not in dec.rationale.lower():
                    continue
                decisions.append(
                    CrossMeetingDecision(
                        meeting_id=m.id,
                        meeting_title=m.title,
                        created_at=m.created_at,
                        decision=dec.decision,
                        timestamp=dec.timestamp,
                        rationale=dec.rationale,
                        decided_by=list(dec.decided_by),
                    )
                )
                if len(decisions) >= limit:
                    return decisions
        return decisions

    def export_meeting(self, meeting_id: str, fmt: str = "md") -> str:
        detail = self.get_meeting_detail(meeting_id)
        fmt_l = fmt.lower()
        if fmt_l == "json":
            return detail.model_dump_json(indent=2)
        if fmt_l == "srt":
            return render_transcript_srt(detail.transcript)
        if fmt_l == "transcript_md":
            return render_transcript_markdown(detail.meeting, detail.transcript)
        if fmt_l == "notes_md":
            if not detail.notes:
                return f"# Meeting Notes: {detail.meeting.title}\n\n_No notes generated yet._\n"
            return render_notes_markdown(detail.meeting, detail.notes)
        # Default combined Markdown
        parts = []
        if detail.notes:
            parts.append(render_notes_markdown(detail.meeting, detail.notes))
            parts.append("\n---\n")
        parts.append(render_transcript_markdown(detail.meeting, detail.transcript))
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # Processing Pipeline (Blocking & Background Jobs)
    # ------------------------------------------------------------------
    def _on_progress(self, progress: ProcessingProgress) -> None:
        self._progress[progress.meeting_id] = progress
        self._emit_event("processing_progress", progress.model_dump(mode="json"))

    def get_progress(self, meeting_id: str) -> ProcessingProgress | None:
        return self._progress.get(meeting_id)

    async def process_meeting(
        self, meeting_id: str, req: ProcessRequest | None = None
    ) -> MeetingDetail:
        detail = await run_processing_pipeline(
            meeting_id,
            store=self.store,
            providers=self.providers,
            config=self.config,
            request=req,
            on_progress=self._on_progress,
        )
        self._emit_event("meeting_updated", detail.meeting.model_dump(mode="json"))
        return detail

    def start_processing_job(
        self, meeting_id: str, req: ProcessRequest | None = None
    ) -> ProcessingProgress:
        existing = self._tasks.get(meeting_id)
        if existing and not existing.done():
            return self._progress.get(
                meeting_id,
                ProcessingProgress(
                    meeting_id=meeting_id,
                    stage="processing",
                    progress=0.1,
                    message="Already processing...",
                ),
            )

        if not self.store.get_meeting(meeting_id):
            raise KeyError(f"Meeting not found: {meeting_id}")

        initial = ProcessingProgress(
            meeting_id=meeting_id,
            stage="queued",
            progress=0.0,
            message="Queued for processing...",
        )
        self._on_progress(initial)

        loop = asyncio.get_running_loop()
        task = loop.create_task(self.process_meeting(meeting_id, req))
        self._tasks[meeting_id] = task

        def _cleanup(t: asyncio.Task[MeetingDetail]) -> None:
            self._tasks.pop(meeting_id, None)
            if t.cancelled():
                return
            exc = t.exception()
            if exc:
                logger.error("Background processing error for %s: %s", meeting_id, exc)

        task.add_done_callback(_cleanup)
        return initial

    def get_audio_path(self, meeting_id: str, track: str) -> Path:
        meeting = self.store.get_meeting(meeting_id)
        if not meeting:
            raise KeyError(f"Meeting not found: {meeting_id}")
        mapping = {
            "mixed": meeting.audio.mixed_path,
            "mic": meeting.audio.mic_path,
            "system": meeting.audio.system_path,
        }
        if track not in mapping:
            raise ValueError(f"Unknown audio track '{track}'. Expected mixed, mic, or system.")
        path_str = mapping[track]
        if not path_str:
            raise FileNotFoundError(f"Audio track '{track}' not available for meeting {meeting_id}")
        path = Path(path_str)
        if not path.exists():
            # Fallback for mixed -> system or mic if opus wasn't built
            if track == "mixed":
                for fallback in (meeting.audio.system_path, meeting.audio.mic_path):
                    if fallback and Path(fallback).exists():
                        return Path(fallback)
            raise FileNotFoundError(f"Audio file not found: {path}")
        return path
