// Package cli implements MeetNote's sub-5ms native CLI client and daemon launcher.
package cli

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/audio"
	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/desktop"
	"github.com/Aryaman-chandra/meetnote/internal/detector"
	"github.com/Aryaman-chandra/meetnote/internal/mcp"
	"github.com/Aryaman-chandra/meetnote/internal/ml"
	"github.com/Aryaman-chandra/meetnote/internal/models"
	"github.com/Aryaman-chandra/meetnote/internal/server"
	"github.com/Aryaman-chandra/meetnote/internal/service"
)

var Version = "0.3.0-beta.1"

type daemonClient struct {
	baseURL string
	http    *http.Client
}

func newDaemonClient(cfg config.AppConfig) *daemonClient {
	return &daemonClient{
		baseURL: fmt.Sprintf("http://%s:%d", cfg.Server.Host, cfg.Server.Port),
		http:    &http.Client{Timeout: 10 * time.Second},
	}
}

func (c *daemonClient) alive() bool {
	hc := &http.Client{Timeout: 350 * time.Millisecond}
	resp, err := hc.Get(c.baseURL + "/api/health")
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == 200
}

func (c *daemonClient) do(method, path string, payload any, out any) error {
	var body io.Reader
	if payload != nil {
		b, err := json.Marshal(payload)
		if err != nil {
			return err
		}
		body = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, c.baseURL+path, body)
	if err != nil {
		return err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 8*1024*1024))
	if resp.StatusCode >= 400 {
		var errObj struct {
			Detail string `json:"detail"`
		}
		if json.Unmarshal(raw, &errObj) == nil && errObj.Detail != "" {
			return fmt.Errorf("%s", errObj.Detail)
		}
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	if out != nil && len(raw) > 0 {
		return json.Unmarshal(raw, out)
	}
	return nil
}

