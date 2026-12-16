// Package config loads and persists MeetNote's TOML configuration
// (~/.config/meetnote/config.toml), 100% compatible with existing configs.
package config

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/BurntSushi/toml"
)

type ServerConfig struct {
	Host string `toml:"host" json:"host"`
	Port int    `toml:"port" json:"port"`
}

type AudioConfig struct {
	MicDevice                    string `toml:"mic_device" json:"mic_device"`
	SystemDevice                 string `toml:"system_device" json:"system_device"`
	SampleRate                   int    `toml:"sample_rate" json:"sample_rate"`
	Channels                     int    `toml:"channels" json:"channels"`
	GenerateMixedOpus            bool   `toml:"generate_mixed_opus" json:"generate_mixed_opus"`
	ArchiveWAVAfterTranscription bool   `toml:"archive_wav_after_transcription" json:"archive_wav_after_transcription"`
	Notify                       bool   `toml:"notify" json:"notify"`
	BleedDedup                   bool   `toml:"bleed_dedup" json:"bleed_dedup"`
	UserSpeakerLabel             string `toml:"user_speaker_label" json:"user_speaker_label"`
	RemoteSpeakerLabel           string `toml:"remote_speaker_label" json:"remote_speaker_label"`
}

type STTConfig struct {
	Provider            string `toml:"provider" json:"provider"`
	Model               string `toml:"model" json:"model"`
	Language            string `toml:"language" json:"language"`
	Device              string `toml:"device" json:"device"`
	ComputeType         string `toml:"compute_type" json:"compute_type"`
	CPUThreads          int    `toml:"cpu_threads" json:"cpu_threads"`
	VADFilter           bool   `toml:"vad_filter" json:"vad_filter"`
	IsolateSubprocess   bool   `toml:"isolate_subprocess" json:"isolate_subprocess"`
	LowPriority         bool   `toml:"low_priority" json:"low_priority"`
	LocalFilesOnly      bool   `toml:"local_files_only" json:"local_files_only"`
	PythonBin           string `toml:"python_bin" json:"python_bin"`
	WhisperCppBin       string `toml:"whisper_cpp_bin" json:"whisper_cpp_bin"`
	WhisperCppModelPath string `toml:"whisper_cpp_model_path" json:"whisper_cpp_model_path"`
	APIBaseURL          string `toml:"api_base_url" json:"api_base_url"`
	APIKeyEnv           string `toml:"api_key_env" json:"api_key_env"`
	APIKey              string `toml:"api_key" json:"api_key"`
}

type DiarizationConfig struct {
	Provider               string  `toml:"provider" json:"provider"`
	MinSpeakers            int     `toml:"min_speakers" json:"min_speakers"`
	MaxSpeakers            int     `toml:"max_speakers" json:"max_speakers"`
	ONNXEmbeddingModelPath string  `toml:"onnx_embedding_model_path" json:"onnx_embedding_model_path"`
	HFTokenEnv             string  `toml:"hf_token_env" json:"hf_token_env"`
	HFToken                string  `toml:"hf_token" json:"hf_token"`
	VoiceprintEnabled      bool    `toml:"voiceprint_enabled" json:"voiceprint_enabled"`
	VoiceprintThreshold    float64 `toml:"voiceprint_threshold" json:"voiceprint_threshold"`
}

type LLMConfig struct {
	Provider           string            `toml:"provider" json:"provider"`
	Model              string            `toml:"model" json:"model"`
	OllamaBaseURL      string            `toml:"ollama_base_url" json:"ollama_base_url"`
	APIBaseURL         string            `toml:"api_base_url" json:"api_base_url"`
	APIKeyEnv          string            `toml:"api_key_env" json:"api_key_env"`
	APIKey             string            `toml:"api_key" json:"api_key"`
	AnthropicAPIKeyEnv string            `toml:"anthropic_api_key_env" json:"anthropic_api_key_env"`
	AnthropicAPIKey    string            `toml:"anthropic_api_key" json:"anthropic_api_key"`
	MCPCommand         []string          `toml:"mcp_command" json:"mcp_command"`
	MCPToolName        string            `toml:"mcp_tool_name" json:"mcp_tool_name"`
	MCPArgsTemplate    map[string]string `toml:"mcp_args_template" json:"mcp_args_template"`
	MaxChunkChars      int               `toml:"max_chunk_chars" json:"max_chunk_chars"`
	Temperature        float64           `toml:"temperature" json:"temperature"`
}

type ProcessingConfig struct {
	AutoProcessOnStop  bool `toml:"auto_process_on_stop" json:"auto_process_on_stop"`
	AutoTranscribeOnly bool `toml:"auto_transcribe_only" json:"auto_transcribe_only"`
}

type HotkeyConfig struct {
	ToggleRecording string `toml:"toggle_recording" json:"toggle_recording"`
	OpenUI          string `toml:"open_ui" json:"open_ui"`
	Bookmark        string `toml:"bookmark" json:"bookmark"`
	TogglePause     string `toml:"toggle_pause" json:"toggle_pause"`
}

