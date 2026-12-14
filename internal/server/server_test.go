package server

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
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
