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
            "MeetNote records local meetings (dual-track microphone + system speaker output) "
            "and generates exact timestamped transcripts. Use these tools to inspect meetings, "
            "trigger local audio-to-text transcription, read timestamped transcript slices, "
            "search across meetings, and save structured timestamped breakdowns, decisions, "
            "and action items back into MeetNote."
        ),
    )

    def _use_daemon() -> bool:
        return (not use_direct_only) and bridge._daemon_available()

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
            lines = [
                f"[{s['start']:.1f}s - {s['end']:.1f}s] {s['speaker']}: {s['text']}"
                for s in raw_segments
            ]
            # Prefer formatted MM:SS via model validation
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
        """List available PipeWire/PulseAudio microphones and speaker output monitors."""
        if _use_daemon():
            data = await bridge.api_request("GET", "/api/devices")
            return json.dumps(data, indent=2)
        return json.dumps([d.model_dump(mode="json") for d in bridge.local.list_devices()], indent=2)

    # ------------------------------------------------------------------
    # MCP RESOURCES
    # ------------------------------------------------------------------
    @mcp.resource("meetnote://meetings")
    async def resource_meetings() -> str:
        return await list_meetings(limit=50)

    @mcp.resource("meetnote://meetings/{meeting_id}/transcript")
    async def resource_transcript(meeting_id: str) -> str:
        return await get_transcript(meeting_id, format="markdown")

    @mcp.resource("meetnote://meetings/{meeting_id}/notes")
    async def resource_notes(meeting_id: str) -> str:
        return await get_notes(meeting_id, format="markdown")

    # ------------------------------------------------------------------
    # MCP PROMPTS (ready-to-use workflows for connected LLM agents)
    # ------------------------------------------------------------------
    @mcp.prompt()
    async def analyze_meeting(meeting_id: str) -> str:
        """Produce a thorough timestamped breakdown, decisions, and action items, then save them."""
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
        return (
            f"Analyze meeting `{meeting_id}` thoroughly. Unlike generic summaries, preserve "
            "EXACTLY what was said, debated, and decided, with exact timestamp citations.\n\n"
            f"1. Read the full timestamped transcript below.\n"
            f"2. Extract:\n"
            f"   - Overview\n"
            f"   - Chronological Topic-by-Topic Breakdown with [start_time - end_time] and specific key points\n"
            f"   - Exact Decisions Made with [timestamp], rationale, and who agreed\n"
            f"   - Action Items with owner, deadline (if mentioned), and [timestamp]\n"
            f"   - Open Questions / Unresolved Risks with [timestamp]\n"
            f"3. Call the `save_notes` tool for meeting `{meeting_id}` with the structured fields "
            f"following this schema:\n{NOTES_JSON_SCHEMA_HINT}\n"
            f"{bm_section}"
            f"Transcript:\n{transcript}"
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
