// Package models defines core JSON/storage schemas shared across MeetNote's
// Go daemon, CLI, Web GUI, and MCP server (100% compatible with MeetNote v0.2).
package models

import (
	"fmt"
	"math"
	"time"
)

type MeetingStatus string

const (
	StatusRecording   MeetingStatus = "recording"
	StatusRecorded    MeetingStatus = "recorded"
	StatusProcessing  MeetingStatus = "processing"
	StatusTranscribed MeetingStatus = "transcribed"
	StatusCompleted   MeetingStatus = "completed"
	StatusFailed      MeetingStatus = "failed"
)

func UTCNow() time.Time {
	return time.Now().UTC()
}

// FormatTimestamp renders seconds as MM:SS or HH:MM:SS.
func FormatTimestamp(seconds float64) string {
	total := int(math.Max(0, math.Round(seconds)))
	h := total / 3600
	m := (total % 3600) / 60
	s := total % 60
	if h > 0 {
		return fmt.Sprintf("%02d:%02d:%02d", h, m, s)
	}
	return fmt.Sprintf("%02d:%02d", m, s)
}

// FormatSRTTimestamp renders seconds as HH:MM:SS,mmm for SubRip subtitles.
func FormatSRTTimestamp(seconds float64) string {
	msTotal := int(math.Max(0, math.Round(seconds*1000)))
	h := msTotal / 3600000
	rem := msTotal % 3600000
	m := rem / 60000
	rem %= 60000
	s := rem / 1000
	ms := rem % 1000
	return fmt.Sprintf("%02d:%02d:%02d,%03d", h, m, s, ms)
}

type AudioDevice struct {
	Name        string `json:"name"`
	Description string `json:"description"`
	Kind        string `json:"kind"` // "source" | "monitor"
	IsDefault   bool   `json:"is_default"`
	State       string `json:"state"`
}

type AudioFiles struct {
	MicPath    *string `json:"mic_path"`
	SystemPath *string `json:"system_path"`
	MixedPath  *string `json:"mixed_path"`
}

type WordTimestamp struct {
	Start       float64  `json:"start"`
	End         float64  `json:"end"`
	Word        string   `json:"word"`
	Probability *float64 `json:"probability,omitempty"`
}

type TranscriptSegment struct {
	Start      float64         `json:"start"`
	End        float64         `json:"end"`
	Speaker    string          `json:"speaker"`
	Track      string          `json:"track"` // "mic" | "system" | "mixed"
	Text       string          `json:"text"`
	Confidence *float64        `json:"confidence,omitempty"`
	Words      []WordTimestamp `json:"words"`
}

type DecisionItem struct {
	Decision  string   `json:"decision"`
	Timestamp string   `json:"timestamp"`
	Rationale string   `json:"rationale"`
	DecidedBy []string `json:"decided_by"`
}

type ActionItem struct {
	Task      string  `json:"task"`
	Owner     string  `json:"owner"`
	Deadline  *string `json:"deadline"`
	Timestamp string  `json:"timestamp"`
	Status    string  `json:"status"` // "open" | "done"
}

type TopicBreakdown struct {
	Title     string   `json:"title"`
	StartTime string   `json:"start_time"`
	EndTime   string   `json:"end_time"`
	Summary   string   `json:"summary"`
	KeyPoints []string `json:"key_points"`
	Speakers  []string `json:"speakers"`
}

type OpenQuestion struct {
	Question  string `json:"question"`
	Timestamp string `json:"timestamp"`
	Context   string `json:"context"`
}

type Bookmark struct {
	ID               string    `json:"id"`
	TimestampSeconds float64   `json:"timestamp_seconds"`
	Label            string    `json:"label"`
	CreatedAt        time.Time `json:"created_at"`
}

type MeetingNotes struct {
	Overview      string           `json:"overview"`
	Topics        []TopicBreakdown `json:"topics"`
	Decisions     []DecisionItem   `json:"decisions"`
	ActionItems   []ActionItem     `json:"action_items"`
	OpenQuestions []OpenQuestion   `json:"open_questions"`
	RawMarkdown   *string          `json:"raw_markdown"`
	GeneratedBy   string           `json:"generated_by"`
	GeneratedAt   time.Time        `json:"generated_at"`
}

type Meeting struct {
	ID                  string            `json:"id"`
	Title               string            `json:"title"`
	CreatedAt           time.Time         `json:"created_at"`
	EndedAt             *time.Time        `json:"ended_at"`
	DurationSeconds     float64           `json:"duration_seconds"`
	Status              MeetingStatus     `json:"status"`
	Directory           string            `json:"directory"`
	Audio               AudioFiles        `json:"audio"`
	MicDevice           *string           `json:"mic_device"`
	SystemDevice        *string           `json:"system_device"`
	STTProvider         *string           `json:"stt_provider"`
	DiarizationProvider *string           `json:"diarization_provider"`
	LLMProvider         *string           `json:"llm_provider"`
	SpeakerMap          map[string]string `json:"speaker_map"`
	SegmentCount        int               `json:"segment_count"`
	DecisionCount       int               `json:"decision_count"`
	ActionItemCount     int               `json:"action_item_count"`
	ErrorMessage        *string           `json:"error_message"`
	Tags                []string          `json:"tags"`
	Bookmarks           []Bookmark        `json:"bookmarks"`
}

type MeetingDetail struct {
	Meeting    Meeting             `json:"meeting"`
	Transcript []TranscriptSegment `json:"transcript"`
	Notes      *MeetingNotes       `json:"notes"`
	Progress   *ProcessingProgress `json:"progress,omitempty"`
}

