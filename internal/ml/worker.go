package ml

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
)

type ProgressFunc func(progress float64, message string)

// Transcribe dispatches to faster-whisper (on-demand Python ML worker),
// whisper-cpp CLI, or native Go OpenAI-compatible HTTP client (Groq/OpenAI/local).
func Transcribe(
	ctx context.Context,
	audioPath string,
	track, speaker string,
	cfg config.AppConfig,
	providerOverride, modelOverride, langOverride *string,
	onProgress ProgressFunc,
) ([]models.TranscriptSegment, error) {
	provider := cfg.STT.Provider
	if providerOverride != nil && *providerOverride != "" {
		provider = *providerOverride
	}
	model := cfg.STT.Model
	if modelOverride != nil && *modelOverride != "" {
		model = *modelOverride
	}
	rawLang := cfg.STT.Language
	if langOverride != nil {
		rawLang = *langOverride
	}

	switch provider {
	case "faster-whisper":
		return transcribeFasterWhisperWorker(ctx, audioPath, track, speaker, cfg, model, rawLang, onProgress)
	case "whisper-cpp":
		return transcribeWhisperCpp(ctx, audioPath, track, speaker, cfg, model, rawLang, onProgress)
	case "openai-compatible":
		return transcribeOpenAICompatible(ctx, audioPath, track, speaker, cfg, model, rawLang, onProgress)
	default:
		return nil, fmt.Errorf("unknown STT provider: %s", provider)
	}
}

func transcribeFasterWhisperWorker(
	ctx context.Context,
	audioPath, track, speaker string,
	cfg config.AppConfig,
	model, rawLang string,
	onProgress ProgressFunc,
) ([]models.TranscriptSegment, error) {
	py := FindPythonBinary(cfg.STT)
	if py == "" {
		return nil, errors.New("python ML worker not found; set `stt.python_bin` or install meetnote Python ML env")
	}

	tmpDir, err := os.MkdirTemp("", "meetnote_stt_worker_*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmpDir)

	cfgPath := filepath.Join(tmpDir, "config.json")
	outPath := filepath.Join(tmpDir, "segments.json")
	cfgBytes, _ := json.Marshal(cfg)
	if err := os.WriteFile(cfgPath, cfgBytes, 0o600); err != nil {
		return nil, err
	}

	_, romanize, _ := ResolveSTTLanguage(rawLang)
	args := []string{
		"-m", "meetnote.providers.stt_worker",
		"--audio", audioPath,
		"--track", track,
		"--speaker", speaker,
		"--config-json", cfgPath,
		"--output-json", outPath,
		"--language-override", rawLang,
	}
	if model != "" {
		args = append(args, "--model-override", model)
	}
	if cfg.STT.LowPriority {
		args = append(args, "--low-priority")
	}

	cmd := exec.CommandContext(ctx, py, args...)
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return nil, err
	}
	var errBuf bytes.Buffer
	cmd.Stderr = &errBuf
	if err := cmd.Start(); err != nil {
		return nil, err
	}

	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		var ev struct {
			Type     string  `json:"type"`
			Progress float64 `json:"progress"`
			Message  string  `json:"message"`
		}
		if json.Unmarshal([]byte(line), &ev) == nil && ev.Type == "progress" && onProgress != nil {
			onProgress(ev.Progress, ev.Message)
		}
	}

	waitErr := cmd.Wait()
	if ctx.Err() != nil {
		return nil, context.Canceled
	}
	if waitErr != nil {
		return nil, fmt.Errorf("faster-whisper worker failed: %s (%w)", strings.TrimSpace(errBuf.String()), waitErr)
	}
	raw, err := os.ReadFile(outPath)
	if err != nil {
		return nil, fmt.Errorf("worker did not produce segments output: %w", err)
	}
	var segs []models.TranscriptSegment
	if err := json.Unmarshal(raw, &segs); err != nil {
		return nil, err
	}
	if romanize {
		RomanizeSegments(segs)
	}
	return segs, nil
}

