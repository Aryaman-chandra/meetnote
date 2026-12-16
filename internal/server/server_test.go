package server

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
	"github.com/Aryaman-chandra/meetnote/internal/service"
)

func setupTestService(t *testing.T) (*service.Service, http.Handler) {
	t.Helper()
	dir := t.TempDir()
	cfgPath := filepath.Join(dir, "config.toml")
	cfgMgr := config.NewManager(cfgPath)
	cfg := config.DefaultConfig()
	cfg.DataDir = filepath.Join(dir, "data")
	cfg.Detector.Enabled = false
	cfg.Detector.Mode = "passive"
	if _, err := cfgMgr.Save(cfg); err != nil {
		t.Fatalf("save config: %v", err)
	}
	svc, err := service.New(cfgMgr)
	if err != nil {
		t.Fatalf("service.New: %v", err)
	}
	t.Cleanup(func() { _ = svc.Close() })
	return svc, NewHandler(svc, context.Background())
}

func TestRESTAndMCPAndEmbeddedUI(t *testing.T) {
	svc, handler := setupTestService(t)

	// 1. Health check
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/api/health", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"runtime":"go"`) {
		t.Fatalf("health failed: code=%d body=%s", rec.Code, rec.Body.String())
	}

	// 2. Embedded Web GUI root HTML
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), "MeetNote") {
		t.Fatalf("embedded UI failed: code=%d", rec.Code)
	}

	// 3. Switch STT model & language (hinglish)
	body := `{"model":"large-v3-turbo","language":"hinglish"}`
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("PUT", "/api/stt/model", strings.NewReader(body)))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"active_language":"hinglish"`) {
		t.Fatalf("set model failed: code=%d body=%s", rec.Code, rec.Body.String())
	}

	// 4. Create a meeting, save notes via Streamable HTTP MCP JSON-RPC 2.0, verify via REST
	mDir := filepath.Join(svc.Store.MeetingsDir, "demo-meet")
	m := models.Meeting{
		ID:         "meet000001",
		Title:      "MCP Sync Test",
		CreatedAt:  models.UTCNow(),
		Status:     models.StatusTranscribed,
		Directory:  mDir,
		SpeakerMap: map[string]string{},
	}
	if _, err := svc.Store.SaveMeeting(m); err != nil {
		t.Fatalf("SaveMeeting: %v", err)
	}

	// MCP initialize
	mcpInit := `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}`
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("POST", "/mcp", strings.NewReader(mcpInit)))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"MeetNote"`) {
		t.Fatalf("MCP initialize failed: code=%d body=%s", rec.Code, rec.Body.String())
	}

	// MCP tools/list -> 30 tools
	mcpList := `{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}`
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("POST", "/mcp", strings.NewReader(mcpList)))
	var listResp struct {
		Result struct {
			Tools []any `json:"tools"`
		} `json:"result"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &listResp); err != nil || len(listResp.Result.Tools) < 25 {
		t.Fatalf("MCP tools/list unexpected: err=%v count=%d", err, len(listResp.Result.Tools))
	}

	// MCP tools/call save_notes
	mcpSave := `{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"save_notes","arguments":{"meeting_id":"meet000001","overview":"Saved via Go MCP","generated_by":"test-agent"}}}`
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("POST", "/mcp", strings.NewReader(mcpSave)))
	if rec.Code != 200 || strings.Contains(rec.Body.String(), `"isError":true`) {
		t.Fatalf("MCP save_notes failed: code=%d body=%s", rec.Code, rec.Body.String())
	}

	// Verify HTML export works with zero 404
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/api/meetings/meet000001/export-html", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), "Saved via Go MCP") {
		t.Fatalf("export-html failed: code=%d body=%s", rec.Code, rec.Body.String())
	}
}

func TestCrashRecoveryRepairsInterruptedWAV(t *testing.T) {
	svc, _ := setupTestService(t)

	mDir := filepath.Join(svc.Store.MeetingsDir, "crashed-meet")
	if err := os.MkdirAll(mDir, 0o755); err != nil {
		t.Fatal(err)
	}
	wavPath := filepath.Join(mDir, "mic.wav")

	// Write a 16kHz mono 16-bit PCM WAV with 1.0 second of silence (32000 bytes)
	// but with CORRUPTED/ZERO RIFF & data chunk sizes (simulating SIGKILL mid-recording!).
	var buf bytes.Buffer
	buf.WriteString("RIFF")
	_ = binary.Write(&buf, binary.LittleEndian, uint32(0)) // broken file size
	buf.WriteString("WAVEfmt ")
	_ = binary.Write(&buf, binary.LittleEndian, uint32(16))
	_ = binary.Write(&buf, binary.LittleEndian, uint16(1))     // PCM
	_ = binary.Write(&buf, binary.LittleEndian, uint16(1))     // mono
	_ = binary.Write(&buf, binary.LittleEndian, uint32(16000)) // sample rate
	_ = binary.Write(&buf, binary.LittleEndian, uint32(32000)) // byte rate
	_ = binary.Write(&buf, binary.LittleEndian, uint16(2))     // block align
	_ = binary.Write(&buf, binary.LittleEndian, uint16(16))    // bits/sample
	buf.WriteString("data")
	_ = binary.Write(&buf, binary.LittleEndian, uint32(0)) // broken data size
	buf.Write(make([]byte, 32000))                         // 1.0s of PCM audio
	if err := os.WriteFile(wavPath, buf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}

	m := models.Meeting{
		ID:         "crash00001",
		Title:      "Interrupted Call",
		CreatedAt:  models.UTCNow(),
		Status:     models.StatusRecording,
		Directory:  mDir,
		Audio:      models.AudioFiles{MicPath: &wavPath},
		SpeakerMap: map[string]string{},
	}
	if _, err := svc.Store.SaveMeeting(m); err != nil {
		t.Fatal(err)
	}

	svc.RecoverInterruptedRecordings()

	recovered, err := svc.Store.GetMeeting("crash00001")
	if err != nil || recovered == nil {
		t.Fatalf("failed to load recovered meeting: %v", err)
	}
	if recovered.Status != models.StatusRecorded {
		t.Fatalf("expected status 'recorded' after crash recovery, got %q", recovered.Status)
	}
	if recovered.DurationSeconds < 0.9 || recovered.DurationSeconds > 1.1 {
		t.Fatalf("expected ~1.0s repaired WAV duration, got %.2fs", recovered.DurationSeconds)
	}
}

func TestSkipMicUIAndProcessingExcludesMic(t *testing.T) {
	svc, handler := setupTestService(t)

	// Embedded UI includes both top-bar and processing-bar mic toggle buttons
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/", nil))
	htmlBody := rec.Body.String()
	if !strings.Contains(htmlBody, `id="recMicToggleBtn"`) || !strings.Contains(htmlBody, `id="procMicToggleBtn"`) {
		t.Fatalf("expected mic toggle buttons in embedded HTML")
	}

	// Create a meeting with ONLY a mic.wav and an invalid STT provider ("nonexistent-stt").
	// With SkipMic: true, mic.wav MUST be completely skipped (never invoking STT),
	// whereas SkipMic: false would fail on the mic track!
	mDir := filepath.Join(svc.Store.MeetingsDir, "yt-media-test")
	if err := os.MkdirAll(mDir, 0o755); err != nil {
		t.Fatal(err)
	}
	micPath := filepath.Join(mDir, "mic.wav")
	if err := os.WriteFile(micPath, make([]byte, 1024), 0o644); err != nil {
		t.Fatal(err)
	}
	m := models.Meeting{
		ID:         "skipmic001",
		Title:      "YouTube Lecture Notes",
		CreatedAt:  models.UTCNow(),
		Status:     models.StatusRecorded,
		Directory:  mDir,
		Audio:      models.AudioFiles{MicPath: &micPath},
		SpeakerMap: map[string]string{},
	}
	if _, err := svc.Store.SaveMeeting(m); err != nil {
		t.Fatal(err)
	}

	badProv := "nonexistent-stt"
	detail, err := svc.ProcessMeeting(context.Background(), "skipmic001", models.ProcessRequest{
		STTProvider: &badProv,
		SkipLLM:     true,
		SkipMic:     true,
	})
	if err != nil {
		t.Fatalf("expected SkipMic=true to skip mic track completely, got error: %v", err)
	}
	if len(detail.Transcript) != 0 {
		t.Fatalf("expected 0 transcript segments when only mic exists and SkipMic=true, got %d", len(detail.Transcript))
	}

	// Control check: SkipMic=false DOES attempt mic track and hits badProv error
	if _, err := svc.ProcessMeeting(context.Background(), "skipmic001", models.ProcessRequest{
		STTProvider: &badProv,
		SkipLLM:     true,
		SkipMic:     false,
	}); err == nil {
		t.Fatalf("expected SkipMic=false to attempt mic transcription and fail on bad STT provider")
	}
}

func writeSynthVoiceWAV(t *testing.T, path string, f0, f1, f2, gain, durSec float64) {
	t.Helper()
	const sr = 16000
	n := int(durSec * sr)
	dataBytes := uint32(n * 2)
	var buf bytes.Buffer
	buf.WriteString("RIFF")
	_ = binary.Write(&buf, binary.LittleEndian, uint32(36+dataBytes))
	buf.WriteString("WAVEfmt ")
	_ = binary.Write(&buf, binary.LittleEndian, uint32(16))
	_ = binary.Write(&buf, binary.LittleEndian, uint16(1))
	_ = binary.Write(&buf, binary.LittleEndian, uint16(1))
	_ = binary.Write(&buf, binary.LittleEndian, uint32(sr))
	_ = binary.Write(&buf, binary.LittleEndian, uint32(sr*2))
	_ = binary.Write(&buf, binary.LittleEndian, uint16(2))
	_ = binary.Write(&buf, binary.LittleEndian, uint16(16))
	buf.WriteString("data")
	_ = binary.Write(&buf, binary.LittleEndian, dataBytes)
	for i := 0; i < n; i++ {
		tm := float64(i) / sr
		var s float64
		for h := 1; h <= 20; h++ {
			freq := f0 * float64(h)
			if freq >= 7500 {
				break
			}
			w1 := math.Exp(-0.5 * math.Pow((freq-f1)/140.0, 2))
			w2 := 0.7 * math.Exp(-0.5*math.Pow((freq-f2)/240.0, 2))
			s += (0.15 + w1 + w2) * math.Sin(2*math.Pi*freq*tm)
		}
		v := gain * (s / 8.0)
		if v > 1 {
			v = 1
		} else if v < -1 {
			v = -1
		}
		_ = binary.Write(&buf, binary.LittleEndian, int16(v*32767))
	}
	if err := os.WriteFile(path, buf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestVoiceprintEnrollOnRenameAndAutoMatchNextMeeting(t *testing.T) {
	svc, handler := setupTestService(t)

	// Meeting 1: Speaker 1 (Monty's voice) speaks for 4s
	m1Dir := filepath.Join(svc.Store.MeetingsDir, "vp-meet-1")
	_ = os.MkdirAll(m1Dir, 0o755)
	sys1 := filepath.Join(m1Dir, "system.wav")
	writeSynthVoiceWAV(t, sys1, 115, 490, 1180, 0.75, 4.0)
	_, err := svc.Store.SaveMeeting(models.Meeting{
		ID: "vpmeet0001", Title: "Call 1", CreatedAt: models.UTCNow(),
		Status: models.StatusTranscribed, Directory: m1Dir,
		Audio: models.AudioFiles{SystemPath: &sys1}, SpeakerMap: map[string]string{},
	})
	if err != nil {
		t.Fatal(err)
	}
	_, _ = svc.Store.SaveTranscript("vpmeet0001", []models.TranscriptSegment{
		{Start: 0.0, End: 4.0, Speaker: "Speaker 1", Track: "system", Text: "Hey this is Monty speaking."},
	})

	// Rename Speaker 1 -> "Monty" via REST API -> MUST auto-enroll Monty's voiceprint!
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("POST", "/api/meetings/vpmeet0001/speakers/rename",
		strings.NewReader(`{"old_label":"Speaker 1","new_label":"Monty"}`)))
	if rec.Code != 200 {
		t.Fatalf("rename failed: code=%d body=%s", rec.Code, rec.Body.String())
	}

	// Verify GET /api/voiceprints now contains "Monty"
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("GET", "/api/voiceprints", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"name":"Monty"`) {
		t.Fatalf("expected Monty in /api/voiceprints, got code=%d body=%s", rec.Code, rec.Body.String())
	}

	// Meeting 2: Monty speaks again at a different volume as unlabeled "Speaker 2"
	m2Dir := filepath.Join(svc.Store.MeetingsDir, "vp-meet-2")
	_ = os.MkdirAll(m2Dir, 0o755)
	sys2 := filepath.Join(m2Dir, "system.wav")
	writeSynthVoiceWAV(t, sys2, 116, 495, 1190, 0.30, 4.0)
	_, _ = svc.Store.SaveMeeting(models.Meeting{
		ID: "vpmeet0002", Title: "Call 2", CreatedAt: models.UTCNow(),
		Status: models.StatusTranscribed, Directory: m2Dir,
		Audio: models.AudioFiles{SystemPath: &sys2}, SpeakerMap: map[string]string{},
	})
	_, _ = svc.Store.SaveTranscript("vpmeet0002", []models.TranscriptSegment{
		{Start: 0.0, End: 4.0, Speaker: "Speaker 2", Track: "system", Text: "Following up on yesterday's sprint."},
	})

	// Match voices on Meeting 2 via REST -> Speaker 2 auto-labeled "Monty"!
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("POST", "/api/meetings/vpmeet0002/voiceprints/match", nil))
	if rec.Code != 200 || !strings.Contains(rec.Body.String(), `"matched_name":"Monty"`) {
		t.Fatalf("expected Speaker 2 to auto-match Monty, got code=%d body=%s", rec.Code, rec.Body.String())
	}
	detail2, _ := svc.Store.GetDetail("vpmeet0002")
	if detail2 == nil || len(detail2.Transcript) == 0 || detail2.Transcript[0].Speaker != "Monty" {
		t.Fatalf("expected persisted transcript speaker 'Monty', got %+v", detail2)
	}

	// Delete Monty's voiceprint via REST -> confirm forgotten
	rec = httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest("DELETE", "/api/voiceprints/Monty", nil))
	if rec.Code != 200 {
		t.Fatalf("delete voiceprint failed: code=%d body=%s", rec.Code, rec.Body.String())
	}
}
