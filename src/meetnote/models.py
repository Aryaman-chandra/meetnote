"""Core data models shared across CLI, Daemon, Web GUI, and MCP Server."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


def utc_now() -> datetime:
    return datetime.now(UTC)


def format_timestamp(seconds: float) -> str:
    """Format seconds as HH:MM:SS or MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_srt_timestamp(seconds: float) -> str:
    """Format seconds as HH:MM:SS,mmm for SRT subtitles."""
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


class MeetingStatus(StrEnum):
    RECORDING = "recording"
    RECORDED = "recorded"
    PROCESSING = "processing"
    TRANSCRIBED = "transcribed"  # Transcript ready (can be analyzed by MCP agent or LLM)
    COMPLETED = "completed"      # Transcript + structured notes ready
    FAILED = "failed"


class WordTimestamp(BaseModel):
    start: float
    end: float
    word: str
    probability: float | None = None


class TranscriptSegment(BaseModel):
    id: int = 0
    start: float = Field(..., description="Start time in seconds from recording start")
    end: float = Field(..., description="End time in seconds from recording start")
    speaker: str = Field(..., description="Speaker label, e.g. 'Me', 'Remote', 'Remote 1', or custom name")
    track: str = Field(..., description="Source audio track: 'mic' or 'system'")
    text: str
    confidence: float | None = None
    words: list[WordTimestamp] = Field(default_factory=list)

    @property
    def start_formatted(self) -> str:
        return format_timestamp(self.start)

    @property
    def end_formatted(self) -> str:
        return format_timestamp(self.end)


class TopicBreakdown(BaseModel):
    title: str
    start_time: str = Field(..., description="Timestamp e.g. 00:02:15")
    end_time: str = Field(..., description="Timestamp e.g. 00:08:40")
    summary: str = Field(..., description="Detailed breakdown of what was discussed")
    key_points: list[str] = Field(default_factory=list, description="Specific points, arguments, numbers, quotes")
    speakers: list[str] = Field(default_factory=list)


class DecisionItem(BaseModel):
    decision: str
    timestamp: str = Field(..., description="Exact timestamp citation e.g. 00:14:22")
    rationale: str = ""
    decided_by: list[str] = Field(default_factory=list)


class ActionItem(BaseModel):
    task: str
    owner: str = "Unassigned"
    deadline: str | None = None
    timestamp: str = Field(..., description="Exact timestamp citation e.g. 00:18:05")
    status: str = "open"


class OpenQuestion(BaseModel):
    question: str
    timestamp: str = Field(..., description="Exact timestamp citation e.g. 00:21:10")
    context: str = ""


class MeetingNotes(BaseModel):
    overview: str = ""
    topics: list[TopicBreakdown] = Field(default_factory=list)
    decisions: list[DecisionItem] = Field(default_factory=list)
    action_items: list[ActionItem] = Field(default_factory=list)
    open_questions: list[OpenQuestion] = Field(default_factory=list)
    raw_markdown: str | None = None
    generated_by: str = "unknown"
    generated_at: datetime = Field(default_factory=utc_now)


class Bookmark(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:8])
    timestamp_seconds: float
    label: str = ""
    created_at: datetime = Field(default_factory=utc_now)

    @property
    def timestamp_formatted(self) -> str:
        return format_timestamp(self.timestamp_seconds)


class AudioFiles(BaseModel):
    mic_path: str | None = None
    system_path: str | None = None
    mixed_path: str | None = None


class Meeting(BaseModel):
    id: str
    title: str
    created_at: datetime = Field(default_factory=utc_now)
    ended_at: datetime | None = None
    duration_seconds: float = 0.0
    status: MeetingStatus = MeetingStatus.RECORDED
    directory: str
    audio: AudioFiles = Field(default_factory=AudioFiles)
    mic_device: str | None = None
    system_device: str | None = None
    stt_provider: str | None = None
    diarization_provider: str | None = None
    llm_provider: str | None = None
    speaker_map: dict[str, str] = Field(default_factory=dict)
    segment_count: int = 0
    decision_count: int = 0
    action_item_count: int = 0
    error_message: str | None = None
    tags: list[str] = Field(default_factory=list)
    bookmarks: list[Bookmark] = Field(default_factory=list)


