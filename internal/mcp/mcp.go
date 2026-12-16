// Package mcp implements MeetNote's two-way Model Context Protocol (MCP) server
// over both stdio (`meetnote mcp`) and Streamable HTTP (`/mcp`) using zero external dependencies.
package mcp

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/audio"
	"github.com/Aryaman-chandra/meetnote/internal/ml"
	"github.com/Aryaman-chandra/meetnote/internal/models"
	"github.com/Aryaman-chandra/meetnote/internal/service"
	"github.com/Aryaman-chandra/meetnote/internal/storage"
)

type jsonRPCReq struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      any             `json:"id,omitempty"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params,omitempty"`
}

type jsonRPCResp struct {
	JSONRPC string        `json:"jsonrpc"`
	ID      any           `json:"id,omitempty"`
	Result  any           `json:"result,omitempty"`
	Error   *jsonRPCErr   `json:"error,omitempty"`
}

type jsonRPCErr struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

type toolDef struct {
	Name        string         `json:"name"`
	Description string         `json:"description"`
	InputSchema map[string]any `json:"inputSchema"`
}

type Server struct {
	svc        *service.Service
	daemonURL  string
	httpClient *http.Client
}

func NewServer(svc *service.Service) *Server {
	return &Server{svc: svc}
}

// NewStdioServer returns an MCP server that proxies live stateful calls
// (recording, detector, cancel, save_notes, etc.) to a running local daemon
// when reachable, and seamlessly falls back to in-process service calls offline.
func NewStdioServer(svc *service.Service, daemonURL string) *Server {
	return &Server{
		svc:        svc,
		daemonURL:  strings.TrimRight(daemonURL, "/"),
		httpClient: &http.Client{Timeout: 30 * time.Second},
	}
}

func (s *Server) daemonAlive() bool {
	if s.daemonURL == "" {
		return false
	}
	c := &http.Client{Timeout: 350 * time.Millisecond}
	resp, err := c.Get(s.daemonURL + "/api/health")
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode == 200
}

