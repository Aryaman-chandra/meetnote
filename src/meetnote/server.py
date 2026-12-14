"""Unified local FastAPI Daemon serving REST API, SSE live events, Audio streaming, MCP HTTP, and Web GUI."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from meetnote.config import AppConfig, ConfigManager
from meetnote.mcp_server import create_mcp_server
from meetnote.models import (
    AddBookmarkRequest,
    BrowserRTCSignalRequest,
    ImportPathRequest,
    MeetingStatus,
    ProcessRequest,
    RenameSpeakerRequest,
    SaveNotesRequest,
    SetSTTModelRequest,
    StartRecordingRequest,
    StopRecordingRequest,
    UpdateMeetingRequest,
)
from meetnote.service import MeetNoteService

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


def create_app(service: MeetNoteService | None = None) -> FastAPI:
    svc = service or MeetNoteService(ConfigManager())
    mcp = create_mcp_server(service=svc)

    # Expose Streamable HTTP MCP endpoint at /mcp so HTTP-capable agents can connect too
    mcp_http_app = None
    try:
        mcp_http_app = mcp.streamable_http_app(streamable_http_path="/")
    except Exception as exc:
        logger.debug("MCP Streamable HTTP app not mounted: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if svc.config.detector.enabled:
            svc.detector.start_background()
        try:
            if mcp_http_app is not None and hasattr(mcp, "session_manager"):
                async with mcp.session_manager.run():
                    yield
            else:
                yield
        finally:
            await svc.detector.stop_background()

    app = FastAPI(
        title="MeetNote Local Daemon",
        version="0.2.0b3",
        lifespan=lifespan,
    )
    app.state.service = svc

    # ------------------------------------------------------------------
    # Health, Config, Discovery
    # ------------------------------------------------------------------
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        rec = svc.get_recording_status()
        return {
            "status": "ok",
            "recording": rec.is_recording,
            "paused": rec.is_paused,
            "mcp_http": mcp_http_app is not None,
        }

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return svc.get_config().model_dump(mode="json")

    @app.put("/api/config")
    async def update_config(cfg: AppConfig) -> dict[str, Any]:
        updated = svc.update_config(cfg)
        return updated.model_dump(mode="json")

    @app.get("/api/devices")
    async def list_devices() -> list[dict[str, Any]]:
        return [d.model_dump(mode="json") for d in svc.list_devices()]

    @app.get("/api/providers")
    async def list_providers() -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in svc.list_providers()]

    @app.get("/api/stt/models")
    async def list_stt_models() -> dict[str, Any]:
        return svc.list_stt_models()

    @app.put("/api/stt/model")
    async def set_stt_model(req: SetSTTModelRequest) -> dict[str, Any]:
        try:
            return svc.set_stt_model(
                req.model,
                language=req.language,
                provider=req.provider,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/doctor")
    async def doctor() -> dict[str, Any]:
        return svc.doctor()

    # ------------------------------------------------------------------
    # Deterministic Meeting Detector
    # ------------------------------------------------------------------
    @app.get("/api/detector/status")
    async def detector_status() -> dict[str, Any]:
        return svc.get_detector_status().model_dump(mode="json")

    @app.post("/api/detector/poll")
    async def detector_poll() -> dict[str, Any]:
        st = await asyncio.to_thread(svc.detector.poll_once)
        return st.model_dump(mode="json")

    @app.post("/api/detector/respond")
    async def detector_respond(payload: dict[str, str]) -> dict[str, Any]:
        action = payload.get("action", "")
        try:
            return svc.respond_to_detector_prompt(action).model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/detector/browser-signal")
    async def detector_browser_signal(req: BrowserRTCSignalRequest) -> dict[str, Any]:
        st = svc.ingest_browser_rtc_signal(
            active=req.active,
            origin=req.origin,
            provider=req.provider,
            has_audio=req.has_audio,
            has_video=req.has_video,
            ice_state=req.ice_state,
        )
        return st.model_dump(mode="json")

    # ------------------------------------------------------------------
    # Recording Controls
    # ------------------------------------------------------------------
    @app.get("/api/recording/status")
    async def recording_status() -> dict[str, Any]:
        return svc.get_recording_status().model_dump(mode="json")

    @app.post("/api/recording/start")
    async def recording_start(req: StartRecordingRequest | None = None) -> dict[str, Any]:
        try:
            return svc.start_recording(req).model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/recording/stop")
    async def recording_stop(req: StopRecordingRequest | None = None) -> dict[str, Any]:
        try:
            return svc.stop_recording(req).model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/recording/toggle")
    async def recording_toggle(
        title: str | None = None,
        auto_process: bool | None = None,
        skip_llm: bool = False,
    ) -> dict[str, Any]:
        try:
            return svc.toggle_recording(
                title=title, auto_process=auto_process, skip_llm=skip_llm
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/recording/pause")
    async def recording_pause() -> dict[str, Any]:
        try:
            return svc.pause_recording().model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/recording/resume")
    async def recording_resume() -> dict[str, Any]:
        try:
            return svc.resume_recording().model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/recording/toggle-pause")
    async def recording_toggle_pause() -> dict[str, Any]:
        try:
            return svc.toggle_pause().model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/recording/bookmark")
    async def recording_bookmark(req: AddBookmarkRequest | None = None) -> dict[str, Any]:
        try:
            bm = svc.add_bookmark(
                meeting_id=None,
                label=req.label if req else "",
                timestamp_seconds=req.timestamp_seconds if req else None,
            )
            return bm.model_dump(mode="json")
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Meetings CRUD, Import, Bookmarks, Transcripts, Notes, Processing, Export, Audio
    # ------------------------------------------------------------------
    @app.get("/api/meetings")
    async def list_meetings(
        limit: int = Query(default=50, ge=1, le=500),
        status: MeetingStatus | None = None,
    ) -> list[dict[str, Any]]:
        return [m.model_dump(mode="json") for m in svc.list_meetings(limit=limit, status=status)]

    @app.post("/api/meetings/import")
    async def import_meeting_upload(
        file: UploadFile = File(...),
        title: str | None = Form(default=None),
        track: str = Form(default="system"),
    ) -> dict[str, Any]:
        orig_name = file.filename or "imported_audio"
        suffix = Path(orig_name).suffix or ".bin"
        derived_title = (title or "").strip() or Path(orig_name).stem.replace("_", " ").replace("-", " ").strip()
        try:
            with tempfile.TemporaryDirectory(prefix="meetnote_import_") as tmp_dir:
                tmp_path = Path(tmp_dir) / f"upload{suffix}"
                with tmp_path.open("wb") as out:
                    while True:
                        chunk = await file.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                meeting = await asyncio.to_thread(
                    svc.import_audio,
                    tmp_path,
                    title=derived_title or None,
                    track=track,
                )
            return meeting.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await file.close()

    @app.post("/api/meetings/import-path")
    async def import_meeting_path(req: ImportPathRequest) -> dict[str, Any]:
        try:
            meeting = await asyncio.to_thread(
                svc.import_audio,
                Path(req.file_path),
                title=req.title,
                track=req.track,
                tags=req.tags,
            )
            return meeting.model_dump(mode="json")
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/meetings/{meeting_id}")
    async def get_meeting(meeting_id: str) -> dict[str, Any]:
        try:
            detail = svc.get_meeting_detail(meeting_id)
            out = detail.model_dump(mode="json")
            prog = svc.get_progress(meeting_id)
            out["progress"] = prog.model_dump(mode="json") if prog else None
            return out
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/meetings/{meeting_id}")
    async def update_meeting(meeting_id: str, req: UpdateMeetingRequest) -> dict[str, Any]:
        try:
            return svc.update_meeting(meeting_id, req).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/meetings/{meeting_id}")
    async def delete_meeting(meeting_id: str) -> dict[str, bool]:
        try:
            deleted = svc.delete_meeting(meeting_id)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Meeting not found: {meeting_id}")
        return {"deleted": True}

    @app.get("/api/meetings/{meeting_id}/transcript")
    async def get_transcript(
        meeting_id: str,
        start_sec: float | None = None,
        end_sec: float | None = None,
        speaker: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            segs = svc.get_transcript(
                meeting_id, start_sec=start_sec, end_sec=end_sec, speaker=speaker
            )
            return [s.model_dump(mode="json") for s in segs]
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.put("/api/meetings/{meeting_id}/notes")
    async def save_notes(meeting_id: str, req: SaveNotesRequest) -> dict[str, Any]:
        try:
            return svc.save_notes(meeting_id, req).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/meetings/{meeting_id}/speakers/rename")
    async def rename_speaker(meeting_id: str, req: RenameSpeakerRequest) -> dict[str, Any]:
        try:
            return svc.rename_speaker(meeting_id, req).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/meetings/{meeting_id}/bookmarks")
    async def add_meeting_bookmark(meeting_id: str, req: AddBookmarkRequest) -> dict[str, Any]:
        try:
            bm = svc.add_bookmark(
                meeting_id=meeting_id,
                label=req.label,
                timestamp_seconds=req.timestamp_seconds,
            )
            return bm.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.delete("/api/meetings/{meeting_id}/bookmarks/{bookmark_id}")
    async def delete_meeting_bookmark(meeting_id: str, bookmark_id: str) -> dict[str, Any]:
        try:
            meeting = svc.delete_bookmark(meeting_id, bookmark_id)
            return {"deleted": True, "meeting": meeting.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/meetings/{meeting_id}/process")
    async def process_meeting(
        meeting_id: str,
        req: ProcessRequest | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        try:
            if sync:
                detail = await svc.process_meeting(meeting_id, req)
                return detail.model_dump(mode="json")
            prog = svc.start_processing_job(meeting_id, req)
            return prog.model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/meetings/{meeting_id}/progress")
    async def get_progress(meeting_id: str) -> dict[str, Any]:
        prog = svc.get_progress(meeting_id)
        return prog.model_dump(mode="json") if prog else {"meeting_id": meeting_id, "stage": "idle", "progress": 0.0}

    @app.get("/api/meetings/{meeting_id}/export")
    async def export_meeting(meeting_id: str, fmt: str = "md") -> PlainTextResponse:
        try:
            content = svc.export_meeting(meeting_id, fmt=fmt)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        media = "application/json" if fmt == "json" else "text/plain; charset=utf-8"
        return PlainTextResponse(content, media_type=media)

    @app.get("/api/meetings/{meeting_id}/audio/{track}")
    async def stream_audio(meeting_id: str, track: str) -> FileResponse:
        try:
            path = svc.get_audio_path(meeting_id, track)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        media = "audio/ogg" if path.suffix == ".opus" else "audio/wav"
        return FileResponse(path, media_type=media, filename=path.name)

    @app.get("/api/search")
    async def search(
        q: str = Query(..., min_length=1),
        limit: int = Query(default=30, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in svc.search(q, limit=limit)]

    @app.get("/api/meetings/{meeting_id}/speaker-stats")
    async def speaker_stats(meeting_id: str) -> list[dict[str, Any]]:
        try:
            return [s.model_dump(mode="json") for s in svc.get_speaker_stats(meeting_id)]
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/meetings/{meeting_id}/context")
    async def transcript_context(
        meeting_id: str,
        timestamp_seconds: float = Query(..., ge=0.0),
        window_seconds: float = Query(default=45.0, ge=1.0, le=600.0),
    ) -> list[dict[str, Any]]:
        try:
            segs = svc.get_context_window(
                meeting_id, timestamp_seconds, window_seconds=window_seconds
            )
            return [s.model_dump(mode="json") for s in segs]
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/action-items")
    async def list_action_items(
        owner: str | None = None,
        status: str | None = "open",
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return [
            a.model_dump(mode="json")
            for a in svc.list_action_items(owner=owner, status=status, limit=limit)
        ]

    @app.patch("/api/meetings/{meeting_id}/action-items/{index}")
    async def update_action_item(
        meeting_id: str, index: int, payload: dict[str, str]
    ) -> dict[str, Any]:
        status_val = payload.get("status", "done")
        try:
            return svc.update_action_item_status(meeting_id, index, status_val).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except IndexError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/decisions")
    async def list_decisions(
        q: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return [d.model_dump(mode="json") for d in svc.list_decisions(query=q, limit=limit)]

    # ------------------------------------------------------------------
    # Live Server-Sent Events (SSE) for instant CLI <-> GUI <-> MCP sync
    # ------------------------------------------------------------------
    @app.get("/api/events")
    async def events() -> StreamingResponse:
        async def event_stream():
            gen = svc.subscribe_events()
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(gen.__anext__(), timeout=30.0)
                        yield f"event: {event['type']}\ndata: {json.dumps(event['data'])}\n\n"
                    except TimeoutError:
                        # Periodic SSE keepalive prevents idle client reconnect churn
                        yield ": keepalive\n\n"
                    except StopAsyncIteration:
                        return
            except asyncio.CancelledError:
                return
            finally:
                await gen.aclose()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Mount Streamable HTTP MCP endpoint at /mcp
    if mcp_http_app is not None:
        app.mount("/mcp", mcp_http_app)

    # Serve Web GUI static assets (revalidated so UI updates never serve stale cached JS/CSS)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def _no_stale_static_cache(request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        idx = STATIC_DIR / "index.html"
        if idx.exists():
            return HTMLResponse(
                idx.read_text(encoding="utf-8"),
                headers={"Cache-Control": "no-cache"},
            )
        return HTMLResponse("<h1>MeetNote Daemon Running</h1><p>API available at /api/health</p>")

    return app


def run_daemon(host: str | None = None, port: int | None = None) -> None:
    import uvicorn

    cfg_mgr = ConfigManager()
    cfg = cfg_mgr.ensure_exists()
    bind_host = host or cfg.server.host
    bind_port = port or cfg.server.port
    app = create_app(MeetNoteService(cfg_mgr))
    uvicorn.run(app, host=bind_host, port=bind_port, log_level="info")