type CustomDetectorRuleConfig struct {
	Provider     string   `toml:"provider" json:"provider"`
	CIDRs        []string `toml:"cidrs" json:"cidrs"`
	PortRanges   [][]int  `toml:"port_ranges" json:"port_ranges"`
	ProcessHints []string `toml:"process_hints" json:"process_hints"`
}

type DetectorConfig struct {
	Enabled                 bool                       `toml:"enabled" json:"enabled"`
	Mode                    string                     `toml:"mode" json:"mode"` // prompt | auto_record | passive | off
	PollIntervalSeconds     float64                    `toml:"poll_interval_seconds" json:"poll_interval_seconds"`
	IdlePollIntervalSeconds float64                    `toml:"idle_poll_interval_seconds" json:"idle_poll_interval_seconds"`
	EventDriven             bool                       `toml:"event_driven" json:"event_driven"`
	EnterDebounceSeconds    float64                    `toml:"enter_debounce_seconds" json:"enter_debounce_seconds"`
	ExitDebounceSeconds     float64                    `toml:"exit_debounce_seconds" json:"exit_debounce_seconds"`
	PromptTimeoutSeconds    int                        `toml:"prompt_timeout_seconds" json:"prompt_timeout_seconds"`
	OnMeetingEnd            string                     `toml:"on_meeting_end" json:"on_meeting_end"` // auto_stop | prompt | notify | ignore
	AutoStopOnMeetingEnd    bool                       `toml:"auto_stop_on_meeting_end" json:"auto_stop_on_meeting_end"`
	EnableMediaFallback     bool                       `toml:"enable_media_fallback" json:"enable_media_fallback"`
	FusionThreshold         float64                    `toml:"fusion_threshold" json:"fusion_threshold"`
	CustomRules             []CustomDetectorRuleConfig `toml:"custom_rules" json:"custom_rules"`
}

type HubConfig struct {
	URL                string `toml:"url" json:"url"`
	APIToken           string `toml:"api_token" json:"api_token"`
	APITokenEnv        string `toml:"api_token_env" json:"api_token_env"`
	ExportAudioBitrate string `toml:"export_audio_bitrate" json:"export_audio_bitrate"`
}

type AppConfig struct {
	DataDir     string            `toml:"data_dir" json:"data_dir"`
	Server      ServerConfig      `toml:"server" json:"server"`
	Audio       AudioConfig       `toml:"audio" json:"audio"`
	STT         STTConfig         `toml:"stt" json:"stt"`
	Diarization DiarizationConfig `toml:"diarization" json:"diarization"`
	LLM         LLMConfig         `toml:"llm" json:"llm"`
	Processing  ProcessingConfig  `toml:"processing" json:"processing"`
	Hotkey      HotkeyConfig      `toml:"hotkey" json:"hotkey"`
	Detector    DetectorConfig    `toml:"detector" json:"detector"`
	Hub         HubConfig         `toml:"hub" json:"hub"`
}

func (c AppConfig) ServerURL() string {
	return fmt.Sprintf("http://%s:%d", c.Server.Host, c.Server.Port)
}

func (c AppConfig) DataPath() string {
	return ExpandHome(c.DataDir)
}

func ExpandHome(p string) string {
	if strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			return filepath.Join(home, p[2:])
		}
	}
	return p
}

func DefaultConfigPath() string {
	if env := os.Getenv("MEETNOTE_CONFIG"); env != "" {
		return ExpandHome(env)
	}
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, "Library", "Application Support", "MeetNote", "config.toml")
	case "windows":
		if appData := os.Getenv("APPDATA"); appData != "" {
			return filepath.Join(appData, "MeetNote", "config.toml")
		}
		return filepath.Join(home, "AppData", "Roaming", "MeetNote", "config.toml")
	default:
		if xdg := os.Getenv("XDG_CONFIG_HOME"); xdg != "" {
			return filepath.Join(xdg, "meetnote", "config.toml")
		}
		return filepath.Join(home, ".config", "meetnote", "config.toml")
	}
}

func DefaultDataDir() string {
	if env := os.Getenv("MEETNOTE_DATA_DIR"); env != "" {
		return ExpandHome(env)
	}
	home, _ := os.UserHomeDir()
	switch runtime.GOOS {
	case "darwin":
		return filepath.Join(home, "Library", "Application Support", "MeetNote", "data")
	case "windows":
		if local := os.Getenv("LOCALAPPDATA"); local != "" {
			return filepath.Join(local, "MeetNote", "data")
		}
		return filepath.Join(home, "AppData", "Local", "MeetNote", "data")
	default:
		if xdg := os.Getenv("XDG_DATA_HOME"); xdg != "" {
			return filepath.Join(xdg, "meetnote")
		}
		return filepath.Join(home, ".local", "share", "meetnote")
	}
}