func (s *Server) daemonReq(ctx context.Context, method, path string, payload any) (string, error) {
	var body io.Reader
	if payload != nil {
		b, err := json.Marshal(payload)
		if err != nil {
			return "", err
		}
		body = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, s.daemonURL+path, body)
	if err != nil {
		return "", err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := s.httpClient.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 8*1024*1024))
	if resp.StatusCode >= 400 {
		var errObj struct {
			Detail string `json:"detail"`
		}
		if json.Unmarshal(raw, &errObj) == nil && errObj.Detail != "" {
			return "", fmt.Errorf("%s", errObj.Detail)
		}
		return "", fmt.Errorf("daemon HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var pretty bytes.Buffer
	if json.Indent(&pretty, raw, "", "  ") == nil {
		return pretty.String(), nil
	}
	return string(raw), nil
}

func (s *Server) tryProxyTool(ctx context.Context, name string, args map[string]any) (string, bool, error) {
	if !s.daemonAlive() {
		return "", false, nil
	}
	switch name {
	case "get_recording_status":
		out, err := s.daemonReq(ctx, http.MethodGet, "/api/recording/status", nil)
		return out, true, err
	case "get_meeting_detection_status":
		out, err := s.daemonReq(ctx, http.MethodGet, "/api/detector/status", nil)
		return out, true, err
	case "start_recording":
		payload := map[string]any{"skip_mic": argBool(args, "skip_mic", false)}
		if t := argStr(args, "title"); t != "" {
			payload["title"] = t
		}
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/recording/start", payload)
		return out, true, err
	case "stop_recording":
		payload := map[string]any{"auto_process": argBool(args, "auto_process", false)}
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/recording/stop", payload)
		return out, true, err
	case "pause_recording":
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/recording/pause", nil)
		return out, true, err
	case "resume_recording":
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/recording/resume", nil)
		return out, true, err
	case "add_bookmark":
		mid := argStr(args, "meeting_id")
		payload := map[string]any{"label": argStr(args, "label")}
		if ts := argFloat(args, "timestamp_seconds"); ts != nil {
			payload["timestamp_seconds"] = *ts
		}
		path := "/api/recording/bookmark"
		if mid != "" {
			path = "/api/meetings/" + url.PathEscape(mid) + "/bookmarks"
		}
		out, err := s.daemonReq(ctx, http.MethodPost, path, payload)
		return out, true, err
	case "cancel_processing":
		mid := argStr(args, "meeting_id")
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/meetings/"+url.PathEscape(mid)+"/process/cancel", nil)
		return out, true, err
	case "set_stt_model":
		out, err := s.daemonReq(ctx, http.MethodPut, "/api/stt/model", args)
		return out, true, err
	case "rename_speaker":
		mid := argStr(args, "meeting_id")
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/meetings/"+url.PathEscape(mid)+"/speakers/rename", map[string]any{
			"old_label": argStr(args, "old_label"),
			"new_label": argStr(args, "new_label"),
		})
		return out, true, err
	case "update_meeting":
		mid := argStr(args, "meeting_id")
		out, err := s.daemonReq(ctx, http.MethodPatch, "/api/meetings/"+url.PathEscape(mid), args)
		return out, true, err
	case "save_notes":
		mid := argStr(args, "meeting_id")
		rawArgs, _ := json.Marshal(args)
		var req struct {
			Overview      string                  `json:"overview"`
			Topics        []models.TopicBreakdown `json:"topics"`
			Decisions     []models.DecisionItem   `json:"decisions"`
			ActionItems   []models.ActionItem     `json:"action_items"`
			OpenQuestions []models.OpenQuestion   `json:"open_questions"`
			Markdown      *string                 `json:"markdown"`
			GeneratedBy   string                  `json:"generated_by"`
		}
		_ = json.Unmarshal(rawArgs, &req)
		saveReq := models.SaveNotesRequest{Markdown: req.Markdown, GeneratedBy: req.GeneratedBy}
		if req.Overview != "" || len(req.Topics) > 0 || len(req.Decisions) > 0 || len(req.ActionItems) > 0 || len(req.OpenQuestions) > 0 {
			saveReq.Notes = &models.MeetingNotes{
				Overview:      req.Overview,
				Topics:        req.Topics,
				Decisions:     req.Decisions,
				ActionItems:   req.ActionItems,
				OpenQuestions: req.OpenQuestions,
				RawMarkdown:   req.Markdown,
				GeneratedBy:   req.GeneratedBy,
			}
		}
		out, err := s.daemonReq(ctx, http.MethodPut, "/api/meetings/"+url.PathEscape(mid)+"/notes", saveReq)
		return out, true, err
	case "delete_voiceprint":
		out, err := s.daemonReq(ctx, http.MethodDelete, "/api/voiceprints/"+url.PathEscape(argStr(args, "name")), nil)
		return out, true, err
	case "match_voiceprints":
		mid := argStr(args, "meeting_id")
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/meetings/"+url.PathEscape(mid)+"/voiceprints/match", nil)
		return out, true, err
	case "transcribe_meeting", "process_meeting":
		mid := argStr(args, "meeting_id")
		payload := map[string]any{
			"skip_llm": name == "transcribe_meeting",
			"skip_stt": argBool(args, "skip_stt", false),
			"skip_mic": argBool(args, "skip_mic", false),
		}
		for _, k := range []string{"stt_provider", "stt_model", "language", "diarization_provider", "llm_provider"} {
			if v := argStr(args, k); v != "" {
				payload[k] = v
			}
		}
		out, err := s.daemonReq(ctx, http.MethodPost, "/api/meetings/"+url.PathEscape(mid)+"/process", payload)
		return out, true, err
	}
	return "", false, nil
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet || r.Method == http.MethodDelete {
		w.WriteHeader(http.StatusMethodNotAllowed)
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 8*1024*1024))
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	resp := s.HandleRaw(r.Context(), body)
	if resp == nil {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(resp)
}

// RunStdio runs the MCP JSON-RPC 2.0 server over stdin/stdout (newline-delimited JSON).
func (s *Server) RunStdio(ctx context.Context) error {
	sc := bufio.NewScanner(os.Stdin)
	sc.Buffer(make([]byte, 0, 256*1024), 16*1024*1024)
	enc := json.NewEncoder(os.Stdout)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		resp := s.HandleRaw(ctx, []byte(line))
		if resp != nil {
			_ = enc.Encode(resp)
		}
	}
	return sc.Err()
}

