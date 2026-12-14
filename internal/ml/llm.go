package ml

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
)

const notesSystemPrompt = `You are a precision meeting analyst. Return ONLY valid JSON matching:
{
  "overview": "string",
  "topics": [{"title": "string", "start_time": "MM:SS", "end_time": "MM:SS", "summary": "string", "key_points": ["string"], "speakers": ["string"]}],
  "decisions": [{"decision": "string", "timestamp": "MM:SS", "rationale": "string", "decided_by": ["string"]}],
  "action_items": [{"task": "string", "owner": "string", "deadline": null, "timestamp": "MM:SS", "status": "open"}],
  "open_questions": [{"question": "string", "timestamp": "MM:SS", "context": "string"}]
}
Be thorough and preserve exact timestamps from the transcript.`

func FormatTranscriptForLLM(segs []models.TranscriptSegment) string {
	var b strings.Builder
	for _, s := range segs {
		fmt.Fprintf(&b, "[%s] %s: %s\n", models.FormatTimestamp(s.Start), s.Speaker, s.Text)
	}
	return b.String()
}

func FormatBookmarksForLLM(bookmarks []models.Bookmark) string {
	if len(bookmarks) == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString("User-marked important moments (pay special attention to these):\n")
	for _, bm := range bookmarks {
		lbl := strings.TrimSpace(bm.Label)
		if lbl == "" {
			lbl = "Bookmarked moment"
		}
		fmt.Fprintf(&b, "- [%s] %s\n", models.FormatTimestamp(bm.TimestampSeconds), lbl)
	}
	return b.String()
}

// ExtractNotes invokes the configured LLM provider natively via Go net/http.
func ExtractNotes(
	ctx context.Context,
	title string,
	segs []models.TranscriptSegment,
	bookmarks []models.Bookmark,
	cfg config.AppConfig,
	providerOverride, modelOverride, extraInstructions *string,
) (*models.MeetingNotes, error) {
	provider := cfg.LLM.Provider
	if providerOverride != nil && *providerOverride != "" {
		provider = *providerOverride
	}
	if provider == "" || provider == "none" {
		return nil, nil
	}
	model := cfg.LLM.Model
	if modelOverride != nil && *modelOverride != "" {
		model = *modelOverride
	}

	var userPrompt strings.Builder
	fmt.Fprintf(&userPrompt, "Meeting Title: %s\n\n", title)
	if bm := FormatBookmarksForLLM(bookmarks); bm != "" {
		userPrompt.WriteString(bm + "\n")
	}
	if extraInstructions != nil && strings.TrimSpace(*extraInstructions) != "" {
		fmt.Fprintf(&userPrompt, "Extra instructions: %s\n\n", strings.TrimSpace(*extraInstructions))
	}
	userPrompt.WriteString("Verbatim Timestamped Transcript:\n")
	userPrompt.WriteString(FormatTranscriptForLLM(segs))

	var rawText string
	var err error
	switch provider {
	case "ollama":
		rawText, err = callOllama(ctx, cfg.LLM.OllamaBaseURL, model, userPrompt.String(), cfg.LLM.Temperature)
	case "openai-compatible":
		key := config.ResolveSecret(cfg.LLM.APIKey, cfg.LLM.APIKeyEnv)
		rawText, err = callOpenAIChat(ctx, cfg.LLM.APIBaseURL, key, model, userPrompt.String(), cfg.LLM.Temperature)
	case "anthropic":
		key := config.ResolveSecret(cfg.LLM.AnthropicAPIKey, cfg.LLM.AnthropicAPIKeyEnv)
		rawText, err = callAnthropic(ctx, key, model, userPrompt.String(), cfg.LLM.Temperature)
	default:
		return nil, fmt.Errorf("unsupported LLM provider: %s", provider)
	}
	if err != nil {
		return nil, err
	}

	notes := parseNotesResponse(rawText, provider+"/"+model)
	return &notes, nil
}

func callOllama(ctx context.Context, baseURL, model, prompt string, temp float64) (string, error) {
	body := map[string]any{
		"model":  model,
		"stream": false,
		"format": "json",
		"options": map[string]any{
			"temperature": temp,
		},
		"messages": []map[string]string{
			{"role": "system", "content": notesSystemPrompt},
			{"role": "user", "content": prompt},
		},
	}
	raw, _ := json.Marshal(body)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(baseURL, "/")+"/api/chat", bytes.NewReader(raw))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := (&http.Client{Timeout: 5 * time.Minute}).Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 400 {
		return "", fmt.Errorf("ollama HTTP %d: %s", resp.StatusCode, string(b))
	}
	var out struct {
		Message struct {
			Content string `json:"content"`
		} `json:"message"`
	}
	if err := json.Unmarshal(b, &out); err != nil {
		return "", err
	}
	return out.Message.Content, nil
}

func callOpenAIChat(ctx context.Context, baseURL, apiKey, model, prompt string, temp float64) (string, error) {
	body := map[string]any{
		"model":       model,
		"temperature": temp,
		"messages": []map[string]string{
			{"role": "system", "content": notesSystemPrompt},
			{"role": "user", "content": prompt},
		},
	}
	raw, _ := json.Marshal(body)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(baseURL, "/")+"/chat/completions", bytes.NewReader(raw))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Minute}).Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 400 {
		return "", fmt.Errorf("openai-compatible HTTP %d: %s", resp.StatusCode, string(b))
	}
	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(b, &out); err != nil || len(out.Choices) == 0 {
		return "", fmt.Errorf("invalid LLM response: %v", err)
	}
	return out.Choices[0].Message.Content, nil
}

func callAnthropic(ctx context.Context, apiKey, model, prompt string, temp float64) (string, error) {
	body := map[string]any{
		"model":       model,
		"max_tokens":  4096,
		"temperature": temp,
		"system":      notesSystemPrompt,
		"messages":    []map[string]string{{"role": "user", "content": prompt}},
	}
	raw, _ := json.Marshal(body)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "https://api.anthropic.com/v1/messages", bytes.NewReader(raw))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("x-api-key", apiKey)
	req.Header.Set("anthropic-version", "2023-06-01")
	resp, err := (&http.Client{Timeout: 5 * time.Minute}).Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	if resp.StatusCode >= 400 {
		return "", fmt.Errorf("anthropic HTTP %d: %s", resp.StatusCode, string(b))
	}
	var out struct {
		Content []struct {
			Text string `json:"text"`
		} `json:"content"`
	}
	if err := json.Unmarshal(b, &out); err != nil || len(out.Content) == 0 {
		return "", fmt.Errorf("invalid anthropic response: %v", err)
	}
	return out.Content[0].Text, nil
}

func parseNotesResponse(raw, generatedBy string) models.MeetingNotes {
	cleaned := strings.TrimSpace(raw)
	if idx := strings.Index(cleaned, "{"); idx >= 0 {
		if end := strings.LastIndex(cleaned, "}"); end > idx {
			cleaned = cleaned[idx : end+1]
		}
	}
	var notes models.MeetingNotes
	if err := json.Unmarshal([]byte(cleaned), &notes); err == nil &&
		(notes.Overview != "" || len(notes.Decisions) > 0 || len(notes.Topics) > 0 || len(notes.ActionItems) > 0) {
		notes.GeneratedBy = generatedBy
		notes.GeneratedAt = models.UTCNow()
		return notes
	}
	r := raw
	return models.MeetingNotes{
		RawMarkdown: &r,
		GeneratedBy: generatedBy,
		GeneratedAt: models.UTCNow(),
	}
}