class MeetingDetail(BaseModel):
    meeting: Meeting
    transcript: list[TranscriptSegment] = Field(default_factory=list)
    notes: MeetingNotes | None = None
    bookmarks: list[Bookmark] = Field(default_factory=list)

    @model_validator(mode="after")
    def _sync_bookmarks(self) -> MeetingDetail:
        if not self.bookmarks and self.meeting.bookmarks:
            self.bookmarks = list(self.meeting.bookmarks)
        return self


class AudioDevice(BaseModel):
    name: str
    description: str
    kind: str  # "source" (mic) or "monitor" (speaker output) or "sink"
    state: str = "UNKNOWN"
    is_default: bool = False


class RecordingStatus(BaseModel):
    is_recording: bool = False
    is_paused: bool = False
    meeting_id: str | None = None
    title: str | None = None
    started_at: datetime | None = None
    elapsed_seconds: float = 0.0
    mic_device: str | None = None
    system_device: str | None = None


class ProcessingProgress(BaseModel):
    meeting_id: str
    stage: str  # queued, transcribing_mic, transcribing_system, diarizing, merging, extracting_notes, completed, failed
    progress: float = 0.0  # 0.0 to 1.0
    message: str = ""
    error: str | None = None


class SearchResult(BaseModel):
    meeting_id: str
    meeting_title: str
    created_at: datetime
    match_type: str  # "transcript", "notes", "title"
    snippet: str
    timestamp: str | None = None
    speaker: str | None = None


class SpeakerStats(BaseModel):
    speaker: str
    segment_count: int = 0
    word_count: int = 0
    speaking_seconds: float = 0.0
    share_percent: float = 0.0


class CrossMeetingActionItem(BaseModel):
    meeting_id: str
    meeting_title: str
    created_at: datetime
    index: int
    task: str
    owner: str = "Unassigned"
    deadline: str | None = None
    timestamp: str = ""
    status: str = "open"


class CrossMeetingDecision(BaseModel):
    meeting_id: str
    meeting_title: str
    created_at: datetime
    decision: str
    timestamp: str = ""
    rationale: str = ""
    decided_by: list[str] = Field(default_factory=list)


class ProcessRequest(BaseModel):
    stt_provider: str | None = None
    stt_model: str | None = None
    language: str | None = None
    diarization_provider: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    skip_stt: bool = False
    skip_llm: bool = False
    extra_instructions: str | None = None


class SaveNotesRequest(BaseModel):
    notes: MeetingNotes | None = None
    markdown: str | None = None
    generated_by: str = "mcp-agent"


class StartRecordingRequest(BaseModel):
    title: str | None = None
    mic_device: str | None = None
    system_device: str | None = None
    tags: list[str] = Field(default_factory=list)


class StopRecordingRequest(BaseModel):
    auto_process: bool | None = None
    skip_llm: bool = False


class RenameSpeakerRequest(BaseModel):
    old_label: str
    new_label: str


class UpdateMeetingRequest(BaseModel):
    title: str | None = None
    tags: list[str] | None = None


class AddBookmarkRequest(BaseModel):
    label: str = ""
    timestamp_seconds: float | None = None


class ImportPathRequest(BaseModel):
    file_path: str
    title: str | None = None
    track: str = "system"
    tags: list[str] = Field(default_factory=list)


class SetSTTModelRequest(BaseModel):
    model: str
    language: str | None = "__UNSET__"
    provider: str | None = None


class BrowserRTCSignalRequest(BaseModel):
    active: bool = True
    origin: str = ""
    provider: str | None = None
    has_audio: bool = True
    has_video: bool = False
    ice_state: str = "connected"


class ProviderInfo(BaseModel):
    name: str
    kind: str  # "stt", "diarization", "llm"
    description: str
    available: bool
    reason: str | None = None
    requires_api_key: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