func (s *Server) HandleRaw(ctx context.Context, raw []byte) *jsonRPCResp {
	var req jsonRPCReq
	if err := json.Unmarshal(raw, &req); err != nil {
		return &jsonRPCResp{JSONRPC: "2.0", Error: &jsonRPCErr{Code: -32700, Message: "parse error: " + err.Error()}}
	}
	// Notifications have no ID and expect no response
	if req.ID == nil && strings.HasPrefix(req.Method, "notifications/") {
		return nil
	}
	res, rpcErr := s.dispatch(ctx, req.Method, req.Params)
	if rpcErr != nil {
		return &jsonRPCResp{JSONRPC: "2.0", ID: req.ID, Error: rpcErr}
	}
	return &jsonRPCResp{JSONRPC: "2.0", ID: req.ID, Result: res}
}

func (s *Server) dispatch(ctx context.Context, method string, params json.RawMessage) (any, *jsonRPCErr) {
	switch method {
	case "initialize":
		return map[string]any{
			"protocolVersion": "2024-11-05",
			"capabilities": map[string]any{
				"tools":     map[string]any{},
				"resources": map[string]any{},
				"prompts":   map[string]any{},
			},
			"serverInfo": map[string]any{"name": "MeetNote", "version": "0.3.0-beta.1"},
			"instructions": "MeetNote records local meetings (dual-track mic + system speaker), diarizes remote speakers, and produces exact timestamped transcripts. Start with `get_latest_meeting` or `list_meetings`, use `get_context_window` to inspect moments, `rename_speaker` to label speakers, and `save_notes` to persist structured notes back into MeetNote.",
		}, nil
	case "ping":
		return map[string]any{}, nil
	case "tools/list":
		return map[string]any{"tools": allTools()}, nil
	case "tools/call":
		var p struct {
			Name      string         `json:"name"`
			Arguments map[string]any `json:"arguments"`
		}
		if err := json.Unmarshal(params, &p); err != nil {
			return nil, &jsonRPCErr{Code: -32602, Message: "invalid params: " + err.Error()}
		}
		out, err := s.callTool(ctx, p.Name, p.Arguments)
		if err != nil {
			return map[string]any{
				"isError": true,
				"content": []map[string]any{{"type": "text", "text": err.Error()}},
			}, nil
		}
		return map[string]any{
			"content": []map[string]any{{"type": "text", "text": out}},
		}, nil
	case "resources/list":
		return map[string]any{"resources": []map[string]any{
			{"uri": "meetnote://meetings", "name": "Recent Meetings", "mimeType": "application/json"},
			{"uri": "meetnote://meetings/latest", "name": "Latest Meeting", "mimeType": "application/json"},
			{"uri": "meetnote://action-items/open", "name": "Open Action Items", "mimeType": "application/json"},
			{"uri": "meetnote://decisions", "name": "All Decisions", "mimeType": "application/json"},
		}}, nil
	case "resources/read":
		var p struct {
			URI string `json:"uri"`
		}
		_ = json.Unmarshal(params, &p)
		text, mime, err := s.readResource(p.URI)
		if err != nil {
			return nil, &jsonRPCErr{Code: -32002, Message: err.Error()}
		}
		return map[string]any{"contents": []map[string]any{{"uri": p.URI, "mimeType": mime, "text": text}}}, nil
	case "prompts/list":
		return map[string]any{"prompts": []map[string]any{
			{"name": "analyze_meeting", "description": "Analyze a meeting transcript and save structured timestamped notes back to MeetNote", "arguments": []map[string]any{{"name": "meeting_id", "required": true}, {"name": "template", "required": false}}},
			{"name": "identify_speakers", "description": "Infer real speaker names from transcript context and apply rename_speaker", "arguments": []map[string]any{{"name": "meeting_id", "required": true}}},
			{"name": "weekly_digest", "description": "Generate an executive digest across recent meetings, decisions, and open action items"},
			{"name": "audit_decisions", "description": "Audit all decisions matching an optional topic query", "arguments": []map[string]any{{"name": "query", "required": false}}},
		}}, nil
	case "prompts/get":
		var p struct {
			Name      string            `json:"name"`
			Arguments map[string]string `json:"arguments"`
		}
		_ = json.Unmarshal(params, &p)
		text, err := s.getPrompt(p.Name, p.Arguments)
		if err != nil {
			return nil, &jsonRPCErr{Code: -32602, Message: err.Error()}
		}
		return map[string]any{
			"messages": []map[string]any{
				{"role": "user", "content": map[string]any{"type": "text", "text": text}},
			},
		}, nil
	default:
		return nil, &jsonRPCErr{Code: -32601, Message: "method not found: " + method}
	}
}