func transcribeWhisperCpp(
	ctx context.Context,
	audioPath, track, speaker string,
	cfg config.AppConfig,
	modelPath, rawLang string,
	onProgress ProgressFunc,
) ([]models.TranscriptSegment, error) {
	bin := cfg.STT.WhisperCppBin
	if bin == "" {
		bin = "whisper-cli"
	}
	if _, err := exec.LookPath(bin); err != nil {
		return nil, fmt.Errorf("whisper-cpp binary '%s' not found in PATH", bin)
	}
	mPath := config.ExpandHome(modelPath)
	if mPath == "" {
		mPath = config.ExpandHome(cfg.STT.WhisperCppModelPath)
	}
	whisperLang, romanize, _ := ResolveSTTLanguage(rawLang)
	if whisperLang == "" {
		whisperLang = "auto"
	}
	if onProgress != nil {
		onProgress(0.1, fmt.Sprintf("Running %s on %s...", bin, track))
	}
	tmpDir, err := os.MkdirTemp("", "meetnote_wcpp_*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(tmpDir)
	outPrefix := filepath.Join(tmpDir, "out")
	cmd := exec.CommandContext(ctx, bin,
		"-m", mPath, "-f", audioPath, "-l", whisperLang,
		"-t", fmt.Sprintf("%d", max(1, cfg.STT.CPUThreads)),
		"-oj", "-of", outPrefix,
	)
	if out, err := cmd.CombinedOutput(); err != nil {
		if ctx.Err() != nil {
			return nil, context.Canceled
		}
		return nil, fmt.Errorf("whisper-cpp failed: %s", strings.TrimSpace(string(out)))
	}
	raw, err := os.ReadFile(outPrefix + ".json")
	if err != nil {
		return nil, err
	}
	var parsed struct {
		Transcription []struct {
			Text    string `json:"text"`
			Offsets struct {
				From float64 `json:"from"`
				To   float64 `json:"to"`
			} `json:"offsets"`
		} `json:"transcription"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, err
	}
	segs := make([]models.TranscriptSegment, 0, len(parsed.Transcription))
	for _, it := range parsed.Transcription {
		txt := strings.TrimSpace(it.Text)
		if txt == "" {
			continue
		}
		segs = append(segs, models.TranscriptSegment{
			Start:   it.Offsets.From / 1000.0,
			End:     it.Offsets.To / 1000.0,
			Speaker: speaker,
			Track:   track,
			Text:    txt,
			Words:   []models.WordTimestamp{},
		})
	}
	if romanize {
		RomanizeSegments(segs)
	}
	if onProgress != nil {
		onProgress(1.0, "Finished "+track)
	}
	return segs, nil
}

func transcribeOpenAICompatible(
	ctx context.Context,
	audioPath, track, speaker string,
	cfg config.AppConfig,
	model, rawLang string,
	onProgress ProgressFunc,
) ([]models.TranscriptSegment, error) {
	base := strings.TrimRight(strings.TrimSpace(cfg.STT.APIBaseURL), "/")
	apiKey := config.ResolveSecret(cfg.STT.APIKey, cfg.STT.APIKeyEnv)
	isLocal := strings.Contains(base, "127.0.0.1") || strings.Contains(base, "localhost")
	if apiKey == "" && !isLocal {
		return nil, fmt.Errorf("set %s or stt.api_key", cfg.STT.APIKeyEnv)
	}
	if apiKey == "" {
		apiKey = "local"
	}
	if model == "" {
		model = "whisper-1"
	}
	whisperLang, romanize, prompt := ResolveSTTLanguage(rawLang)
	if onProgress != nil {
		onProgress(0.15, fmt.Sprintf("Uploading %s to %s...", track, base))
	}

	uploadPath := audioPath
	var tmpDir string
	if st, err := os.Stat(audioPath); err == nil && st.Size() > 20*1024*1024 {
		if _, err := exec.LookPath("ffmpeg"); err == nil {
			tmpDir, _ = os.MkdirTemp("", "meetnote_stt_up_*")
			if tmpDir != "" {
				defer os.RemoveAll(tmpDir)
				comp := filepath.Join(tmpDir, track+".ogg")
				if exec.CommandContext(ctx, "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", audioPath, "-c:a", "libopus", "-b:a", "32k", comp).Run() == nil {
					uploadPath = comp
				}
			}
		}
	}

	var body bytes.Buffer
	mw := multipart.NewWriter(&body)
	_ = mw.WriteField("model", model)
	_ = mw.WriteField("response_format", "verbose_json")
	if whisperLang != "" {
		_ = mw.WriteField("language", whisperLang)
	}
	if prompt != "" {
		_ = mw.WriteField("prompt", prompt)
	}
	f, err := os.Open(uploadPath)
	if err != nil {
		return nil, err
	}
	part, err := mw.CreateFormFile("file", filepath.Base(uploadPath))
	if err != nil {
		_ = f.Close()
		return nil, err
	}
	_, _ = io.Copy(part, f)
	_ = f.Close()
	_ = mw.Close()

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/audio/transcriptions", &body)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	req.Header.Set("Authorization", "Bearer "+apiKey)

	client := &http.Client{Timeout: 5 * time.Minute}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	respBytes, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 400 {
		return nil, fmt.Errorf("STT API HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(respBytes)))
	}

	var payload struct {
		Text     string  `json:"text"`
		Duration float64 `json:"duration"`
		Segments []struct {
			Start float64 `json:"start"`
			End   float64 `json:"end"`
			Text  string  `json:"text"`
		} `json:"segments"`
	}
	if err := json.Unmarshal(respBytes, &payload); err != nil {
		return nil, err
	}

	var segs []models.TranscriptSegment
	if len(payload.Segments) > 0 {
		for _, s := range payload.Segments {
			txt := strings.TrimSpace(s.Text)
			if txt == "" {
				continue
			}
			segs = append(segs, models.TranscriptSegment{
				Start: s.Start, End: s.End, Speaker: speaker, Track: track, Text: txt, Words: []models.WordTimestamp{},
			})
		}
	} else if txt := strings.TrimSpace(payload.Text); txt != "" {
		segs = append(segs, models.TranscriptSegment{
			Start: 0, End: payload.Duration, Speaker: speaker, Track: track, Text: txt, Words: []models.WordTimestamp{},
		})
	}
	if romanize {
		RomanizeSegments(segs)
	}
	if onProgress != nil {
		onProgress(1.0, fmt.Sprintf("Received %d segments for %s", len(segs), track))
	}
	return segs, nil
}

// Diarize invokes the on-demand Python diarizer (lightweight / sherpa-onnx / pyannote)
// on the remote system track, returning segments unchanged if provider == "none" or unavailable.
func Diarize(
	ctx context.Context,
	audioPath string,
	segments []models.TranscriptSegment,
	cfg config.AppConfig,
	providerOverride *string,
) []models.TranscriptSegment {
	provider := cfg.Diarization.Provider
	if providerOverride != nil && *providerOverride != "" {
		provider = *providerOverride
	}
	if provider == "" || provider == "none" || len(segments) < 2 {
		return segments
	}
	py := FindPythonBinary(cfg.STT)
	if py == "" {
		return segments
	}

	tmpDir, err := os.MkdirTemp("", "meetnote_diar_*")
	if err != nil {
		return segments
	}
	defer os.RemoveAll(tmpDir)

	inPath := filepath.Join(tmpDir, "in.json")
	outPath := filepath.Join(tmpDir, "out.json")
	cfgPath := filepath.Join(tmpDir, "cfg.json")
	inBytes, _ := json.Marshal(segments)
	cfgBytes, _ := json.Marshal(cfg)
	_ = os.WriteFile(inPath, inBytes, 0o600)
	_ = os.WriteFile(cfgPath, cfgBytes, 0o600)

	script := `
import json, sys
from pathlib import Path
from meetnote.config import AppConfig
from meetnote.models import TranscriptSegment
from meetnote.providers import ProviderHub

audio_p, in_p, out_p, cfg_p, prov_name, base_label = sys.argv[1:7]
cfg = AppConfig.model_validate_json(Path(cfg_p).read_text(encoding="utf-8"))
segs = [TranscriptSegment.model_validate(x) for x in json.loads(Path(in_p).read_text(encoding="utf-8"))]
hub = ProviderHub()
prov = hub.diarization.get(prov_name)
ok, _ = prov.is_available(cfg)
res = prov.diarize(Path(audio_p), segs, config=cfg, base_label=base_label) if ok else segs
Path(out_p).write_text(json.dumps([s.model_dump(mode="json") for s in res]), encoding="utf-8")
`
	cmd := exec.CommandContext(ctx, py, "-c", script, audioPath, inPath, outPath, cfgPath, provider, cfg.Audio.RemoteSpeakerLabel)
	if err := cmd.Run(); err != nil {
		return segments
	}
	raw, err := os.ReadFile(outPath)
	if err != nil {
		return segments
	}
	var out []models.TranscriptSegment
	if err := json.Unmarshal(raw, &out); err != nil || len(out) == 0 {
		return segments
	}
	return out
}

func ListProviders(cfg config.AppConfig) []models.ProviderInfo {
	py := FindPythonBinary(cfg.STT)
	hasPy := py != ""
	pyReason := func(msg string) *string { return &msg }

	_, hasWcppErr := exec.LookPath(cfg.STT.WhisperCppBin)
	wcppOK := hasWcppErr == nil && cfg.STT.WhisperCppModelPath != ""
	var wcppReason *string
	if !wcppOK {
		wcppReason = pyReason("Configure `stt.whisper_cpp_bin` and `stt.whisper_cpp_model_path`")
	}

	sttAPIKey := config.ResolveSecret(cfg.STT.APIKey, cfg.STT.APIKeyEnv)
	sttAPIOK := sttAPIKey != "" || strings.Contains(cfg.STT.APIBaseURL, "127.0.0.1") || strings.Contains(cfg.STT.APIBaseURL, "localhost")
	var sttAPIReason *string
	if !sttAPIOK {
		sttAPIReason = pyReason(fmt.Sprintf("Set `%s` or `stt.api_key`", cfg.STT.APIKeyEnv))
	}

	var fwReason *string
	if !hasPy {
		fwReason = pyReason("Python ML worker not found")
	}

	ollamaOK := checkReachable(cfg.LLM.OllamaBaseURL + "/api/tags")
	var ollamaReason *string
	if !ollamaOK {
		ollamaReason = pyReason("Ollama not reachable at " + cfg.LLM.OllamaBaseURL)
	}

	llmKey := config.ResolveSecret(cfg.LLM.APIKey, cfg.LLM.APIKeyEnv)
	llmOK := llmKey != "" || strings.Contains(cfg.LLM.APIBaseURL, "127.0.0.1") || strings.Contains(cfg.LLM.APIBaseURL, "localhost")
	var llmReason *string
	if !llmOK {
		llmReason = pyReason(fmt.Sprintf("Set `%s` or `llm.api_key`", cfg.LLM.APIKeyEnv))
	}

	anthKey := config.ResolveSecret(cfg.LLM.AnthropicAPIKey, cfg.LLM.AnthropicAPIKeyEnv)
	anthOK := anthKey != ""
	var anthReason *string
	if !anthOK {
		anthReason = pyReason(fmt.Sprintf("Set `%s` or `llm.anthropic_api_key`", cfg.LLM.AnthropicAPIKeyEnv))
	}

	return []models.ProviderInfo{
		{Name: "faster-whisper", Kind: "stt", Description: "Local CTranslate2 Whisper via on-demand Python worker (int8 CPU / CUDA, Silero VAD).", Available: hasPy, Reason: fwReason, Metadata: map[string]any{}},
		{Name: "whisper-cpp", Kind: "stt", Description: "Native whisper.cpp CLI (`whisper-cli`) for ultra-low RAM CPU transcription.", Available: wcppOK, Reason: wcppReason, Metadata: map[string]any{}},
		{Name: "openai-compatible", Kind: "stt", Description: "Native Go HTTP client for OpenAI, Groq Whisper, or local Whisper servers.", Available: sttAPIOK, Reason: sttAPIReason, RequiresAPIKey: true, Metadata: map[string]any{}},

		{Name: "none", Kind: "diarization", Description: "Dual-track separation only ('Me' from mic vs 'Remote' from speaker). Fastest.", Available: true, Metadata: map[string]any{}},
		{Name: "lightweight", Kind: "diarization", Description: "Fast CPU MFCC + Pitch + Auto-K diarizer on the remote track (no PyTorch).", Available: hasPy, Reason: fwReason, Metadata: map[string]any{}},
		{Name: "sherpa-onnx", Kind: "diarization", Description: "Fast CPU neural speaker embeddings via sherpa-onnx (~30 MB ONNX, no PyTorch).", Available: hasPy, Reason: fwReason, Metadata: map[string]any{}},
		{Name: "pyannote", Kind: "diarization", Description: "Neural speaker diarization via pyannote.audio (requires HF_TOKEN).", Available: hasPy && config.ResolveSecret(cfg.Diarization.HFToken, cfg.Diarization.HFTokenEnv) != "", Reason: pyReason("Install pyannote and set HF_TOKEN"), RequiresAPIKey: true, Metadata: map[string]any{}},

		{Name: "none", Kind: "llm", Description: "Transcript-only / MCP Agent mode — skip direct LLM so your MCP agent writes notes.", Available: true, Metadata: map[string]any{}},
		{Name: "ollama", Kind: "llm", Description: "Local Ollama server (native Go HTTP client, 100% private).", Available: ollamaOK, Reason: ollamaReason, Metadata: map[string]any{}},
		{Name: "openai-compatible", Kind: "llm", Description: "Native Go client for OpenAI, Gemini, Groq, OpenRouter, LM Studio.", Available: llmOK, Reason: llmReason, RequiresAPIKey: true, Metadata: map[string]any{}},
		{Name: "anthropic", Kind: "llm", Description: "Native Go client for Anthropic Claude Messages API.", Available: anthOK, Reason: anthReason, RequiresAPIKey: true, Metadata: map[string]any{}},
	}
}

func checkReachable(url string) bool {
	c := &http.Client{Timeout: 400 * time.Millisecond}
	resp, err := c.Get(url)
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	return resp.StatusCode < 500
}
