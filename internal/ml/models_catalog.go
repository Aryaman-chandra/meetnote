// Package ml bridges MeetNote's compiled Go core with on-demand Python ML
// workers (faster-whisper + diarization), native Go Hinglish transliteration,
// and native Go HTTP clients for cloud STT and LLMs.
package ml

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"

	"github.com/Aryaman-chandra/meetnote/internal/config"
)

type STTModelPreset struct {
	ID           string `json:"id"`
	Label        string `json:"label"`
	Multilingual bool   `json:"multilingual"`
	Size         string `json:"size"`
	Repo         string `json:"-"`
}

var STTModelPresets = []STTModelPreset{
	{ID: "large-v3-turbo", Label: "Large v3 Turbo — Best Hindi / Hinglish / Multilingual", Multilingual: true, Size: "~1.6 GB", Repo: "mobiuslabsgmbh/faster-whisper-large-v3-turbo"},
	{ID: "small", Label: "Small — Fast Multilingual (Hindi / Hinglish / English)", Multilingual: true, Size: "~480 MB", Repo: "Systran/faster-whisper-small"},
	{ID: "medium", Label: "Medium — High-Accuracy Multilingual", Multilingual: true, Size: "~1.5 GB", Repo: "Systran/faster-whisper-medium"},
	{ID: "base.en", Label: "Base (EN) — Fastest English-Only", Multilingual: false, Size: "~145 MB", Repo: "Systran/faster-whisper-base.en"},
	{ID: "small.en", Label: "Small (EN) — Balanced English-Only", Multilingual: false, Size: "~480 MB", Repo: "Systran/faster-whisper-small.en"},
	{ID: "tiny.en", Label: "Tiny (EN) — Ultra-Fast English-Only", Multilingual: false, Size: "~75 MB", Repo: "Systran/faster-whisper-tiny.en"},
}

var fasterWhisperRepos = map[string]string{
	"tiny.en":        "Systran/faster-whisper-tiny.en",
	"tiny":           "Systran/faster-whisper-tiny",
	"base.en":        "Systran/faster-whisper-base.en",
	"base":           "Systran/faster-whisper-base",
	"small.en":       "Systran/faster-whisper-small.en",
	"small":          "Systran/faster-whisper-small",
	"medium.en":      "Systran/faster-whisper-medium.en",
	"medium":         "Systran/faster-whisper-medium",
	"large-v1":       "Systran/faster-whisper-large-v1",
	"large-v2":       "Systran/faster-whisper-large-v2",
	"large-v3":       "Systran/faster-whisper-large-v3",
	"large":          "Systran/faster-whisper-large-v3",
	"large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
	"turbo":          "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
}

func hfHubCacheDir() string {
	if v := os.Getenv("HF_HUB_CACHE"); v != "" {
		return config.ExpandHome(v)
	}
	if v := os.Getenv("HF_HOME"); v != "" {
		return filepath.Join(config.ExpandHome(v), "hub")
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".cache", "huggingface", "hub")
}

func IsSTTModelCached(modelID string) bool {
	name := strings.TrimSpace(modelID)
	if name == "" {
		return false
	}
	if _, err := os.Stat(config.ExpandHome(name)); err == nil {
		return true
	}
	repo := fasterWhisperRepos[name]
	if repo == "" && strings.Contains(name, "/") {
		repo = name
	}
	if repo == "" {
		return false
	}
	snapsDir := filepath.Join(hfHubCacheDir(), "models--"+strings.ReplaceAll(repo, "/", "--"), "snapshots")
	entries, err := os.ReadDir(snapsDir)
	if err != nil {
		return false
	}
	for _, e := range entries {
		if !e.IsDir() {
			continue
		}
		if _, err := os.Stat(filepath.Join(snapsDir, e.Name(), "model.bin")); err == nil {
			return true
		}
	}
	return false
}

const hinglishInitialPrompt = "Hinglish conversation written in Roman English script: thik hai ye mai dekh lunga, kal meeting mein discuss karenge, haan bilkul sahi baat hai."

// ResolveSTTLanguage maps MeetNote language strings into (whisperLang, romanizeHinglish, initialPrompt).
func ResolveSTTLanguage(raw string) (string, bool, string) {
	norm := strings.ToLower(strings.TrimSpace(raw))
	switch norm {
	case "", "auto", "none":
		return "", false, ""
	case "hinglish", "hi-latn", "hi-en", "roman-hi":
		return "hi", true, hinglishInitialPrompt
	default:
		return norm, false, ""
	}
}

// FindPythonBinary locates the Python interpreter that has `meetnote` / `faster-whisper` installed.
func FindPythonBinary(cfg config.STTConfig) string {
	candidates := []string{}
	if s := strings.TrimSpace(cfg.PythonBin); s != "" {
		candidates = append(candidates, config.ExpandHome(s))
	}
	if env := strings.TrimSpace(os.Getenv("MEETNOTE_PYTHON")); env != "" {
		candidates = append(candidates, config.ExpandHome(env))
	}
	home, _ := os.UserHomeDir()
	candidates = append(candidates,
		filepath.Join(home, ".local", "share", "uv", "tools", "meetnote", "bin", "python"),
		filepath.Join(home, ".local", "share", "uv", "tools", "meetnote", "Scripts", "python.exe"),
	)
	for _, c := range candidates {
		if c != "" {
			if st, err := os.Stat(c); err == nil && !st.IsDir() {
				return c
			}
		}
	}
	for _, name := range []string{"python3", "python"} {
		if p, err := exec.LookPath(name); err == nil {
			return p
		}
	}
	return ""
}