func argStr(args map[string]any, key string) string {
	if args == nil {
		return ""
	}
	if v, ok := args[key]; ok && v != nil {
		return fmt.Sprint(v)
	}
	return ""
}

func argInt(args map[string]any, key string, def int) int {
	if args == nil {
		return def
	}
	if v, ok := args[key]; ok && v != nil {
		if f, ok := v.(float64); ok {
			return int(f)
		}
	}
	return def
}

func argFloat(args map[string]any, key string) *float64 {
	if args == nil {
		return nil
	}
	if v, ok := args[key]; ok && v != nil {
		if f, ok := v.(float64); ok {
			return &f
		}
	}
	return nil
}

func argBool(args map[string]any, key string, def bool) bool {
	if args == nil {
		return def
	}
	if v, ok := args[key]; ok && v != nil {
		if b, ok := v.(bool); ok {
			return b
		}
	}
	return def
}

func mustJSON(v any) string {
	b, _ := json.MarshalIndent(v, "", "  ")
	return string(b)
}

func (s *Server) callTool(ctx context.Context, name string, args map[string]any) (string, error) {
	if out, handled, err := s.tryProxyTool(ctx, name, args); handled {
		return out, err
	}
	switch name {
	case "get_recording_status":
		return mustJSON(s.svc.Recorder.Status()), nil
	case "get_meeting_detection_status":
		return mustJSON(s.svc.Detector.Status()), nil
	case "start_recording":
		var titlePtr *string
		if t := argStr(args, "title"); t != "" {
			titlePtr = &t
		}
		st, err := s.svc.StartRecording(models.StartRecordingRequest{
			Title:   titlePtr,
			SkipMic: argBool(args, "skip_mic", false),
		}, "manual")
		if err != nil {
			return "", err
		}
		return mustJSON(st), nil
	case "stop_recording":
		auto := argBool(args, "auto_process", false)
		m, err := s.svc.StopRecording(models.StopRecordingRequest{AutoProcess: &auto}, "manual")
		if err != nil {
			return "", err
		}
		return mustJSON(m), nil
	case "pause_recording":
		st, err := s.svc.PauseRecording()
		if err != nil {
			return "", err
		}
		return mustJSON(st), nil
	case "resume_recording":
		st, err := s.svc.ResumeRecording()
		if err != nil {
			return "", err
		}
		return mustJSON(st), nil
	case "add_bookmark":
		var midPtr *string
		if m := argStr(args, "meeting_id"); m != "" {
			midPtr = &m
		}
		bm, err := s.svc.AddBookmark(midPtr, argStr(args, "label"), argFloat(args, "timestamp_seconds"))
		if err != nil {
			return "", err
		}
		return mustJSON(bm), nil
	case "list_bookmarks":
		m, err := s.svc.Store.GetMeeting(argStr(args, "meeting_id"))
		if err != nil || m == nil {
			return "", fmt.Errorf("meeting not found")
		}
		return mustJSON(m.Bookmarks), nil
	case "import_audio":
		var titlePtr *string
		if t := argStr(args, "title"); t != "" {
			titlePtr = &t
		}
		m, err := s.svc.ImportAudio(argStr(args, "file_path"), titlePtr, argStr(args, "track"), nil)
		if err != nil {
			return "", err
		}
		return mustJSON(m), nil
	case "list_meetings":
		var stPtr *models.MeetingStatus
		if st := argStr(args, "status"); st != "" {
			v := models.MeetingStatus(st)
			stPtr = &v
		}
		list, err := s.svc.Store.ListMeetings(argInt(args, "limit", 25), stPtr)
		if err != nil {
			return "", err
		}
		return mustJSON(list), nil
	case "get_latest_meeting":
		list, err := s.svc.Store.ListMeetings(1, nil)
		if err != nil || len(list) == 0 {
			return mustJSON(map[string]any{"error": "No meetings recorded yet."}), nil
		}
		detail, err := s.svc.Store.GetDetail(list[0].ID)
		if err != nil || detail == nil {
			return "", fmt.Errorf("failed to load latest meeting")
		}
		return mustJSON(detail), nil
	case "get_meeting":
		detail, err := s.svc.Store.GetDetail(argStr(args, "meeting_id"))
		if err != nil || detail == nil {
			return "", fmt.Errorf("meeting not found")
		}
		return mustJSON(detail), nil
	case "get_transcript":
		mid := argStr(args, "meeting_id")
		segs, err := s.svc.Store.GetTranscript(mid)
		if err != nil {
			return "", err
		}
		startF := argFloat(args, "start_sec")
		endF := argFloat(args, "end_sec")
		spk := strings.ToLower(strings.TrimSpace(argStr(args, "speaker")))
		var filtered []models.TranscriptSegment
		for _, seg := range segs {
			if startF != nil && seg.End < *startF {
				continue
			}
			if endF != nil && seg.Start > *endF {
				continue
			}
			if spk != "" && strings.ToLower(seg.Speaker) != spk {
				continue
			}
			filtered = append(filtered, seg)
		}
		if strings.EqualFold(argStr(args, "format"), "json") {
			return mustJSON(filtered), nil
		}
		return ml.FormatTranscriptForLLM(filtered), nil
	case "get_context_window":
		mid := argStr(args, "meeting_id")
		ts := argFloat(args, "timestamp_seconds")
		if ts == nil {
			return "", fmt.Errorf("timestamp_seconds is required")
		}
		win := 45.0
		if w := argFloat(args, "window_seconds"); w != nil {
			win = *w
		}
		segs, _ := s.svc.Store.GetTranscript(mid)
		var out []models.TranscriptSegment
		for _, seg := range segs {
			if seg.End >= max(0, *ts-win) && seg.Start <= *ts+win {
				out = append(out, seg)
			}
		}
		return ml.FormatTranscriptForLLM(out), nil
	case "get_speaker_stats":
		stats, err := s.svc.GetSpeakerStats(argStr(args, "meeting_id"))
		if err != nil {
			return "", err
		}
		return mustJSON(stats), nil
	case "get_notes":
		mid := argStr(args, "meeting_id")
		notes, err := s.svc.Store.GetNotes(mid)
		if err != nil {
			return "", err
		}
		if notes == nil {
			return "No notes saved for this meeting yet.", nil
		}
		if strings.EqualFold(argStr(args, "format"), "json") {
			return mustJSON(notes), nil
		}
		m, _ := s.svc.Store.GetMeeting(mid)
		if m != nil {
			return storage.RenderNotesMarkdown(*m, *notes), nil
		}
		return mustJSON(notes), nil
	case "save_notes":
		mid := argStr(args, "meeting_id")
		rawArgs, _ := json.Marshal(args)
		var req struct {
			Overview      string                  `json:"overview"`
			Topics        []models.TopicBreakdown `json:"topics"`
			Decisions     []models.DecisionItem   `json:"decisions"`
			ActionItems   []models.ActionItem     `json:"action_items"`
			OpenQuestions []models.OpenQuestion   `json:"open_questions"`
			Markdown      *string                 `json:"markdown"`
			GeneratedBy   string                  `json:"generated_by"`
		}
		_ = json.Unmarshal(rawArgs, &req)
		saveReq := models.SaveNotesRequest{Markdown: req.Markdown, GeneratedBy: req.GeneratedBy}
		if req.Overview != "" || len(req.Topics) > 0 || len(req.Decisions) > 0 || len(req.ActionItems) > 0 || len(req.OpenQuestions) > 0 {
			saveReq.Notes = &models.MeetingNotes{
				Overview:      req.Overview,
				Topics:        req.Topics,
				Decisions:     req.Decisions,
				ActionItems:   req.ActionItems,
				OpenQuestions: req.OpenQuestions,
				RawMarkdown:   req.Markdown,
				GeneratedBy:   req.GeneratedBy,
			}
		}
		saved, err := s.svc.SaveNotes(mid, saveReq)
		if err != nil {
			return "", err
		}
		return mustJSON(saved), nil
	case "update_meeting":
		mid := argStr(args, "meeting_id")
		var titlePtr *string
		if t := argStr(args, "title"); t != "" {
			titlePtr = &t
		}
		var tags []string
		if rawTags, ok := args["tags"].([]any); ok {
			for _, t := range rawTags {
				tags = append(tags, fmt.Sprint(t))
			}
		}
		m, err := s.svc.UpdateMeeting(mid, models.UpdateMeetingRequest{Title: titlePtr, Tags: tags})
		if err != nil {
			return "", err
		}
		return mustJSON(m), nil
	case "rename_speaker":
		detail, err := s.svc.RenameSpeaker(argStr(args, "meeting_id"), models.RenameSpeakerRequest{
			OldLabel: argStr(args, "old_label"),
			NewLabel: argStr(args, "new_label"),
		})
		if err != nil {
			return "", err
		}
		return mustJSON(detail.Meeting), nil
	case "search_meetings":
		hits, err := s.svc.Store.Search(argStr(args, "query"), argInt(args, "limit", 25))
		if err != nil {
			return "", err
		}
		return mustJSON(hits), nil
	case "list_open_action_items":
		status := "open"
		if argBool(args, "include_done", false) {
			status = ""
		}
		items, err := s.svc.ListActionItems(argStr(args, "owner"), status, argInt(args, "limit", 50))
		if err != nil {
			return "", err
		}
		return mustJSON(items), nil
	case "update_action_item_status":
		st := argStr(args, "status")
		if st == "" {
			st = "done"
		}
		item, err := s.svc.UpdateActionItemStatus(argStr(args, "meeting_id"), argInt(args, "index", 0), st)
		if err != nil {
			return "", err
		}
		return mustJSON(item), nil
	case "list_decisions":
		decs, err := s.svc.ListDecisions(argStr(args, "query"), argInt(args, "limit", 50))
		if err != nil {
			return "", err
		}
		return mustJSON(decs), nil
	case "transcribe_meeting", "process_meeting":
		mid := argStr(args, "meeting_id")
		req := models.ProcessRequest{
			SkipLLM: name == "transcribe_meeting",
			SkipSTT: argBool(args, "skip_stt", false),
			SkipMic: argBool(args, "skip_mic", false),
		}
		if v := argStr(args, "stt_provider"); v != "" {
			req.STTProvider = &v
		}
		if v := argStr(args, "stt_model"); v != "" {
			req.STTModel = &v
		}
		if v := argStr(args, "language"); v != "" {
			req.Language = &v
		}
		if v := argStr(args, "diarization_provider"); v != "" {
			req.DiarizationProvider = &v
		}
		if v := argStr(args, "llm_provider"); v != "" {
			req.LLMProvider = &v
		}
		detail, err := s.svc.ProcessMeeting(ctx, mid, req)
		if err != nil {
			return "", err
		}
		return mustJSON(detail.Meeting), nil
	case "cancel_processing":
		prog, err := s.svc.CancelProcessing(argStr(args, "meeting_id"))
		if err != nil {
			return "", err
		}
		return mustJSON(prog), nil
	case "export_meeting":
		fmtName := argStr(args, "format")
		if fmtName == "" {
			fmtName = "md"
		}
		return s.svc.ExportMeeting(argStr(args, "meeting_id"), fmtName)
	case "list_stt_models":
		return mustJSON(s.svc.ListSTTModels()), nil
	case "set_stt_model":
		req := models.SetSTTModelRequest{Model: argStr(args, "model")}
		if v, ok := args["language"]; ok && v != nil {
			str := fmt.Sprint(v)
			req.Language = &str
		}
		if v := argStr(args, "provider"); v != "" {
			req.Provider = &v
		}
		info, err := s.svc.SetSTTModel(req)
		if err != nil {
			return "", err
		}
		return mustJSON(info), nil
	case "list_voiceprints":
		vps, err := s.svc.Store.ListVoiceprints()
		if err != nil {
			return "", err
		}
		return mustJSON(vps), nil
	case "delete_voiceprint":
		ok, err := s.svc.DeleteVoiceprint(argStr(args, "name"))
		if err != nil {
			return "", err
		}
		return mustJSON(map[string]any{"deleted": ok, "name": argStr(args, "name")}), nil
	case "match_voiceprints":
		_, matches, err := s.svc.MatchMeetingVoiceprints(argStr(args, "meeting_id"))
		if err != nil {
			return "", err
		}
		return mustJSON(matches), nil
	case "list_devices":
		return mustJSON(audio.ListAudioDevices()), nil
	default:
		return "", fmt.Errorf("unknown tool: %s", name)
	}
}