type RecordingStatus struct {
	IsRecording    bool       `json:"is_recording"`
	IsPaused       bool       `json:"is_paused"`
	MeetingID      *string    `json:"meeting_id"`
	Title          *string    `json:"title"`
	StartedAt      *time.Time `json:"started_at"`
	ElapsedSeconds float64    `json:"elapsed_seconds"`
	MicDevice      *string    `json:"mic_device"`
	SystemDevice   *string    `json:"system_device"`
}

type ProcessingProgress struct {
	MeetingID string  `json:"meeting_id"`
	Stage     string  `json:"stage"`
	Progress  float64 `json:"progress"`
	Message   string  `json:"message"`
	Error     *string `json:"error"`
}

type SearchResult struct {
	MeetingID    string    `json:"meeting_id"`
	MeetingTitle string    `json:"meeting_title"`
	CreatedAt    time.Time `json:"created_at"`
	MatchType    string    `json:"match_type"`
	Snippet      string    `json:"snippet"`
	Timestamp    *string   `json:"timestamp"`
	Speaker      *string   `json:"speaker"`
}

type SpeakerStats struct {
	Speaker         string  `json:"speaker"`
	SegmentCount    int     `json:"segment_count"`
	WordCount       int     `json:"word_count"`
	SpeakingSeconds float64 `json:"speaking_seconds"`
	SharePercent    float64 `json:"share_percent"`
}

type CrossMeetingActionItem struct {
	MeetingID    string    `json:"meeting_id"`
	MeetingTitle string    `json:"meeting_title"`
	CreatedAt    time.Time `json:"created_at"`
	Index        int       `json:"index"`
	Task         string    `json:"task"`
	Owner        string    `json:"owner"`
	Deadline     *string   `json:"deadline"`
	Timestamp    string    `json:"timestamp"`
	Status       string    `json:"status"`
}

type CrossMeetingDecision struct {
	MeetingID    string    `json:"meeting_id"`
	MeetingTitle string    `json:"meeting_title"`
	CreatedAt    time.Time `json:"created_at"`
	Decision     string    `json:"decision"`
	Timestamp    string    `json:"timestamp"`
	Rationale    string    `json:"rationale"`
	DecidedBy    []string  `json:"decided_by"`
}

type ProviderInfo struct {
	Name           string         `json:"name"`
	Kind           string         `json:"kind"` // "stt" | "diarization" | "llm"
	Description    string         `json:"description"`
	Available      bool           `json:"available"`
	Reason         *string        `json:"reason"`
	RequiresAPIKey bool           `json:"requires_api_key"`
	Metadata       map[string]any `json:"metadata"`
}

// Request payloads matching REST API & MCP contracts.

type ProcessRequest struct {
	STTProvider         *string `json:"stt_provider,omitempty"`
	STTModel            *string `json:"stt_model,omitempty"`
	Language            *string `json:"language,omitempty"`
	DiarizationProvider *string `json:"diarization_provider,omitempty"`
	LLMProvider         *string `json:"llm_provider,omitempty"`
	LLMModel            *string `json:"llm_model,omitempty"`
	SkipSTT             bool    `json:"skip_stt"`
	SkipLLM             bool    `json:"skip_llm"`
	SkipMic             bool    `json:"skip_mic"`
	ExtraInstructions   *string `json:"extra_instructions,omitempty"`
}

type SaveNotesRequest struct {
	Notes       *MeetingNotes `json:"notes,omitempty"`
	Markdown    *string       `json:"markdown,omitempty"`
	GeneratedBy string        `json:"generated_by"`
}

type StartRecordingRequest struct {
	Title        *string  `json:"title,omitempty"`
	MicDevice    *string  `json:"mic_device,omitempty"`
	SystemDevice *string  `json:"system_device,omitempty"`
	SkipMic      bool     `json:"skip_mic"`
	Tags         []string `json:"tags,omitempty"`
}

type StopRecordingRequest struct {
	AutoProcess *bool `json:"auto_process,omitempty"`
	SkipLLM     bool  `json:"skip_llm"`
}

type RenameSpeakerRequest struct {
	OldLabel string `json:"old_label"`
	NewLabel string `json:"new_label"`
}

type UpdateMeetingRequest struct {
	Title *string  `json:"title,omitempty"`
	Tags  []string `json:"tags,omitempty"`
}

type AddBookmarkRequest struct {
	Label            string   `json:"label"`
	TimestampSeconds *float64 `json:"timestamp_seconds,omitempty"`
}

type ImportPathRequest struct {
	FilePath string   `json:"file_path"`
	Title    *string  `json:"title,omitempty"`
	Track    string   `json:"track"`
	Tags     []string `json:"tags,omitempty"`
}

type SetSTTModelRequest struct {
	Model    string  `json:"model"`
	Language *string `json:"language,omitempty"`
	Provider *string `json:"provider,omitempty"`
}

type BrowserRTCSignalRequest struct {
	Active   bool    `json:"active"`
	Origin   string  `json:"origin"`
	Provider *string `json:"provider,omitempty"`
	HasAudio bool    `json:"has_audio"`
	HasVideo bool    `json:"has_video"`
	ICEState string  `json:"ice_state"`
}

type Voiceprint struct {
	Name          string    `json:"name"`
	Backend       string    `json:"backend"`
	Embedding     []float64 `json:"-"`
	SampleSeconds float64   `json:"sample_seconds"`
	SampleCount   int       `json:"sample_count"`
	UpdatedAt     time.Time `json:"updated_at"`
}