func DefaultConfig() AppConfig {
	prefix := "<alt>+<shift>"
	if runtime.GOOS == "windows" {
		prefix = "<ctrl>+<alt>"
	}
	return AppConfig{
		DataDir: DefaultDataDir(),
		Server:  ServerConfig{Host: "127.0.0.1", Port: 8765},
		Audio: AudioConfig{
			MicDevice:          "default",
			SystemDevice:       "default",
			SampleRate:         16000,
			Channels:           1,
			GenerateMixedOpus:  true,
			Notify:             true,
			BleedDedup:         true,
			UserSpeakerLabel:   "Me",
			RemoteSpeakerLabel: "Remote",
		},
		STT: STTConfig{
			Provider:          "faster-whisper",
			Model:             "large-v3-turbo",
			Language:          "hinglish",
			Device:            "cpu",
			ComputeType:       "int8",
			CPUThreads:        4,
			VADFilter:         true,
			IsolateSubprocess: true,
			LowPriority:       true,
			WhisperCppBin:     "whisper-cli",
			APIBaseURL:        "https://api.openai.com/v1",
			APIKeyEnv:         "OPENAI_API_KEY",
		},
		Diarization: DiarizationConfig{
			Provider:            "lightweight",
			MinSpeakers:         1,
			MaxSpeakers:         6,
			HFTokenEnv:          "HF_TOKEN",
			VoiceprintEnabled:   true,
			VoiceprintThreshold: 0.86,
		},
		LLM: LLMConfig{
			Provider:           "none",
			Model:              "qwen2.5:3b",
			OllamaBaseURL:      "http://127.0.0.1:11434",
			APIBaseURL:         "https://api.openai.com/v1",
			APIKeyEnv:          "OPENAI_API_KEY",
			AnthropicAPIKeyEnv: "ANTHROPIC_API_KEY",
			MCPCommand:         []string{},
			MCPArgsTemplate:    map[string]string{},
			MaxChunkChars:      14000,
			Temperature:        0.2,
		},
		Processing: ProcessingConfig{
			AutoProcessOnStop:  false,
			AutoTranscribeOnly: true,
		},
		Hotkey: HotkeyConfig{
			ToggleRecording: prefix + "+r",
			OpenUI:          prefix + "+m",
			Bookmark:        prefix + "+b",
			TogglePause:     prefix + "+p",
		},
		Detector: DetectorConfig{
			Enabled:                 true,
			Mode:                    "prompt",
			PollIntervalSeconds:     1.5,
			IdlePollIntervalSeconds: 3.0,
			EventDriven:             true,
			EnterDebounceSeconds:    2.0,
			ExitDebounceSeconds:     10.0,
			PromptTimeoutSeconds:    25,
			OnMeetingEnd:            "auto_stop",
			AutoStopOnMeetingEnd:    true,
			EnableMediaFallback:     true,
			FusionThreshold:         0.80,
			CustomRules:             []CustomDetectorRuleConfig{},
		},
		Hub: HubConfig{
			APITokenEnv:        "MEETNOTE_HUB_TOKEN",
			ExportAudioBitrate: "24k",
		},
	}
}

func ResolveSecret(inlineValue, envVar string) string {
	if s := strings.TrimSpace(inlineValue); s != "" {
		return s
	}
	if envVar != "" {
		return strings.TrimSpace(os.Getenv(envVar))
	}
	return ""
}

type Manager struct {
	Path string
}

func NewManager(path string) *Manager {
	if path == "" {
		path = DefaultConfigPath()
	}
	return &Manager{Path: ExpandHome(path)}
}

func (m *Manager) Load() AppConfig {
	cfg := DefaultConfig()
	data, err := os.ReadFile(m.Path)
	if err != nil {
		return cfg
	}
	_, _ = toml.Decode(string(data), &cfg)
	if cfg.Server.Host == "" {
		cfg.Server.Host = "127.0.0.1"
	}
	if cfg.Server.Port == 0 {
		cfg.Server.Port = 8765
	}
	if cfg.Detector.FusionThreshold <= 0 {
		cfg.Detector.FusionThreshold = 0.80
	}
	if cfg.Detector.CustomRules == nil {
		cfg.Detector.CustomRules = []CustomDetectorRuleConfig{}
	}
	if cfg.LLM.MCPCommand == nil {
		cfg.LLM.MCPCommand = []string{}
	}
	if cfg.LLM.MCPArgsTemplate == nil {
		cfg.LLM.MCPArgsTemplate = map[string]string{}
	}
	return cfg
}

func (m *Manager) Save(cfg AppConfig) (AppConfig, error) {
	if err := os.MkdirAll(filepath.Dir(m.Path), 0o755); err != nil {
		return cfg, err
	}
	var buf bytes.Buffer
	if err := toml.NewEncoder(&buf).Encode(cfg); err != nil {
		return cfg, err
	}
	if err := os.WriteFile(m.Path, buf.Bytes(), 0o644); err != nil {
		return cfg, err
	}
	return cfg, nil
}

func (m *Manager) EnsureExists() (AppConfig, error) {
	if _, err := os.Stat(m.Path); os.IsNotExist(err) {
		return m.Save(DefaultConfig())
	}
	return m.Load(), nil
}
