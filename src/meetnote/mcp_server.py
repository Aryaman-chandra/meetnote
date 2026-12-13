"""
MeetNote MCP Server — connect ANY LLM agent (Claude Code, Cursor, Antigravity, Gemini CLI, etc.)
directly to MeetNote over stdio (`meetnote mcp`) or Streamable HTTP (`/mcp`).

No LLM API keys required inside MeetNote: agents read exact timestamped transcripts,
trigger local transcription, search across meetings, and save structured breakdowns
and decisions directly back into MeetNote (immediately reflected in CLI & Web GUI).
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from meetnote.config import ConfigManager
from meetnote.models import (
    ActionItem,
    AddBookmarkRequest,
    Bookmark,
    DecisionItem,
    ImportPathRequest,
    MeetingNotes,
    MeetingStatus,
    OpenQuestion,
    ProcessRequest,
    RenameSpeakerRequest,
    SaveNotesRequest,
    StartRecordingRequest,
    StopRecordingRequest,
    TopicBreakdown,
    TranscriptSegment,
    UpdateMeetingRequest,
)
from meetnote.providers.llm import (
    NOTES_JSON_SCHEMA_HINT,
    format_bookmarks_for_llm,
    format_transcript_for_llm,
)
from meetnote.service import MeetNoteService

logger = logging.getLogger(__name__)


class _ServiceBridge:
    """
    Calls the running local MeetNote daemon when available (so Web GUI & live recordings stay
    100% synced), and seamlessly falls back to in-process MeetNoteService when daemon is offline.
    """

    def __init__(self, service: MeetNoteService | None = None) -> None:
        self._local_service = service
        self._cfg_mgr = ConfigManager()

    @property
    def local(self) -> MeetNoteService:
        if self._local_service is None:
            self._local_service = MeetNoteService(self._cfg_mgr)
        return self._local_service

    def _daemon_url(self) -> str:
        return self.local.config.server_url

    def _daemon_available(self) -> bool:
        try:
            with httpx.Client(timeout=0.4) as client:
                r = client.get(f"{self._daemon_url()}/api/health")
                return r.status_code == 200
        except httpx.HTTPError:
            return False

    async def api_request(
        self, method: str, path: str, *, json_body: Any = None, params: dict[str, Any] | None = None, timeout: float = 300.0
    ) -> Any:
        url = f"{self._daemon_url()}{path}"
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method, url, json=json_body, params=params)
            resp.raise_for_status()
            if resp.headers.get("content-type", "").startswith("application/json"):
                return resp.json()
            return resp.text


def create_mcp_server(service: MeetNoteService | None = None) -> MCPServer:
    """Create the MCPServer wired to MeetNote's unified engine."""
    bridge = _ServiceBridge(service=service)
    use_direct_only = service is not None

    mcp = MCPServer(
        "MeetNote",
        instructions=(
            "MeetNote records local meetings (dual-track microphone + system speaker output), "
            "diarizes remote speakers, and produces exact timestamped transcripts. "
            "Start with `get_latest_meeting` for recent calls or `list_meetings`/`search_meetings` "
            "for older ones. Use `get_context_window` to zoom into specific timestamps or bookmarks "
            "without loading full transcripts, `get_speaker_stats` + `rename_speaker` to identify "
            "speakers, `update_meeting` to set descriptive titles/tags, `save_notes` to persist "
            "structured timestamped breakdowns/decisions/action items back into MeetNote, and "
            "`list_open_action_items`/`list_decisions` to track commitments across all meetings."
        ),
    )

    def _use_daemon() -> bool:
        return (not use_direct_only) and bridge._daemon_available()

    async def _daemon_or_local(method: str, path: str, local_fn, *, json_body: Any = None, params: dict[str, Any] | None = None, timeout: float = 300.0):
        """Call the running daemon when available, falling back cleanly to local service on 404/offline."""
        if _use_daemon():
            try:
                return await bridge.api_request(
                    method, path, json_body=json_body, params=params, timeout=timeout
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise
        return local_fn()

    # ------------------------------------------------------------------
    # MCP TOOLS
    # ------------------------------------------------------------------
    @mcp.tool()
    async def get_recording_status() -> str:
        """Check whether MeetNote is currently recording a meeting."""
        if _use_daemon():
            data = await bridge.api_request("GET", "/api/recording/status")
            return json.dumps(data, indent=2)
        return bridge.local.get_recording_status().model_dump_json(indent=2)

    @mcp.tool()
    async def get_meeting_detection_status() -> str:
        """Check deterministic meeting presence state (IDLE / IN_MEETING), detected provider, and signals."""
        if _use_daemon():
            data = await bridge.api_request("GET", "/api/detector/status")
            return json.dumps(data, indent=2)
        return bridge.local.get_detector_status().model_dump_json(indent=2)

    @mcp.tool()
    async def start_recording(
        title: str | None = None,
        mic_device: str | None = None,
        system_device: str | None = None,
    ) -> str:
        """Start recording a meeting (captures both microphone and system speaker output)."""
        req = StartRecordingRequest(
            title=title, mic_device=mic_device, system_device=system_device
        )
        if _use_daemon():
            data = await bridge.api_request(
                "POST", "/api/recording/start", json_body=req.model_dump(mode="json")
            )
            return json.dumps(data, indent=2)
        return bridge.local.start_recording(req).model_dump_json(indent=2)

    @mcp.tool()
    async def stop_recording(auto_process: bool = False) -> str:
        """Stop the active meeting recording and save mic + system audio files."""
        req = StopRecordingRequest(auto_process=auto_process)
        if _use_daemon():
            data = await bridge.api_request(
                "POST", "/api/recording/stop", json_body=req.model_dump(mode="json")
            )
            return json.dumps(data, indent=2)
        return bridge.local.stop_recording(req).model_dump_json(indent=2)

    @mcp.tool()
    async def pause_recording() -> str:
        """Pause the currently active recording without ending the meeting."""
        if _use_daemon():
            data = await bridge.api_request("POST", "/api/recording/pause")
            return json.dumps(data, indent=2)
        return bridge.local.pause_recording().model_dump_json(indent=2)

    @mcp.tool()
    async def resume_recording() -> str:
        """Resume a paused meeting recording into a seamless continuous audio file."""
        if _use_daemon():
            data = await bridge.api_request("POST", "/api/recording/resume")
            return json.dumps(data, indent=2)
        return bridge.local.resume_recording().model_dump_json(indent=2)

    @mcp.tool()
    async def add_bookmark(
        label: str = "",
        meeting_id: str | None = None,
        timestamp_seconds: float | None = None,
    ) -> str:
        """
        Add a timestamped bookmark to the active recording (when meeting_id is None)
        or retroactively to any existing meeting.
        """
        req = AddBookmarkRequest(label=label, timestamp_seconds=timestamp_seconds)
        if _use_daemon():
            path = (
                "/api/recording/bookmark"
                if meeting_id is None
                else f"/api/meetings/{meeting_id}/bookmarks"
            )
            data = await bridge.api_request("POST", path, json_body=req.model_dump(mode="json"))
            return json.dumps(data, indent=2)
        bm = bridge.local.add_bookmark(
            meeting_id=meeting_id,
            label=label,
            timestamp_seconds=timestamp_seconds,
        )
        return bm.model_dump_json(indent=2)

    @mcp.tool()
    async def list_bookmarks(meeting_id: str) -> str:
        """List all user-marked bookmarks (timestamps and labels) for a meeting."""
        if _use_daemon():
            data = await bridge.api_request("GET", f"/api/meetings/{meeting_id}")
            bms = data.get("bookmarks") or data.get("meeting", {}).get("bookmarks", [])
            return json.dumps(bms, indent=2)
        detail = bridge.local.get_meeting_detail(meeting_id)
        return json.dumps([b.model_dump(mode="json") for b in detail.meeting.bookmarks], indent=2)

    @mcp.tool()
    async def import_audio(
        file_path: str,
        title: str | None = None,
        track: str = "system",
    ) -> str:
        """
        Import an external local audio or video file (.mp3, .m4a, .wav, .ogg, .opus, .flac, .mp4, .mkv, .webm)
        into MeetNote as a recorded meeting ready for transcription and analysis.
        """
        req = ImportPathRequest(file_path=file_path, title=title, track=track)
        if _use_daemon():
            data = await bridge.api_request(
                "POST",
                "/api/meetings/import-path",
                json_body=req.model_dump(mode="json"),
                timeout=300.0,
            )
            return json.dumps(data, indent=2)
        meeting = await asyncio.to_thread(
            bridge.local.import_audio,
            Path(file_path),
            title=title,
            track=track,
        )
        return meeting.model_dump_json(indent=2)

    @mcp.tool()
    async def list_meetings(limit: int = 20, status: str | None = None) -> str:
        """List recorded meetings with IDs, titles, durations, statuses, and counts."""
        if _use_daemon():
            params: dict[str, Any] = {"limit": limit}
            if status:
                params["status"] = status
            data = await bridge.api_request("GET", "/api/meetings", params=params)
            return json.dumps(data, indent=2)
        st = MeetingStatus(status) if status else None
        meetings = bridge.local.list_meetings(limit=limit, status=st)
        return json.dumps([m.model_dump(mode="json") for m in meetings], indent=2)

    @mcp.tool()
    async def get_meeting(meeting_id: str) -> str:
        """Get metadata, status, speakers, and summary stats for a specific meeting."""
        if _use_daemon():
            data = await bridge.api_request("GET", f"/api/meetings/{meeting_id}")
            return json.dumps(data.get("meeting", data), indent=2)
        detail = bridge.local.get_meeting_detail(meeting_id)
        return detail.meeting.model_dump_json(indent=2)

    @mcp.tool()
    async def get_transcript(
        meeting_id: str,
        start_sec: float | None = None,
        end_sec: float | None = None,
        speaker: str | None = None,
        format: str = "markdown",
    ) -> str:
        """
        Read the exact verbatim timestamped transcript of a meeting.
        Supports filtering by time range (`start_sec`, `end_sec`) and `speaker` so long meetings
        can be inspected cleanly without exceeding context limits.
        """
        if _use_daemon():
            params: dict[str, Any] = {}
            if start_sec is not None:
                params["start_sec"] = start_sec
            if end_sec is not None:
                params["end_sec"] = end_sec
            if speaker:
                params["speaker"] = speaker
            raw_segments = await bridge.api_request(
                "GET", f"/api/meetings/{meeting_id}/transcript", params=params
            )
            if format.lower() == "json":
                return json.dumps(raw_segments, indent=2)
            # Format MM:SS via model validation
            from meetnote.models import TranscriptSegment

            segs = [TranscriptSegment.model_validate(s) for s in raw_segments]
            return format_transcript_for_llm(segs) if segs else "(No transcript segments found)"

        segs = bridge.local.get_transcript(
            meeting_id, start_sec=start_sec, end_sec=end_sec, speaker=speaker
        )
        if format.lower() == "json":
            return json.dumps([s.model_dump(mode="json") for s in segs], indent=2)
        return format_transcript_for_llm(segs) if segs else "(No transcript segments found)"

    @mcp.tool()
    async def get_notes(meeting_id: str, format: str = "markdown") -> str:
        """Retrieve saved structured meeting notes (breakdown, decisions, action items)."""
        if _use_daemon():
            if format.lower() == "json":
                data = await bridge.api_request("GET", f"/api/meetings/{meeting_id}")
                return json.dumps(data.get("notes"), indent=2)
            return str(
                await bridge.api_request(
                    "GET", f"/api/meetings/{meeting_id}/export", params={"fmt": "notes_md"}
                )
            )
        if format.lower() == "json":
            notes = bridge.local.get_notes(meeting_id)
            return notes.model_dump_json(indent=2) if notes else "null"
        return bridge.local.export_meeting(meeting_id, fmt="notes_md")

    @mcp.tool()
    async def save_notes(
        meeting_id: str,
        overview: str = "",
        topics: list[dict[str, Any]] | None = None,
        decisions: list[dict[str, Any]] | None = None,
        action_items: list[dict[str, Any]] | None = None,
        open_questions: list[dict[str, Any]] | None = None,
        markdown: str | None = None,
        generated_by: str = "mcp-agent",
    ) -> str:
        """
        Save extracted structured notes and/or Markdown back into MeetNote for a meeting.
        Saved notes immediately appear in MeetNote's Web GUI, CLI, search index, and `notes.md`.

        Structured fields (all optional if `markdown` is supplied):
        - overview: concise executive overview
        - topics: list of {title, start_time, end_time, summary, key_points: [str], speakers: [str]}
        - decisions: list of {decision, timestamp, rationale, decided_by: [str]}
        - action_items: list of {task, owner, deadline, timestamp, status}
        - open_questions: list of {question, timestamp, context}
        """
        has_structured = bool(
            overview or topics or decisions or action_items or open_questions
        )
        notes_obj = (
            MeetingNotes(
                overview=overview,
                topics=[TopicBreakdown.model_validate(t) for t in (topics or [])],
                decisions=[DecisionItem.model_validate(d) for d in (decisions or [])],
                action_items=[ActionItem.model_validate(a) for a in (action_items or [])],
                open_questions=[OpenQuestion.model_validate(q) for q in (open_questions or [])],
                raw_markdown=markdown,
                generated_by=generated_by,
            )
            if has_structured
            else None
        )
        req = SaveNotesRequest(
            notes=notes_obj,
            markdown=markdown if not has_structured else None,
            generated_by=generated_by,
        )
        if _use_daemon():
            data = await bridge.api_request(
                "PUT", f"/api/meetings/{meeting_id}/notes", json_body=req.model_dump(mode="json")
            )
            return json.dumps(data, indent=2)
        saved = bridge.local.save_notes(meeting_id, req)
        return saved.model_dump_json(indent=2)

    @mcp.tool()
    async def transcribe_meeting(
        meeting_id: str,
        stt_provider: str | None = None,
        stt_model: str | None = None,
        diarization_provider: str | None = None,
        language: str | None = None,
    ) -> str:
        """
        Run local/configured audio-to-text transcription (and optional remote diarization)
        on a recorded meeting WITHOUT calling an LLM, so you (the agent) can analyze the
        resulting timestamped transcript directly.
        """
        req = ProcessRequest(
            stt_provider=stt_provider,
            stt_model=stt_model,
            diarization_provider=diarization_provider,
            language=language,
            skip_llm=True,
        )
        if _use_daemon():
            data = await bridge.api_request(
                "POST",
                f"/api/meetings/{meeting_id}/process",
                params={"sync": "true"},
                json_body=req.model_dump(mode="json"),
                timeout=1800.0,
            )
            meeting = data.get("meeting", {})
            return json.dumps(
                {
                    "meeting_id": meeting_id,
                    "status": meeting.get("status"),
                    "segment_count": meeting.get("segment_count"),
                    "message": "Transcription complete. Call get_transcript to inspect it.",
                },
                indent=2,
            )
        detail = await bridge.local.process_meeting(meeting_id, req)
        return json.dumps(
            {
                "meeting_id": meeting_id,
                "status": detail.meeting.status.value,
                "segment_count": len(detail.transcript),
                "message": "Transcription complete. Call get_transcript to inspect it.",
            },
            indent=2,
        )

    @mcp.tool()
    async def rename_speaker(meeting_id: str, old_label: str, new_label: str) -> str:
        """Rename a speaker label (e.g. 'Remote 1' -> 'Alex') across transcript and notes."""
        req = RenameSpeakerRequest(old_label=old_label, new_label=new_label)
        if _use_daemon():
            data = await bridge.api_request(
                "POST",
                f"/api/meetings/{meeting_id}/speakers/rename",
                json_body=req.model_dump(mode="json"),
            )
            return json.dumps(data.get("meeting", data), indent=2)
        detail = bridge.local.rename_speaker(meeting_id, req)
        return detail.meeting.model_dump_json(indent=2)

    @mcp.tool()
    async def search_meetings(query: str, limit: int = 20) -> str:
        """Full-text search across all meeting titles, timestamped transcripts, and notes."""
        if _use_daemon():
            data = await bridge.api_request(
                "GET", "/api/search", params={"q": query, "limit": limit}
            )
            return json.dumps(data, indent=2)
        results = bridge.local.search(query, limit=limit)
        return json.dumps([r.model_dump(mode="json") for r in results], indent=2)

    @mcp.tool()
    async def list_devices() -> str:
        """List available microphones and speaker output monitors for the current OS."""
        if _use_daemon():
            data = await bridge.api_request("GET", "/api/devices")
            return json.dumps(data, indent=2)
        return json.dumps([d.model_dump(mode="json") for d in bridge.local.list_devices()], indent=2)

    @mcp.tool()
    async def get_latest_meeting(
        include_transcript: bool = True,
        include_notes: bool = True,
    ) -> str:
        """
        One-shot retrieval of the most recent meeting: metadata, bookmarks, speaker stats,
        and (optionally) its full timestamped transcript and saved notes.
        Ideal starting point for prompts like 'summarize my last meeting'.
        """
        meetings = json.loads(await list_meetings(limit=1))
        if not meetings:
            return json.dumps({"error": "No meetings recorded yet."}, indent=2)
        mid = str(meetings[0]["id"])
        result: dict[str, Any] = {
            "meeting": meetings[0],
            "bookmarks": json.loads(await list_bookmarks(mid)),
            "speaker_stats": json.loads(await get_speaker_stats(mid)),
        }
        if include_transcript:
            result["transcript_markdown"] = await get_transcript(mid, format="markdown")
        if include_notes:
            result["notes_markdown"] = await get_notes(mid, format="markdown")
        return json.dumps(result, indent=2)

    @mcp.tool()
    async def get_context_window(
        meeting_id: str,
        timestamp_seconds: float,
        window_seconds: float = 45.0,
        format: str = "markdown",
    ) -> str:
        """
        Read a focused slice of a transcript around `timestamp_seconds` (±`window_seconds`).
        Ideal for zooming into a bookmark, decision, or specific moment in a long 1-2 hour meeting.
        """
        data = await _daemon_or_local(
            "GET",
            f"/api/meetings/{meeting_id}/context",
            lambda: [
                s.model_dump(mode="json")
                for s in bridge.local.get_context_window(
                    meeting_id, timestamp_seconds, window_seconds=window_seconds
                )
            ],
            params={"timestamp_seconds": timestamp_seconds, "window_seconds": window_seconds},
        )
        if format.lower() == "json":
            return json.dumps(data, indent=2)
        segs = [TranscriptSegment.model_validate(s) for s in data]
        return format_transcript_for_llm(segs) if segs else "(No transcript segments in that window)"

    @mcp.tool()
    async def get_speaker_stats(meeting_id: str) -> str:
        """Return talk-time seconds, share percentage, word count, and turn count per speaker."""
        data = await _daemon_or_local(
            "GET",
            f"/api/meetings/{meeting_id}/speaker-stats",
            lambda: [s.model_dump(mode="json") for s in bridge.local.get_speaker_stats(meeting_id)],
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def update_meeting(
        meeting_id: str,
        title: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """Update a meeting's title (e.g. replace auto-generated date title) and/or tags."""
        req = UpdateMeetingRequest(title=title, tags=tags)
        data = await _daemon_or_local(
            "PATCH",
            f"/api/meetings/{meeting_id}",
            lambda: bridge.local.update_meeting(meeting_id, req).model_dump(mode="json"),
            json_body=req.model_dump(mode="json"),
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def list_open_action_items(
        owner: str | None = None,
        include_done: bool = False,
        limit: int = 50,
    ) -> str:
        """List open (or all) action items aggregated across every recorded meeting."""
        status_filter = None if include_done else "open"
        params: dict[str, Any] = {"limit": limit}
        if owner:
            params["owner"] = owner
        if status_filter is not None:
            params["status"] = status_filter
        data = await _daemon_or_local(
            "GET",
            "/api/action-items",
            lambda: [
                a.model_dump(mode="json")
                for a in bridge.local.list_action_items(
                    owner=owner, status=status_filter, limit=limit
                )
            ],
            params=params,
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def update_action_item_status(
        meeting_id: str,
        index: int,
        status: str = "done",
    ) -> str:
        """Mark an action item in a meeting as 'done' or 'open' (0-based index from list_open_action_items)."""
        data = await _daemon_or_local(
            "PATCH",
            f"/api/meetings/{meeting_id}/action-items/{index}",
            lambda: bridge.local.update_action_item_status(meeting_id, index, status).model_dump(
                mode="json"
            ),
            json_body={"status": status},
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def list_decisions(query: str | None = None, limit: int = 50) -> str:
        """List decisions made across all meetings (optionally filtered by keyword/topic)."""
        params: dict[str, Any] = {"limit": limit}
        if query:
            params["q"] = query
        data = await _daemon_or_local(
            "GET",
            "/api/decisions",
            lambda: [
                d.model_dump(mode="json")
                for d in bridge.local.list_decisions(query=query, limit=limit)
            ],
            params=params,
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def process_meeting(
        meeting_id: str,
        stt_provider: str | None = None,
        stt_model: str | None = None,
        diarization_provider: str | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
        language: str | None = None,
        skip_stt: bool = False,
    ) -> str:
        """Run the full MeetNote processing pipeline (STT + optional diarization + optional LLM notes)."""
        req = ProcessRequest(
            stt_provider=stt_provider,
            stt_model=stt_model,
            diarization_provider=diarization_provider,
            llm_provider=llm_provider,
            llm_model=llm_model,
            language=language,
            skip_stt=skip_stt,
        )
        if _use_daemon():
            data = await bridge.api_request(
                "POST",
                f"/api/meetings/{meeting_id}/process",
                params={"sync": "true"},
                json_body=req.model_dump(mode="json"),
                timeout=1800.0,
            )
            return json.dumps(data.get("meeting", data), indent=2)
        detail = await bridge.local.process_meeting(meeting_id, req)
        return detail.meeting.model_dump_json(indent=2)

    @mcp.tool()
    async def export_meeting(meeting_id: str, format: str = "md") -> str:
        """Export a meeting in 'md' (combined), 'notes_md', 'transcript_md', 'srt', or 'json' format."""
        data = await _daemon_or_local(
            "GET",
            f"/api/meetings/{meeting_id}/export",
            lambda: bridge.local.export_meeting(meeting_id, fmt=format),
            params={"fmt": format},
        )
        return data if isinstance(data, str) else json.dumps(data, indent=2)

    @mcp.tool()
    async def list_stt_models() -> str:
        """List active STT model/language settings and local faster-whisper presets with cache status."""
        data = await _daemon_or_local(
            "GET",
            "/api/stt/models",
            lambda: bridge.local.list_stt_models(),
        )
        return json.dumps(data, indent=2)

    @mcp.tool()
    async def set_stt_model(
        model: str,
        language: str | None = None,
        provider: str | None = None,
    ) -> str:
        """
        Switch the default STT model (e.g. 'large-v3-turbo' for Hindi/Hinglish, 'base.en' for fast English).
        Pass language='auto' for automatic language detection, 'hi' for Hindi, 'en' for English, or omit to auto-adjust.
        """
        lang_arg: str | None = "__UNSET__" if language is None else language
        data = await _daemon_or_local(
            "PUT",
            "/api/stt/model",
            lambda: bridge.local.set_stt_model(model, language=lang_arg, provider=provider),
            json_body={"model": model, "language": lang_arg, "provider": provider},
        )
        return json.dumps(data, indent=2)

    # ------------------------------------------------------------------
    # MCP RESOURCES
    # ------------------------------------------------------------------
    @mcp.resource("meetnote://meetings")
    async def resource_meetings() -> str:
        return await list_meetings(limit=50)

    @mcp.resource("meetnote://meetings/latest")
    async def resource_latest_meeting() -> str:
        return await get_latest_meeting(include_transcript=True, include_notes=True)

    @mcp.resource("meetnote://meetings/{meeting_id}/transcript")
    async def resource_transcript(meeting_id: str) -> str:
        return await get_transcript(meeting_id, format="markdown")

    @mcp.resource("meetnote://meetings/{meeting_id}/notes")
    async def resource_notes(meeting_id: str) -> str:
        return await get_notes(meeting_id, format="markdown")

    @mcp.resource("meetnote://meetings/{meeting_id}/bookmarks")
    async def resource_bookmarks(meeting_id: str) -> str:
        return await list_bookmarks(meeting_id)

    @mcp.resource("meetnote://action-items/open")
    async def resource_open_actions() -> str:
        return await list_open_action_items(include_done=False, limit=100)

    @mcp.resource("meetnote://decisions")
    async def resource_decisions() -> str:
        return await list_decisions(limit=100)

    # ------------------------------------------------------------------
    # MCP PROMPTS (ready-to-use workflows & templates for connected LLM agents)
    # ------------------------------------------------------------------
    _TEMPLATE_GUIDANCE: dict[str, str] = {
        "general": (
            "Focus on chronological topic-by-topic breakdown, exact decisions with rationale, "
            "concrete action items with owners & deadlines, and open questions."
        ),
        "engineering": (
            "Engineering / Architecture template: capture technical trade-offs, benchmarks/metrics, "
            "API/schema/infra decisions, rejected alternatives, technical debt/risks, and PR/ticket owners."
        ),
        "one_on_one": (
            "1-on-1 template: capture goals & progress updates, feedback given/received, blockers, "
            "career/growth discussion points, and commitments for both manager and report."
        ),
        "standup": (
            "Standup template: break down per speaker what was completed, what is planned next, "
            "blockers raised, and any quick coordination decisions."
        ),
        "client": (
            "Client / External Call template: capture client requirements, scope/pricing commitments, "
            "objections or concerns, timelines promised, and explicit follow-ups with owners."
        ),
    }

    @mcp.prompt()
    async def analyze_meeting(meeting_id: str, template: str = "general") -> str:
        """
        Produce a thorough timestamped breakdown, decisions, and action items, then save them.
        Supported templates: general, engineering, one_on_one, standup, client.
        """
        transcript = await get_transcript(meeting_id, format="markdown")
        bm_raw = json.loads(await list_bookmarks(meeting_id))
        bookmarks = [Bookmark.model_validate(b) for b in bm_raw] if bm_raw else []
        bm_formatted = format_bookmarks_for_llm(bookmarks)
        bm_section = (
            "\nUser-Bookmarked Key Moments (PAY SPECIAL ATTENTION to what was discussed, decided, "
            f"or assigned around these exact timestamps):\n{bm_formatted}\n\n"
            if bm_formatted
            else ""
        )
        stats_raw = json.loads(await get_speaker_stats(meeting_id))
        stats_lines = [
            f"- {s['speaker']}: {s['speaking_seconds']}s ({s['share_percent']}%, {s['word_count']} words)"
            for s in stats_raw
        ]
        stats_section = (
            "\nSpeaker Talk-Time Breakdown:\n" + "\n".join(stats_lines) + "\n"
            if stats_lines
            else ""
        )
        tmpl_note = _TEMPLATE_GUIDANCE.get(template.lower(), _TEMPLATE_GUIDANCE["general"])
        return (
            f"Analyze meeting `{meeting_id}` thoroughly using the `{template}` template.\n"
            f"Template guidance: {tmpl_note}\n"
            "Unlike generic summaries, preserve EXACTLY what was said, debated, and decided, "
            "anchored to exact `[MM:SS]` timestamps.\n\n"
            f"1. Read the full timestamped transcript below.\n"
            f"2. If the meeting still has a generic date title, call `update_meeting` with a concise, "
            f"descriptive title and relevant tags.\n"
            f"3. If generic labels like 'Remote 1' can be identified from greetings/mentions in the "
            f"transcript, offer or apply `rename_speaker`.\n"
            f"4. Call `save_notes` for meeting `{meeting_id}` with structured fields matching:\n"
            f"{NOTES_JSON_SCHEMA_HINT}\n"
            f"{stats_section}{bm_section}\n"
            f"Transcript:\n{transcript}"
        )

    @mcp.prompt()
    async def identify_speakers(meeting_id: str) -> str:
        """Infer real names for diarized labels ('Remote 1', 'Remote 2', ...) from transcript clues."""
        transcript = await get_transcript(meeting_id, format="markdown")
        stats = await get_speaker_stats(meeting_id)
        return (
            f"Inspect meeting `{meeting_id}` to identify the real names behind generic speaker labels "
            "(such as `Remote`, `Remote 1`, `Remote 2`).\n"
            "Look for greetings ('Hey Alex...'), self-introductions, handoffs ('Over to you, Priya'), "
            "and role context. Report your evidence with exact `[MM:SS]` citations, and call "
            "`rename_speaker` for any speaker you can identify with high confidence.\n\n"
            f"Speaker Stats:\n{stats}\n\n"
            f"Transcript:\n{transcript}"
        )

    @mcp.prompt()
    async def weekly_digest(limit: int = 15) -> str:
        """Aggregate recent meetings, decisions, and open action items into an executive digest."""
        meetings = await list_meetings(limit=limit)
        actions = await list_open_action_items(include_done=False, limit=100)
        decisions = await list_decisions(limit=100)
        return (
            "Produce a concise, high-signal cross-meeting digest from the recent MeetNote data below:\n"
            "1. Key Decisions Made (grouped by theme, with meeting title & timestamp)\n"
            "2. Open Action Items (grouped by owner, highlighting deadlines/overdue items)\n"
            "3. Recurring Risks, Blockers, or Unresolved Threads\n\n"
            f"Recent Meetings:\n{meetings}\n\n"
            f"Decisions:\n{decisions}\n\n"
            f"Open Action Items:\n{actions}"
        )

    @mcp.prompt()
    async def audit_decisions(meeting_id: str) -> str:
        """Audit every decision made in a meeting with exact quote/timestamp evidence."""
        transcript = await get_transcript(meeting_id, format="markdown")
        return (
            f"Audit meeting `{meeting_id}` for every explicit and implicit decision made.\n"
            "For each decision, cite the exact `[MM:SS]` timestamp, who proposed it, who confirmed it, "
            "and any rejected alternatives or caveats.\n\n"
            f"Transcript:\n{transcript}"
        )

    return mcp


def run_mcp_stdio() -> None:
    """Entrypoint for `meetnote mcp` (stdio transport for Claude Code, Cursor, Antigravity, etc.)."""
    server = create_mcp_server()
    server.run(transport="stdio")
