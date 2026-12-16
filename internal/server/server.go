// Package server hosts MeetNote's unified local HTTP daemon: REST API, SSE live
// event fan-out, audio range streaming, Streamable HTTP MCP, embedded Web GUI,
// and crash-proof graceful SIGTERM recording finalization.
package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"html"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/audio"
	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/mcp"
	"github.com/Aryaman-chandra/meetnote/internal/ml"
	"github.com/Aryaman-chandra/meetnote/internal/models"
	"github.com/Aryaman-chandra/meetnote/internal/server/web"
	"github.com/Aryaman-chandra/meetnote/internal/service"
	"github.com/Aryaman-chandra/meetnote/internal/storage"
)

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func writeErr(w http.ResponseWriter, code int, msg string) {
	writeJSON(w, code, map[string]string{"detail": msg})
}

func decodeBody[T any](r *http.Request) (T, error) {
	var zero T
	if r.Body == nil {
		return zero, nil
	}
	b, err := io.ReadAll(io.LimitReader(r.Body, 4*1024*1024))
	if err != nil {
		return zero, err
	}
	if len(strings.TrimSpace(string(b))) == 0 {
		return zero, nil
	}
	err = json.Unmarshal(b, &zero)
	return zero, err
}

func NewHandler(svc *service.Service, shutdownCtx context.Context) http.Handler {
	mux := http.NewServeMux()
	mcpSrv := mcp.NewServer(svc)

	// Health, Config, Models, Discovery
	mux.HandleFunc("GET /api/health", func(w http.ResponseWriter, _ *http.Request) {
		rec := svc.Recorder.Status()
		writeJSON(w, 200, map[string]any{
			"status":    "ok",
			"runtime":   "go",
			"recording": rec.IsRecording,
			"paused":    rec.IsPaused,
			"mcp_http":  true,
		})
	})

	mux.HandleFunc("GET /api/config", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.GetConfig())
	})

	mux.HandleFunc("PUT /api/config", func(w http.ResponseWriter, r *http.Request) {
		cfg, err := decodeBody[config.AppConfig](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		updated, err := svc.UpdateConfig(cfg)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, updated)
	})

	mux.HandleFunc("GET /api/devices", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, audio.ListAudioDevices())
	})

	mux.HandleFunc("GET /api/providers", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, ml.ListProviders(svc.GetConfig()))
	})

	mux.HandleFunc("GET /api/stt/models", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.ListSTTModels())
	})

	mux.HandleFunc("PUT /api/stt/model", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.SetSTTModelRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		info, err := svc.SetSTTModel(req)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, info)
	})

	mux.HandleFunc("GET /api/doctor", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.Doctor())
	})

	// Detector
	mux.HandleFunc("GET /api/detector/status", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.Detector.Status())
	})

	mux.HandleFunc("POST /api/detector/poll", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.Detector.PollOnce(time.Now()))
	})

	mux.HandleFunc("POST /api/detector/respond", func(w http.ResponseWriter, r *http.Request) {
		var p struct {
			Action string `json:"action"`
		}
		p, err := decodeBody[struct {
			Action string `json:"action"`
		}](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		st, err := svc.Detector.Respond(p.Action)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, st)
	})

	mux.HandleFunc("POST /api/detector/browser-signal", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.BrowserRTCSignalRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, svc.Detector.IngestBrowserRTCSignal(req))
	})

	// Recording Controls
	mux.HandleFunc("GET /api/recording/status", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, 200, svc.Recorder.Status())
	})

	mux.HandleFunc("POST /api/recording/start", func(w http.ResponseWriter, r *http.Request) {
		req, _ := decodeBody[models.StartRecordingRequest](r)
		st, err := svc.StartRecording(req, "manual")
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, st)
	})

	mux.HandleFunc("POST /api/recording/stop", func(w http.ResponseWriter, r *http.Request) {
		req, _ := decodeBody[models.StopRecordingRequest](r)
		m, err := svc.StopRecording(req, "manual")
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, m)
	})

	mux.HandleFunc("POST /api/recording/toggle", func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		var titlePtr *string
		if t := q.Get("title"); t != "" {
			titlePtr = &t
		}
		var autoPtr *bool
		if a := q.Get("auto_process"); a != "" {
			v := a == "true" || a == "1"
			autoPtr = &v
		}
		skipLLM := q.Get("skip_llm") == "true" || q.Get("skip_llm") == "1"
		skipMic := q.Get("skip_mic") == "true" || q.Get("skip_mic") == "1"
		res, err := svc.ToggleRecording(titlePtr, autoPtr, skipLLM, skipMic)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, res)
	})

	mux.HandleFunc("POST /api/recording/pause", func(w http.ResponseWriter, _ *http.Request) {
		st, err := svc.PauseRecording()
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, st)
	})

	mux.HandleFunc("POST /api/recording/resume", func(w http.ResponseWriter, _ *http.Request) {
		st, err := svc.ResumeRecording()
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, st)
	})

	mux.HandleFunc("POST /api/recording/toggle-pause", func(w http.ResponseWriter, _ *http.Request) {
		st, err := svc.TogglePause()
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, st)
	})

	mux.HandleFunc("POST /api/recording/bookmark", func(w http.ResponseWriter, r *http.Request) {
		req, _ := decodeBody[models.AddBookmarkRequest](r)
		bm, err := svc.AddBookmark(nil, req.Label, req.TimestampSeconds)
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		writeJSON(w, 200, bm)
	})

	// Meetings CRUD, Import, Bookmarks, Notes, Speakers, Processing, Export, Audio
	mux.HandleFunc("GET /api/meetings", func(w http.ResponseWriter, r *http.Request) {
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		if limit <= 0 {
			limit = 50
		}
		var stPtr *models.MeetingStatus
		if st := r.URL.Query().Get("status"); st != "" {
			v := models.MeetingStatus(st)
			stPtr = &v
		}
		list, err := svc.Store.ListMeetings(limit, stPtr)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, list)
	})

	mux.HandleFunc("POST /api/meetings/import", func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseMultipartForm(512 << 20); err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		f, hdr, err := r.FormFile("file")
		if err != nil {
			writeErr(w, 400, "missing file field")
			return
		}
		defer f.Close()
		tmpDir, err := os.MkdirTemp("", "meetnote_import_*")
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		defer os.RemoveAll(tmpDir)
		ext := filepath.Ext(hdr.Filename)
		if ext == "" {
			ext = ".bin"
		}
		tmpFile := filepath.Join(tmpDir, "upload"+ext)
		out, err := os.Create(tmpFile)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		_, _ = io.Copy(out, f)
		_ = out.Close()
		title := strings.TrimSpace(r.FormValue("title"))
		if title == "" {
			title = strings.TrimSpace(strings.ReplaceAll(strings.ReplaceAll(strings.TrimSuffix(hdr.Filename, ext), "_", " "), "-", " "))
		}
		track := r.FormValue("track")
		m, err := svc.ImportAudio(tmpFile, &title, track, nil)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, m)
	})

	mux.HandleFunc("POST /api/meetings/import-path", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.ImportPathRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		m, err := svc.ImportAudio(req.FilePath, req.Title, req.Track, req.Tags)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, m)
	})

	mux.HandleFunc("GET /api/meetings/{id}", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		detail, err := svc.Store.GetDetail(id)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		if detail == nil {
			writeErr(w, 404, "meeting not found")
			return
		}
		detail.Progress = svc.GetProgress(id)
		writeJSON(w, 200, detail)
	})

	mux.HandleFunc("PATCH /api/meetings/{id}", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.UpdateMeetingRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		m, err := svc.UpdateMeeting(r.PathValue("id"), req)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, m)
	})

	mux.HandleFunc("DELETE /api/meetings/{id}", func(w http.ResponseWriter, r *http.Request) {
		deleted, err := svc.DeleteMeeting(r.PathValue("id"), true)
		if err != nil {
			writeErr(w, 409, err.Error())
			return
		}
		if !deleted {
			writeErr(w, 404, "meeting not found")
			return
		}
		writeJSON(w, 200, map[string]any{"deleted": true, "meeting_id": r.PathValue("id")})
	})

	mux.HandleFunc("GET /api/meetings/{id}/transcript", func(w http.ResponseWriter, r *http.Request) {
		segs, err := svc.Store.GetTranscript(r.PathValue("id"))
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, segs)
	})

	mux.HandleFunc("PUT /api/meetings/{id}/notes", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.SaveNotesRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		notes, err := svc.SaveNotes(r.PathValue("id"), req)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, notes)
	})

	mux.HandleFunc("POST /api/meetings/{id}/speakers/rename", func(w http.ResponseWriter, r *http.Request) {
		req, err := decodeBody[models.RenameSpeakerRequest](r)
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		detail, err := svc.RenameSpeaker(r.PathValue("id"), req)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, detail)
	})

	mux.HandleFunc("GET /api/meetings/{id}/speakers/stats", func(w http.ResponseWriter, r *http.Request) {
		stats, err := svc.GetSpeakerStats(r.PathValue("id"))
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, stats)
	})

	// Cross-Meeting Speaker Voiceprints
	mux.HandleFunc("GET /api/voiceprints", func(w http.ResponseWriter, _ *http.Request) {
		vps, err := svc.Store.ListVoiceprints()
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, vps)
	})

	mux.HandleFunc("DELETE /api/voiceprints/{name}", func(w http.ResponseWriter, r *http.Request) {
		deleted, err := svc.DeleteVoiceprint(r.PathValue("name"))
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		if !deleted {
			writeErr(w, 404, "voiceprint not found")
			return
		}
		writeJSON(w, 200, map[string]any{"deleted": true, "name": r.PathValue("name")})
	})

	mux.HandleFunc("POST /api/meetings/{id}/voiceprints/match", func(w http.ResponseWriter, r *http.Request) {
		detail, matches, err := svc.MatchMeetingVoiceprints(r.PathValue("id"))
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, map[string]any{"detail": detail, "matches": matches})
	})

	mux.HandleFunc("POST /api/meetings/{id}/bookmarks", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		req, _ := decodeBody[models.AddBookmarkRequest](r)
		bm, err := svc.AddBookmark(&id, req.Label, req.TimestampSeconds)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, bm)
	})

	mux.HandleFunc("DELETE /api/meetings/{id}/bookmarks/{bmId}", func(w http.ResponseWriter, r *http.Request) {
		m, err := svc.DeleteBookmark(r.PathValue("id"), r.PathValue("bmId"))
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, map[string]any{"deleted": true, "meeting": m})
	})

	mux.HandleFunc("POST /api/meetings/{id}/process", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		req, _ := decodeBody[models.ProcessRequest](r)
		if r.URL.Query().Get("sync") == "true" {
			detail, err := svc.ProcessMeeting(r.Context(), id, req)
			if errors.Is(err, storage.ErrNotFound) {
				writeErr(w, 404, err.Error())
				return
			}
			if err != nil {
				writeErr(w, 500, err.Error())
				return
			}
			writeJSON(w, 200, detail)
			return
		}
		prog, err := svc.StartProcessingJob(id, req)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, prog)
	})

	mux.HandleFunc("POST /api/meetings/{id}/process/cancel", func(w http.ResponseWriter, r *http.Request) {
		prog, err := svc.CancelProcessing(r.PathValue("id"))
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, prog)
	})

	mux.HandleFunc("PATCH /api/meetings/{id}/action-items/{index}", func(w http.ResponseWriter, r *http.Request) {
		idx, err := strconv.Atoi(r.PathValue("index"))
		if err != nil {
			writeErr(w, 400, "invalid index")
			return
		}
		body, _ := decodeBody[struct {
			Status string `json:"status"`
		}](r)
		if body.Status == "" {
			body.Status = "done"
		}
		item, err := svc.UpdateActionItemStatus(r.PathValue("id"), idx, body.Status)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 400, err.Error())
			return
		}
		writeJSON(w, 200, item)
	})

	mux.HandleFunc("GET /api/meetings/{id}/export", func(w http.ResponseWriter, r *http.Request) {
		fmtName := r.URL.Query().Get("fmt")
		if fmtName == "" {
			fmtName = "md"
		}
		out, err := svc.ExportMeeting(r.PathValue("id"), fmtName)
		if errors.Is(err, storage.ErrNotFound) {
			writeErr(w, 404, err.Error())
			return
		}
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		if fmtName == "json" {
			w.Header().Set("Content-Type", "application/json")
		} else {
			w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		}
		_, _ = io.WriteString(w, out)
	})

	mux.HandleFunc("GET /api/meetings/{id}/export-html", func(w http.ResponseWriter, r *http.Request) {
		detail, err := svc.Store.GetDetail(r.PathValue("id"))
		if err != nil || detail == nil {
			writeErr(w, 404, "meeting not found")
			return
		}
		md, _ := svc.ExportMeeting(detail.Meeting.ID, "md")
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = fmt.Fprintf(w, "<!doctype html><html><head><meta charset='utf-8'><title>%s</title><style>body{max-width:860px;margin:2rem auto;font-family:system-ui,sans-serif;line-height:1.6;padding:0 1rem;background:#0f172a;color:#e2e8f0}pre{white-space:pre-wrap;background:#1e293b;padding:1.25rem;border-radius:10px}</style></head><body><h1>%s</h1><pre>%s</pre></body></html>",
			html.EscapeString(detail.Meeting.Title), html.EscapeString(detail.Meeting.Title), html.EscapeString(md))
	})

	mux.HandleFunc("GET /api/meetings/{id}/export-bundle", func(w http.ResponseWriter, _ *http.Request) {
		writeErr(w, 501, "Bundle ZIP export is not yet ported to Go; use Export MD, SRT, or HTML.")
	})

	mux.HandleFunc("POST /api/meetings/{id}/publish", func(w http.ResponseWriter, _ *http.Request) {
		writeErr(w, 501, "Hub publish is not yet ported to Go.")
	})

	mux.HandleFunc("GET /api/meetings/{id}/audio/{track}", func(w http.ResponseWriter, r *http.Request) {
		p, err := svc.GetAudioPath(r.PathValue("id"), r.PathValue("track"))
		if err != nil {
			writeErr(w, 404, err.Error())
			return
		}
		http.ServeFile(w, r, p)
	})

	// Search, Cross-Meeting Action Items & Decisions
	mux.HandleFunc("GET /api/search", func(w http.ResponseWriter, r *http.Request) {
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		hits, err := svc.Store.Search(r.URL.Query().Get("q"), limit)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, hits)
	})

	mux.HandleFunc("GET /api/action-items", func(w http.ResponseWriter, r *http.Request) {
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		items, err := svc.ListActionItems(r.URL.Query().Get("owner"), r.URL.Query().Get("status"), limit)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, items)
	})

	mux.HandleFunc("GET /api/decisions", func(w http.ResponseWriter, r *http.Request) {
		limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
		decs, err := svc.ListDecisions(r.URL.Query().Get("q"), limit)
		if err != nil {
			writeErr(w, 500, err.Error())
			return
		}
		writeJSON(w, 200, decs)
	})

	// Live SSE Event Stream (exits instantaneously on shutdownCtx cancel -> zero 90s systemd hangs!)
	mux.HandleFunc("GET /api/events", func(w http.ResponseWriter, r *http.Request) {
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "streaming unsupported", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("Connection", "keep-alive")
		w.Header().Set("X-Accel-Buffering", "no")

		ch, unsub := svc.Subscribe()
		defer unsub()

		ticker := time.NewTicker(25 * time.Second)
		defer ticker.Stop()

		for {
			select {
			case <-r.Context().Done():
				return
			case <-shutdownCtx.Done():
				return
			case ev := <-ch:
				b, _ := json.Marshal(ev.Data)
				_, _ = fmt.Fprintf(w, "event: %s\ndata: %s\n\n", ev.Type, string(b))
				flusher.Flush()
			case <-ticker.C:
				_, _ = io.WriteString(w, ": keepalive\n\n")
				flusher.Flush()
			}
		}
	})

	// Streamable HTTP MCP Endpoint
	mux.Handle("/mcp", mcpSrv)
	mux.Handle("/mcp/", mcpSrv)

	// Embedded Web GUI (no external static files needed!)
	staticSub, _ := fs.Sub(web.Assets, "static")
	fileServer := http.FileServer(http.FS(staticSub))
	mux.HandleFunc("GET /static/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		http.StripPrefix("/static/", fileServer).ServeHTTP(w, r)
	})
	mux.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-cache")
		data, err := fs.ReadFile(staticSub, "index.html")
		if err != nil {
			_, _ = io.WriteString(w, "<h1>MeetNote Go Daemon Running</h1>")
			return
		}
		_, _ = w.Write(data)
	})

	return mux
}