func (s *Server) readResource(uri string) (string, string, error) {
	switch uri {
	case "meetnote://meetings":
		list, err := s.svc.Store.ListMeetings(50, nil)
		return mustJSON(list), "application/json", err
	case "meetnote://meetings/latest":
		out, err := s.callTool(context.Background(), "get_latest_meeting", nil)
		return out, "application/json", err
	case "meetnote://action-items/open":
		items, err := s.svc.ListActionItems("", "open", 100)
		return mustJSON(items), "application/json", err
	case "meetnote://decisions":
		decs, err := s.svc.ListDecisions("", 100)
		return mustJSON(decs), "application/json", err
	default:
		return "", "", fmt.Errorf("unknown resource URI: %s", uri)
	}
}

func (s *Server) getPrompt(name string, args map[string]string) (string, error) {
	switch name {
	case "analyze_meeting":
		mid := args["meeting_id"]
		detail, err := s.svc.Store.GetDetail(mid)
		if err != nil || detail == nil {
			return "", fmt.Errorf("meeting not found: %s", mid)
		}
		return fmt.Sprintf("Analyze meeting '%s' (ID: %s). Produce exact timestamped topics, decisions with rationale, action items with owners & deadlines, and open questions, then call `save_notes`.\n\n%s\n%s",
			detail.Meeting.Title, mid, ml.FormatBookmarksForLLM(detail.Meeting.Bookmarks), ml.FormatTranscriptForLLM(detail.Transcript)), nil
	case "identify_speakers":
		mid := args["meeting_id"]
		stats, _ := s.svc.GetSpeakerStats(mid)
		segs, _ := s.svc.Store.GetTranscript(mid)
		if len(segs) > 40 {
			segs = segs[:40]
		}
		return fmt.Sprintf("Identify real speaker names for meeting %s from clues in the opening transcript and call `rename_speaker`.\n\nSpeaker stats:\n%s\n\nOpening transcript:\n%s",
			mid, mustJSON(stats), ml.FormatTranscriptForLLM(segs)), nil
	case "weekly_digest":
		items, _ := s.svc.ListActionItems("", "open", 50)
		decs, _ := s.svc.ListDecisions("", 50)
		return fmt.Sprintf("Create a concise weekly digest from these open action items and recent decisions.\n\nOpen Action Items:\n%s\n\nRecent Decisions:\n%s",
			mustJSON(items), mustJSON(decs)), nil
	case "audit_decisions":
		decs, _ := s.svc.ListDecisions(args["query"], 50)
		return fmt.Sprintf("Audit these recorded decisions for conflicts, missing owners, or open risks:\n\n%s", mustJSON(decs)), nil
	default:
		return "", fmt.Errorf("unknown prompt: %s", name)
	}
}