func (c *daemonClient) ensureRunning() error {
	if c.alive() {
		return nil
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	cmd := exec.Command(exe, "daemon")
	cmd.Stdin = nil
	cmd.Stdout = nil
	cmd.Stderr = nil
	setDetached(cmd)
	if err := cmd.Start(); err != nil {
		return fmt.Errorf("failed to spawn daemon: %w", err)
	}
	_ = cmd.Process.Release()
	deadline := time.Now().Add(4 * time.Second)
	for time.Now().Before(deadline) {
		if c.alive() {
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return fmt.Errorf("daemon did not become healthy at %s", c.baseURL)
}

func openBrowser(u string) {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "darwin":
		cmd = exec.Command("open", u)
	case "windows":
		cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", u)
	default:
		cmd = exec.Command("xdg-open", u)
	}
	_ = cmd.Start()
}

func fmtDur(sec float64) string {
	s := int(sec + 0.5)
	if s < 0 {
		s = 0
	}
	h := s / 3600
	m := (s % 3600) / 60
	r := s % 60
	if h > 0 {
		return fmt.Sprintf("%02d:%02d:%02d", h, m, r)
	}
	return fmt.Sprintf("%02d:%02d", m, r)
}

func derefStr(p *string, def string) string {
	if p == nil || *p == "" {
		return def
	}
	return *p
}

func printJSON(v any) {
	b, _ := json.MarshalIndent(v, "", "  ")
	fmt.Println(string(b))
}

func usage() {
	fmt.Printf(`MeetNote (%s) — Local Dual-Track Meeting Recorder, Transcriber & MCP Server

Usage:
  meetnote <command> [options]

Daemon & UI:
  daemon [--host H] [--port P]     Run local HTTP daemon, detector, Web GUI & HTTP MCP
  tray                             Run native system tray & global hotkeys (Windows)
  hotkey                           Run global hotkey listener (Windows)
  mcp                              Run two-way MCP server over stdio (syncs with live daemon)
  ui                               Open Web GUI in browser (auto-starts daemon if needed)

Recording & Keybindings:
  start [--title T] [--no-mic]     Start recording (--no-mic for YouTube/media speaker-only)
  stop [--auto-process]            Stop and save active recording
  toggle [--title T] [--no-mic]    Toggle recording on/off (ideal for OS hotkey)
  pause | resume | toggle-pause    Pause / resume active recording
  mark [label...]                  Bookmark current timestamp in active meeting
  status [--waybar] [--json]       Show recording & meeting detector status

Meetings & Processing:
  list [--limit N] [--status S]    List recorded meetings
  show <id> [--transcript|--notes] Display meeting details, notes, or verbatim transcript
  process <id> [flags]             Transcribe / diarize / summarize a meeting
  cancel <id>                      Cancel an actively running transcription/processing job
  import <file> [--title T]        Import external audio/video file
  rename-speaker <id> <old> <new>  Rename a speaker label (auto-saves voiceprint)
  voices [delete <name>|match <id>] List, delete, or apply saved speaker voiceprints
  search <query...>                Full-text FTS5 search across all meetings
  actions [--owner O] [--all]      List action items across all meetings
  decisions [query...]             List decisions across all meetings
  delete <id>                      Delete a meeting and its audio files

Models, Detector & System:
  model [name] [--lang L]          Show or switch active STT model & language
  detect [--watch] [--json]        Inspect deterministic + PipeWire meeting detection
  devices                          List microphones and system audio monitors
  providers                        Show configured STT / diarization / LLM providers
  doctor                           Check audio, ffmpeg, Python ML worker, and DB health
  config [--init]                  Print config path & contents (or initialize defaults)
  version                          Print MeetNote version
`, Version)
}

func Run(args []string) int {
	if len(args) == 0 || args[0] == "-h" || args[0] == "--help" || args[0] == "help" {
		usage()
		return 0
	}
	cmd := args[0]
	rest := args[1:]

	if cmd == "version" || cmd == "--version" || cmd == "-v" {
		fmt.Printf("meetnote %s (%s/%s)\n", Version, runtime.GOOS, runtime.GOARCH)
		return 0
	}

	cfgMgr := config.NewManager("")
	cfg := cfgMgr.Load()
	dc := newDaemonClient(cfg)

	switch cmd {
	case "daemon":
		fs := flag.NewFlagSet("daemon", flag.ContinueOnError)
		host := fs.String("host", "", "Bind host")
		port := fs.Int("port", 0, "Bind port")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if err := server.RunDaemon(*host, *port); err != nil {
			fmt.Fprintf(os.Stderr, "daemon error: %v\n", err)
			return 1
		}
		return 0

	case "mcp":
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "mcp init error: %v\n", err)
			return 1
		}
		defer svc.Close()
		srv := mcp.NewStdioServer(svc, dc.baseURL)
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
		defer stop()
		if err := srv.RunStdio(ctx); err != nil {
			fmt.Fprintf(os.Stderr, "mcp stdio error: %v\n", err)
			return 1
		}
		return 0

	case "tray", "hotkey":
		if err := dc.ensureRunning(); err != nil {
			fmt.Fprintf(os.Stderr, "error starting daemon: %v\n", err)
			return 1
		}
		cb := desktop.TrayCallbacks{
			OnOpenUI: func() { openBrowser(dc.baseURL) },
			OnToggleRecording: func(skipMic bool) {
				path := "/api/recording/toggle"
				if skipMic {
					path += "?skip_mic=true"
				}
				_ = dc.do("POST", path, nil, nil)
			},
			OnTogglePause: func() {
				_ = dc.do("POST", "/api/recording/toggle-pause", nil, nil)
			},
			OnBookmark: func() {
				_ = dc.do("POST", "/api/recording/bookmark", map[string]any{"label": ""}, nil)
			},
			HotkeyToggle:      cfg.Hotkey.ToggleRecording,
			HotkeyOpenUI:      cfg.Hotkey.OpenUI,
			HotkeyBookmark:    cfg.Hotkey.Bookmark,
			HotkeyTogglePause: cfg.Hotkey.TogglePause,
		}
		if err := desktop.RunTray(cb, cmd == "tray"); err != nil {
			fmt.Fprintf(os.Stderr, "%v\n", err)
			return 1
		}
		return 0

	case "ui":
		if err := dc.ensureRunning(); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Opening %s\n", dc.baseURL)
		openBrowser(dc.baseURL)
		return 0

	case "start":
		fs := flag.NewFlagSet("start", flag.ContinueOnError)
		title := fs.String("title", "", "Optional meeting title")
		noMic := fs.Bool("no-mic", false, "Record speaker/media audio only (skip microphone)")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if err := dc.ensureRunning(); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		payload := map[string]any{"skip_mic": *noMic}
		if *title != "" {
			payload["title"] = *title
		}
		var st models.RecordingStatus
		if err := dc.do("POST", "/api/recording/start", payload, &st); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Recording started: %s (%s)\n", derefStr(st.Title, ""), derefStr(st.MeetingID, ""))
		return 0

	case "stop":
		fs := flag.NewFlagSet("stop", flag.ContinueOnError)
		autoProc := fs.Bool("auto-process", false, "Auto-process after stopping")
		skipLLM := fs.Bool("skip-llm", false, "Skip LLM notes during auto-process")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if !dc.alive() {
			fmt.Fprintln(os.Stderr, "MeetNote daemon is not running (no active recording).")
			return 1
		}
		var m models.Meeting
		if err := dc.do("POST", "/api/recording/stop", map[string]any{
			"auto_process": *autoProc,
			"skip_llm":     *skipLLM,
		}, &m); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Recording saved: %s (ID: %s, Duration: %s)\n", m.Title, m.ID, fmtDur(m.DurationSeconds))
		return 0

	case "toggle":
		fs := flag.NewFlagSet("toggle", flag.ContinueOnError)
		title := fs.String("title", "", "Optional meeting title")
		autoProc := fs.Bool("auto-process", false, "Auto-process on stop")
		skipLLM := fs.Bool("skip-llm", false, "Skip LLM on stop")
		noMic := fs.Bool("no-mic", false, "Record speaker/media audio only when starting")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if err := dc.ensureRunning(); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		q := url.Values{}
		if *title != "" {
			q.Set("title", *title)
		}
		if *autoProc {
			q.Set("auto_process", "true")
		}
		if *skipLLM {
			q.Set("skip_llm", "true")
		}
		if *noMic {
			q.Set("skip_mic", "true")
		}
		path := "/api/recording/toggle"
		if enc := q.Encode(); enc != "" {
			path += "?" + enc
		}
		var res map[string]any
		if err := dc.do("POST", path, nil, &res); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		action, _ := res["action"].(string)
		fmt.Printf("MeetNote: %s\n", action)
		return 0

	case "pause", "resume", "toggle-pause":
		if !dc.alive() {
			fmt.Fprintln(os.Stderr, "MeetNote daemon is not running.")
			return 1
		}
		var st models.RecordingStatus
		if err := dc.do("POST", "/api/recording/"+cmd, nil, &st); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		state := "recording"
		if st.IsPaused {
			state = "paused"
		}
		fmt.Printf("Recording %s (%s, %s)\n", state, derefStr(st.Title, ""), fmtDur(st.ElapsedSeconds))
		return 0

	case "mark":
		fs := flag.NewFlagSet("mark", flag.ContinueOnError)
		mid := fs.String("meeting", "", "Meeting ID (defaults to active recording)")
		ts := fs.Float64("time", -1, "Timestamp in seconds")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		label := strings.TrimSpace(strings.Join(fs.Args(), " "))
		payload := map[string]any{"label": label}
		if *ts >= 0 {
			payload["timestamp_seconds"] = *ts
		}
		if dc.alive() {
			path := "/api/recording/bookmark"
			if *mid != "" {
				path = "/api/meetings/" + url.PathEscape(*mid) + "/bookmarks"
			}
			var bm models.Bookmark
			if err := dc.do("POST", path, payload, &bm); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			fmt.Printf("Bookmarked [%s] %s\n", fmtDur(bm.TimestampSeconds), bm.Label)
			return 0
		}
		if *mid == "" {
			fmt.Fprintln(os.Stderr, "Daemon not running; pass --meeting <id> to bookmark a saved meeting.")
			return 1
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		var tsPtr *float64
		if *ts >= 0 {
			tsPtr = ts
		}
		bm, err := svc.AddBookmark(mid, label, tsPtr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Bookmarked [%s] %s\n", fmtDur(bm.TimestampSeconds), bm.Label)
		return 0

	case "status":
		fs := flag.NewFlagSet("status", flag.ContinueOnError)
		waybar := fs.Bool("waybar", false, "Output Waybar JSON")
		asJSON := fs.Bool("json", false, "Output raw JSON")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		var rec models.RecordingStatus
		var det detector.DetectorStatus
		daemonUp := dc.alive()
		if daemonUp {
			_ = dc.do("GET", "/api/recording/status", nil, &rec)
			_ = dc.do("GET", "/api/detector/status", nil, &det)
		}
		if *waybar {
			text, cls, tooltip := "", "idle", "MeetNote idle"
			if rec.IsRecording && rec.IsPaused {
				text = fmt.Sprintf("⏸ %s", fmtDur(rec.ElapsedSeconds))
				cls = "paused"
				tooltip = fmt.Sprintf("Paused: %s (%s)", derefStr(rec.Title, "Meeting"), fmtDur(rec.ElapsedSeconds))
			} else if rec.IsRecording {
				text = fmt.Sprintf("● REC %s", fmtDur(rec.ElapsedSeconds))
				cls = "recording"
				tooltip = fmt.Sprintf("Recording: %s (%s)", derefStr(rec.Title, "Meeting"), fmtDur(rec.ElapsedSeconds))
			} else if det.State == detector.StateInMeeting {
				plat := derefStr(det.Provider, "Meeting")
				text = fmt.Sprintf("📞 %s", plat)
				cls = "in-meeting"
				tooltip = fmt.Sprintf("Detected %s (%.0f%%) — click to record", plat, det.Confidence*100)
			}
			b, _ := json.Marshal(map[string]any{"text": text, "class": cls, "tooltip": tooltip})
			fmt.Println(string(b))
			return 0
		}
		if *asJSON {
			printJSON(map[string]any{"daemon": daemonUp, "recording": rec, "detector": det})
			return 0
		}
		if !daemonUp {
			fmt.Println("Daemon: offline")
			return 0
		}
		if rec.IsRecording {
			state := "RECORDING"
			if rec.IsPaused {
				state = "PAUSED"
			}
			fmt.Printf("Status: %s — %s (%s, ID: %s)\n", state, derefStr(rec.Title, ""), fmtDur(rec.ElapsedSeconds), derefStr(rec.MeetingID, ""))
		} else {
			fmt.Println("Status: IDLE (daemon online)")
		}
		if det.Enabled {
			fmt.Printf("Detector: %s (confidence=%.2f, provider=%s)\n", det.State, det.Confidence, derefStr(det.Provider, "-"))
		}
		return 0

	case "list":
		fs := flag.NewFlagSet("list", flag.ContinueOnError)
		limit := fs.Int("limit", 25, "Max meetings")
		status := fs.String("status", "", "Filter by status")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		var list []models.Meeting
		if dc.alive() {
			q := fmt.Sprintf("/api/meetings?limit=%d", *limit)
			if *status != "" {
				q += "&status=" + url.QueryEscape(*status)
			}
			if err := dc.do("GET", q, nil, &list); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		} else {
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			var stPtr *models.MeetingStatus
			if *status != "" {
				v := models.MeetingStatus(*status)
				stPtr = &v
			}
			list, err = svc.Store.ListMeetings(*limit, stPtr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		}
		if len(list) == 0 {
			fmt.Println("No meetings recorded yet.")
			return 0
		}
		for _, m := range list {
			fmt.Printf("%-12s %-11s %8s  %s  (%s)\n", m.ID, m.Status, fmtDur(m.DurationSeconds), m.Title, m.CreatedAt.Local().Format("2006-01-02 15:04"))
		}
		return 0

	case "show":
		fs := flag.NewFlagSet("show", flag.ContinueOnError)
		showTr := fs.Bool("transcript", false, "Show verbatim transcript")
		showNotes := fs.Bool("notes", false, "Show structured notes")
		asJSON := fs.Bool("json", false, "Raw JSON output")
		if err := fs.Parse(rest); err != nil || fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote show <meeting_id> [--transcript|--notes|--json]")
			return 2
		}
		mid := fs.Arg(0)
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		detail, err := svc.Store.GetDetail(mid)
		if err != nil || detail == nil {
			fmt.Fprintf(os.Stderr, "meeting not found: %s\n", mid)
			return 1
		}
		if *asJSON {
			printJSON(detail)
			return 0
		}
		if *showTr {
			fmt.Println(ml.FormatTranscriptForLLM(detail.Transcript))
			return 0
		}
		if *showNotes {
			out, _ := svc.ExportMeeting(mid, "notes_md")
			fmt.Println(out)
			return 0
		}
		out, _ := svc.ExportMeeting(mid, "md")
		fmt.Println(out)
		return 0

	case "process":
		fs := flag.NewFlagSet("process", flag.ContinueOnError)
		skipLLM := fs.Bool("skip-llm", false, "Transcribe only (skip LLM)")
		skipSTT := fs.Bool("skip-stt", false, "Skip STT (re-run LLM only)")
		noMic := fs.Bool("no-mic", false, "Skip microphone track (process speaker/media audio only)")
		sttProv := fs.String("stt-provider", "", "STT provider override")
		sttMod := fs.String("stt-model", "", "STT model override")
		lang := fs.String("language", "", "Language override (auto, en, hi, hinglish)")
		diar := fs.String("diarization", "", "Diarization provider override")
		llmProv := fs.String("llm", "", "LLM provider override")
		syncMode := fs.Bool("sync", false, "Wait until processing completes")
		if err := fs.Parse(rest); err != nil || fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote process <meeting_id> [--skip-llm] [--no-mic] [--stt-model M] [--language L] [--sync]")
			return 2
		}
		mid := fs.Arg(0)
		req := models.ProcessRequest{SkipLLM: *skipLLM, SkipSTT: *skipSTT, SkipMic: *noMic}
		if *sttProv != "" {
			req.STTProvider = sttProv
		}
		if *sttMod != "" {
			req.STTModel = sttMod
		}
		if *lang != "" {
			req.Language = lang
		}
		if *diar != "" {
			req.DiarizationProvider = diar
		}
		if *llmProv != "" {
			req.LLMProvider = llmProv
		}
		if dc.alive() {
			path := "/api/meetings/" + url.PathEscape(mid) + "/process"
			if *syncMode {
				path += "?sync=true"
				dc.http.Timeout = 0
			}
			var out map[string]any
			if err := dc.do("POST", path, req, &out); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			printJSON(out)
			return 0
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
		defer stop()
		detail, err := svc.ProcessMeeting(ctx, mid, req)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Processed %s: %d segments (status=%s)\n", detail.Meeting.ID, len(detail.Transcript), detail.Meeting.Status)
		return 0

	case "cancel":
		if len(rest) < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote cancel <meeting_id>")
			return 2
		}
		mid := rest[0]
		if !dc.alive() {
			fmt.Fprintln(os.Stderr, "MeetNote daemon is not running.")
			return 1
		}
		var prog models.ProcessingProgress
		if err := dc.do("POST", "/api/meetings/"+url.PathEscape(mid)+"/process/cancel", nil, &prog); err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Cancel requested for %s: %s\n", mid, prog.Message)
		return 0

	case "import":
		fs := flag.NewFlagSet("import", flag.ContinueOnError)
		title := fs.String("title", "", "Optional title")
		track := fs.String("track", "speaker", "Track (speaker or mic)")
		if err := fs.Parse(rest); err != nil || fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote import <file_path> [--title T] [--track speaker|mic]")
			return 2
		}
		absPath, _ := filepath.Abs(fs.Arg(0))
		if dc.alive() {
			payload := map[string]any{"file_path": absPath, "track": *track}
			if *title != "" {
				payload["title"] = *title
			}
			var m models.Meeting
			if err := dc.do("POST", "/api/meetings/import-path", payload, &m); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			fmt.Printf("Imported: %s (ID: %s, Duration: %s)\n", m.Title, m.ID, fmtDur(m.DurationSeconds))
			return 0
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		var tPtr *string
		if *title != "" {
			tPtr = title
		}
		m, err := svc.ImportAudio(absPath, tPtr, *track, nil)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		fmt.Printf("Imported: %s (ID: %s, Duration: %s)\n", m.Title, m.ID, fmtDur(m.DurationSeconds))
		return 0

	case "rename-speaker":
		if len(rest) < 3 {
			fmt.Fprintln(os.Stderr, "usage: meetnote rename-speaker <meeting_id> <old_label> <new_label>")
			return 2
		}
		mid, oldL, newL := rest[0], rest[1], rest[2]
		if dc.alive() {
			if err := dc.do("POST", "/api/meetings/"+url.PathEscape(mid)+"/speakers/rename", map[string]string{
				"old_label": oldL, "new_label": newL,
			}, nil); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		} else {
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			if _, err := svc.RenameSpeaker(mid, models.RenameSpeakerRequest{OldLabel: oldL, NewLabel: newL}); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		}
		fmt.Printf("Renamed '%s' -> '%s' in meeting %s\n", oldL, newL, mid)
		return 0

	case "voices":
		if len(rest) >= 2 && rest[0] == "delete" {
			name := strings.Join(rest[1:], " ")
			if dc.alive() {
				if err := dc.do("DELETE", "/api/voiceprints/"+url.PathEscape(name), nil, nil); err != nil {
					fmt.Fprintf(os.Stderr, "error: %v\n", err)
					return 1
				}
			} else {
				svc, err := service.New(cfgMgr)
				if err != nil {
					fmt.Fprintf(os.Stderr, "error: %v\n", err)
					return 1
				}
				defer svc.Close()
				ok, err := svc.DeleteVoiceprint(name)
				if err != nil || !ok {
					fmt.Fprintf(os.Stderr, "voiceprint not found: %s\n", name)
					return 1
				}
			}
			fmt.Printf("Deleted voiceprint: %s\n", name)
			return 0
		}
		if len(rest) >= 2 && rest[0] == "match" {
			mid := rest[1]
			if dc.alive() {
				var out map[string]any
				if err := dc.do("POST", "/api/meetings/"+url.PathEscape(mid)+"/voiceprints/match", nil, &out); err != nil {
					fmt.Fprintf(os.Stderr, "error: %v\n", err)
					return 1
				}
				printJSON(out["matches"])
				return 0
			}
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			_, matches, err := svc.MatchMeetingVoiceprints(mid)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			printJSON(matches)
			return 0
		}
		var vps []models.Voiceprint
		if dc.alive() {
			if err := dc.do("GET", "/api/voiceprints", nil, &vps); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		} else {
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			vps, err = svc.Store.ListVoiceprints()
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		}
		if len(vps) == 0 {
			fmt.Println("No saved speaker voiceprints yet. Rename a remote speaker (e.g. Speaker 1 -> Monty) to enroll their voice.")
			return 0
		}
		for _, vp := range vps {
			fmt.Printf("%-20s %6.1fs  (%d samples)  [%s]  updated %s\n",
				vp.Name, vp.SampleSeconds, vp.SampleCount, vp.Backend, vp.UpdatedAt.Local().Format("2006-01-02 15:04"))
		}
		return 0

	case "search":
		fs := flag.NewFlagSet("search", flag.ContinueOnError)
		limit := fs.Int("limit", 25, "Max hits")
		if err := fs.Parse(rest); err != nil || fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote search <query...> [--limit N]")
			return 2
		}
		q := strings.Join(fs.Args(), " ")
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		hits, err := svc.Store.Search(q, *limit)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		for _, h := range hits {
			fmt.Printf("[%s] %s (%s): %s\n", h.MeetingID, h.MeetingTitle, h.MatchType, h.Snippet)
		}
		if len(hits) == 0 {
			fmt.Println("No matches found.")
		}
		return 0

	case "actions":
		fs := flag.NewFlagSet("actions", flag.ContinueOnError)
		owner := fs.String("owner", "", "Filter by owner")
		all := fs.Bool("all", false, "Include completed items")
		limit := fs.Int("limit", 50, "Max items")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		st := "open"
		if *all {
			st = ""
		}
		items, _ := svc.ListActionItems(*owner, st, *limit)
		for _, it := range items {
			mark := "[ ]"
			if it.Status == "done" {
				mark = "[x]"
			}
			fmt.Printf("%s (%s #%d) %s: %s\n", mark, it.MeetingID, it.Index, it.Owner, it.Task)
		}
		if len(items) == 0 {
			fmt.Println("No action items found.")
		}
		return 0

	case "decisions":
		fs := flag.NewFlagSet("decisions", flag.ContinueOnError)
		limit := fs.Int("limit", 50, "Max decisions")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		decs, _ := svc.ListDecisions(strings.Join(fs.Args(), " "), *limit)
		for _, d := range decs {
			fmt.Printf("[%s] %s — %s\n", d.MeetingID, d.MeetingTitle, d.Decision)
		}
		if len(decs) == 0 {
			fmt.Println("No decisions recorded yet.")
		}
		return 0

	case "delete":
		if len(rest) < 1 {
			fmt.Fprintln(os.Stderr, "usage: meetnote delete <meeting_id>")
			return 2
		}
		mid := rest[0]
		if dc.alive() {
			if err := dc.do("DELETE", "/api/meetings/"+url.PathEscape(mid), nil, nil); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		} else {
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			ok, err := svc.DeleteMeeting(mid, true)
			if err != nil || !ok {
				fmt.Fprintf(os.Stderr, "failed to delete %s: %v\n", mid, err)
				return 1
			}
		}
		fmt.Printf("Deleted meeting %s\n", mid)
		return 0

	case "devices":
		printJSON(audio.ListAudioDevices())
		return 0

	case "providers":
		printJSON(ml.ListProviders(cfg))
		return 0

	case "model":
		fs := flag.NewFlagSet("model", flag.ContinueOnError)
		lang := fs.String("lang", "", "Language (auto, en, hi, hinglish)")
		prov := fs.String("provider", "", "STT provider")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if fs.NArg() == 0 && *lang == "" && *prov == "" {
			if dc.alive() {
				var out map[string]any
				if err := dc.do("GET", "/api/stt/models", nil, &out); err == nil {
					printJSON(out)
					return 0
				}
			}
			svc, err := service.New(cfgMgr)
			if err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			defer svc.Close()
			printJSON(svc.ListSTTModels())
			return 0
		}
		modelName := cfg.STT.Model
		if fs.NArg() > 0 {
			modelName = fs.Arg(0)
		}
		req := models.SetSTTModelRequest{Model: modelName}
		if *lang != "" {
			req.Language = lang
		}
		if *prov != "" {
			req.Provider = prov
		}
		if dc.alive() {
			var out map[string]any
			if err := dc.do("PUT", "/api/stt/model", req, &out); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
			printJSON(out)
			return 0
		}
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		out, err := svc.SetSTTModel(req)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		printJSON(out)
		return 0

	case "doctor":
		svc, err := service.New(cfgMgr)
		if err != nil {
			fmt.Fprintf(os.Stderr, "error: %v\n", err)
			return 1
		}
		defer svc.Close()
		printJSON(svc.Doctor())
		return 0

	case "detect":
		fs := flag.NewFlagSet("detect", flag.ContinueOnError)
		watch := fs.Bool("watch", false, "Stream live detection ticks")
		asJSON := fs.Bool("json", false, "JSON output")
		interval := fs.Float64("interval", 1.5, "Watch poll interval seconds")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if !*watch && dc.alive() {
			var st detector.DetectorStatus
			if err := dc.do("POST", "/api/detector/poll", nil, &st); err == nil {
				if *asJSON {
					printJSON(st)
				} else {
					fmt.Printf("State: %s | Confidence: %.2f | Provider: %s | Signals: %d\n", st.State, st.Confidence, derefStr(st.Provider, "-"), len(st.Signals))
				}
				return 0
			}
		}
		mgr := detector.NewManager(cfg.Detector, nil, nil, nil, nil, nil)
		if !*watch {
			st := mgr.PollOnce(time.Now())
			if *asJSON {
				printJSON(st)
			} else {
				fmt.Printf("State: %s | Confidence: %.2f | Provider: %s | Signals: %d\n", st.State, st.Confidence, derefStr(st.Provider, "-"), len(st.Signals))
			}
			return 0
		}
		ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
		defer stop()
		ticker := time.NewTicker(time.Duration(*interval * float64(time.Second)))
		defer ticker.Stop()
		for {
			st := mgr.PollOnce(time.Now())
			if *asJSON {
				b, _ := json.Marshal(st)
				fmt.Println(string(b))
			} else {
				fmt.Printf("[%s] %s conf=%.2f provider=%-14s signals=%d\n",
					time.Now().Format("15:04:05"), st.State, st.Confidence, derefStr(st.Provider, "-"), len(st.Signals))
			}
			select {
			case <-ctx.Done():
				return 0
			case <-ticker.C:
			}
		}

	case "config":
		fs := flag.NewFlagSet("config", flag.ContinueOnError)
		initCfg := fs.Bool("init", false, "Write default config if missing")
		if err := fs.Parse(rest); err != nil {
			return 2
		}
		if *initCfg {
			if _, err := cfgMgr.EnsureExists(); err != nil {
				fmt.Fprintf(os.Stderr, "error: %v\n", err)
				return 1
			}
		}
		fmt.Printf("# Config path: %s\n", cfgMgr.Path)
		if data, err := os.ReadFile(cfgMgr.Path); err == nil {
			fmt.Println(string(data))
		} else {
			printJSON(cfg)
		}
		return 0

	default:
		fmt.Fprintf(os.Stderr, "Unknown command: %s\nRun `meetnote --help` for usage.\n", cmd)
		return 2
	}
}

// unused guard for strconv if needed later
var _ = strconv.Itoa