func RunDaemon(host string, port int) error {
	cfgMgr := config.NewManager("")
	cfg, err := cfgMgr.EnsureExists()
	if err != nil {
		return err
	}
	if host == "" {
		host = cfg.Server.Host
	}
	if port == 0 {
		port = cfg.Server.Port
	}

	svc, err := service.New(cfgMgr)
	if err != nil {
		return err
	}
	defer svc.Close()

	// Crash recovery on boot: salvage any interrupted recordings!
	svc.RecoverInterruptedRecordings()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	if cfg.Detector.Enabled {
		svc.Detector.StartBackground(ctx)
	}

	addr := fmt.Sprintf("%s:%d", host, port)
	srv := &http.Server{
		Addr:              addr,
		Handler:           NewHandler(svc, ctx),
		ReadHeaderTimeout: 10 * time.Second,
	}

	errCh := make(chan error, 1)
	go func() {
		log.Printf("MeetNote Go daemon listening on http://%s (MCP HTTP at /mcp)", addr)
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
		close(errCh)
	}()

	select {
	case err := <-errCh:
		return err
	case <-ctx.Done():
		log.Printf("MeetNote daemon shutting down cleanly...")
		// Never drop an active recording on restart / SIGTERM!
		if svc.Recorder.Status().IsRecording {
			log.Printf("Active recording detected during shutdown — finalizing and saving...")
			autoFalse := false
			if _, err := svc.StopRecording(models.StopRecordingRequest{AutoProcess: &autoFalse}, "shutdown"); err != nil {
				log.Printf("Warning: error finalizing recording on shutdown: %v", err)
			}
		}
		svc.Detector.StopBackground()
		shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		return srv.Shutdown(shutCtx)
	}
}