func objSchema(props map[string]any, req ...string) map[string]any {
	s := map[string]any{"type": "object", "properties": props}
	if len(req) > 0 {
		s["required"] = req
	}
	return s
}

func allTools() []toolDef {
	str := map[string]any{"type": "string"}
	num := map[string]any{"type": "number"}
	integer := map[string]any{"type": "integer"}
	boolean := map[string]any{"type": "boolean"}
	empty := objSchema(map[string]any{})
	return []toolDef{
		{Name: "get_recording_status", Description: "Check whether MeetNote is currently recording or paused", InputSchema: empty},
		{Name: "get_meeting_detection_status", Description: "Check local deterministic meeting presence (IDLE / IN_MEETING) and confidence score", InputSchema: empty},
		{Name: "start_recording", Description: "Start dual-track mic + speaker recording (set skip_mic=true for speaker/media-only mode)", InputSchema: objSchema(map[string]any{"title": str, "skip_mic": boolean})},
		{Name: "stop_recording", Description: "Stop and save active recording", InputSchema: objSchema(map[string]any{"auto_process": boolean})},
		{Name: "pause_recording", Description: "Pause the active recording", InputSchema: empty},
		{Name: "resume_recording", Description: "Resume a paused recording", InputSchema: empty},
		{Name: "add_bookmark", Description: "Bookmark a moment in the active or saved meeting", InputSchema: objSchema(map[string]any{"label": str, "meeting_id": str, "timestamp_seconds": num})},
		{Name: "list_bookmarks", Description: "List bookmarks for a meeting", InputSchema: objSchema(map[string]any{"meeting_id": str}, "meeting_id")},
		{Name: "import_audio", Description: "Import an external audio/video file", InputSchema: objSchema(map[string]any{"file_path": str, "title": str, "track": str}, "file_path")},
		{Name: "list_meetings", Description: "List recorded meetings", InputSchema: objSchema(map[string]any{"limit": integer, "status": str})},
		{Name: "get_latest_meeting", Description: "Return the most recent meeting with transcript & notes", InputSchema: empty},
		{Name: "get_meeting", Description: "Return full meeting metadata, transcript, and notes", InputSchema: objSchema(map[string]any{"meeting_id": str}, "meeting_id")},
		{Name: "get_transcript", Description: "Read timestamped verbatim transcript with optional time/speaker slicing", InputSchema: objSchema(map[string]any{"meeting_id": str, "start_sec": num, "end_sec": num, "speaker": str, "format": str}, "meeting_id")},
		{Name: "get_context_window", Description: "Fetch transcript lines around a timestamp (+/- window_seconds)", InputSchema: objSchema(map[string]any{"meeting_id": str, "timestamp_seconds": num, "window_seconds": num}, "meeting_id", "timestamp_seconds")},
		{Name: "get_speaker_stats", Description: "Get per-speaker speaking time, segment count, and share %", InputSchema: objSchema(map[string]any{"meeting_id": str}, "meeting_id")},
		{Name: "get_notes", Description: "Read saved structured meeting notes", InputSchema: objSchema(map[string]any{"meeting_id": str, "format": str}, "meeting_id")},
		{Name: "save_notes", Description: "Persist structured notes/decisions/action items back into MeetNote", InputSchema: objSchema(map[string]any{"meeting_id": str, "overview": str, "markdown": str, "generated_by": str}, "meeting_id")},
		{Name: "update_meeting", Description: "Update meeting title or tags", InputSchema: objSchema(map[string]any{"meeting_id": str, "title": str}, "meeting_id")},
		{Name: "rename_speaker", Description: "Rename a speaker label across transcript and notes (automatically saves their voiceprint when given a real name)", InputSchema: objSchema(map[string]any{"meeting_id": str, "old_label": str, "new_label": str}, "meeting_id", "old_label", "new_label")},
		{Name: "list_voiceprints", Description: "List all saved cross-meeting speaker voiceprints", InputSchema: empty},
		{Name: "delete_voiceprint", Description: "Forget/delete a saved speaker voiceprint by name", InputSchema: objSchema(map[string]any{"name": str}, "name")},
		{Name: "match_voiceprints", Description: "Match unlabeled speakers in an existing meeting against saved voiceprints", InputSchema: objSchema(map[string]any{"meeting_id": str}, "meeting_id")},
		{Name: "search_meetings", Description: "Full-text FTS5 search across all transcripts, notes, bookmarks, and titles", InputSchema: objSchema(map[string]any{"query": str, "limit": integer}, "query")},
		{Name: "list_open_action_items", Description: "List open (or all) action items across all meetings", InputSchema: objSchema(map[string]any{"owner": str, "include_done": boolean, "limit": integer})},
		{Name: "update_action_item_status", Description: "Mark an action item as 'done' or 'open'", InputSchema: objSchema(map[string]any{"meeting_id": str, "index": integer, "status": str}, "meeting_id", "index")},
		{Name: "list_decisions", Description: "List decisions across all meetings", InputSchema: objSchema(map[string]any{"query": str, "limit": integer})},
		{Name: "transcribe_meeting", Description: "Transcribe a recorded meeting without calling an LLM (set skip_mic=true for speaker/media-only)", InputSchema: objSchema(map[string]any{"meeting_id": str, "stt_model": str, "language": str, "skip_mic": boolean}, "meeting_id")},
		{Name: "process_meeting", Description: "Run STT + diarization + optional LLM pipeline (set skip_mic=true for speaker/media-only)", InputSchema: objSchema(map[string]any{"meeting_id": str, "stt_provider": str, "stt_model": str, "language": str, "diarization_provider": str, "llm_provider": str, "skip_stt": boolean, "skip_mic": boolean}, "meeting_id")},
		{Name: "cancel_processing", Description: "Stop/cancel an actively running transcription or processing job", InputSchema: objSchema(map[string]any{"meeting_id": str}, "meeting_id")},
		{Name: "export_meeting", Description: "Export meeting in md, notes_md, transcript_md, srt, or json", InputSchema: objSchema(map[string]any{"meeting_id": str, "format": str}, "meeting_id")},
		{Name: "list_stt_models", Description: "List active STT model/language and local cache status", InputSchema: empty},
		{Name: "set_stt_model", Description: "Switch default STT model and language (e.g. large-v3-turbo, hinglish, base.en)", InputSchema: objSchema(map[string]any{"model": str, "language": str, "provider": str}, "model")},
		{Name: "list_devices", Description: "List OS microphones and speaker loopback monitors", InputSchema: empty},
	}
}
