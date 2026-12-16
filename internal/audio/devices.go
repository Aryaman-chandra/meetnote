// Package audio handles cross-platform dual-track audio capture (mic + system
// speaker monitor), pause/resume WAV concatenation, crash header repair, Opus mixing,
// external media import, device discovery, and OS desktop notifications.
package audio

import (
	"context"
	"fmt"
	"os/exec"
	"regexp"
	"runtime"
	"strings"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
)

var (
	reSourceHeader = regexp.MustCompile(`^Source #\d+`)
	reAVDev        = regexp.MustCompile(`\[(\d+)\]\s+(.+)$`)
	reDShowDev     = regexp.MustCompile(`"([^"]+)"\s*\(audio\)`)
)

func HasFFmpeg() bool {
	_, err := exec.LookPath("ffmpeg")
	return err == nil
}

func runQuick(timeout time.Duration, name string, args ...string) (string, string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, name, args...)
	var outBuf, errBuf strings.Builder
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	return outBuf.String(), errBuf.String(), err
}

func ListAudioDevices() []models.AudioDevice {
	switch runtime.GOOS {
	case "linux":
		return listLinuxDevices()
	case "darwin":
		return listMacOSDevices()
	case "windows":
		return listWindowsDevices()
	default:
		return []models.AudioDevice{}
	}
}

func listLinuxDevices() []models.AudioDevice {
	if _, err := exec.LookPath("pactl"); err != nil {
		return []models.AudioDevice{}
	}
	infoOut, _, _ := runQuick(3*time.Second, "pactl", "info")
	var defSource, defSink string
	for _, line := range strings.Split(infoOut, "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "Default Source:") {
			defSource = strings.TrimSpace(strings.TrimPrefix(line, "Default Source:"))
		} else if strings.HasPrefix(line, "Default Sink:") {
			defSink = strings.TrimSpace(strings.TrimPrefix(line, "Default Sink:"))
		}
	}
	defMonitor := ""
	if defSink != "" {
		defMonitor = defSink + ".monitor"
	}

	raw, _, err := runQuick(3*time.Second, "pactl", "list", "sources")
	if err != nil {
		return []models.AudioDevice{}
	}

	var devices []models.AudioDevice
	var name, desc, state string
	flush := func() {
		if name == "" {
			return
		}
		kind := "source"
		isDef := name == defSource
		if strings.HasSuffix(name, ".monitor") {
			kind = "monitor"
			isDef = name == defMonitor
		}
		if desc == "" {
			desc = name
		}
		if state == "" {
			state = "UNKNOWN"
		}
		devices = append(devices, models.AudioDevice{
			Name:        name,
			Description: desc,
			Kind:        kind,
			IsDefault:   isDef,
			State:       state,
		})
	}

	for _, line := range strings.Split(raw, "\n") {
		if reSourceHeader.MatchString(line) {
			flush()
			name, desc, state = "", "", ""
			continue
		}
		tr := strings.TrimSpace(line)
		if strings.HasPrefix(tr, "Name:") {
			name = strings.TrimSpace(strings.TrimPrefix(tr, "Name:"))
		} else if strings.HasPrefix(tr, "Description:") {
			desc = strings.TrimSpace(strings.TrimPrefix(tr, "Description:"))
		} else if strings.HasPrefix(tr, "State:") {
			state = strings.TrimSpace(strings.TrimPrefix(tr, "State:"))
		}
	}
	flush()
	return devices
}

func listMacOSDevices() []models.AudioDevice {
	if !HasFFmpeg() {
		return []models.AudioDevice{}
	}
	_, stderr, _ := runQuick(4*time.Second, "ffmpeg", "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", "")
	inAudio := false
	var devices []models.AudioDevice
	firstMic := true
	firstLoop := true
	for _, line := range strings.Split(stderr, "\n") {
		if strings.Contains(line, "AVFoundation audio devices:") {
			inAudio = true
			continue
		}
		if strings.Contains(line, "AVFoundation video devices:") {
			inAudio = false
			continue
		}
		if !inAudio {
			continue
		}
		m := reAVDev.FindStringSubmatch(line)
		if len(m) != 3 {
			continue
		}
		idx, label := m[1], strings.TrimSpace(m[2])
		low := strings.ToLower(label)
		isLoop := strings.Contains(low, "blackhole") || strings.Contains(low, "loopback") || strings.Contains(low, "soundflower")
		kind := "source"
		isDef := false
		if isLoop {
			kind = "monitor"
			isDef = firstLoop
			firstLoop = false
		} else {
			isDef = firstMic
			firstMic = false
		}
		devices = append(devices, models.AudioDevice{
			Name:        ":" + idx,
			Description: label,
			Kind:        kind,
			IsDefault:   isDef,
			State:       "AVAILABLE",
		})
	}
	return devices
}

func listWindowsDevices() []models.AudioDevice {
	// Native zero-setup WASAPI loopback + default mic work out of the box with zero drivers!
	devices := []models.AudioDevice{
		{
			Name:        "wasapi:mic",
			Description: "Default Microphone (Windows WASAPI Native)",
			Kind:        "source",
			IsDefault:   true,
			State:       "AVAILABLE",
		},
		{
			Name:        "wasapi:loopback",
			Description: "Default System Speakers — Zero-Setup Loopback (Windows WASAPI Native)",
			Kind:        "monitor",
			IsDefault:   true,
			State:       "AVAILABLE",
		},
	}
	if !HasFFmpeg() {
		return devices
	}
	_, stderr, _ := runQuick(4*time.Second, "ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy")
	for _, line := range strings.Split(stderr, "\n") {
		m := reDShowDev.FindStringSubmatch(line)
		if len(m) != 2 {
			continue
		}
		label := strings.TrimSpace(m[1])
		low := strings.ToLower(label)
		isLoop := strings.Contains(low, "stereo mix") || strings.Contains(low, "cable output") || strings.Contains(low, "voicemeeter") || strings.Contains(low, "loopback")
		kind := "source"
		if isLoop {
			kind = "monitor"
		}
		devices = append(devices, models.AudioDevice{
			Name:        "audio=" + label,
			Description: label + " (DirectShow)",
			Kind:        kind,
			IsDefault:   false,
			State:       "AVAILABLE",
		})
	}
	return devices
}

func ResolveCaptureDevices(micReq, sysReq *string, cfg config.AudioConfig) (string, string) {
	micVal := cfg.MicDevice
	if micReq != nil && *micReq != "" {
		micVal = *micReq
	}
	sysVal := cfg.SystemDevice
	if sysReq != nil && *sysReq != "" {
		sysVal = *sysReq
	}

	devices := ListAudioDevices()
	findDefault := func(kind string) string {
		for _, d := range devices {
			if d.Kind == kind && d.IsDefault {
				return d.Name
			}
		}
		for _, d := range devices {
			if d.Kind == kind {
				return d.Name
			}
		}
		return ""
	}

	var resolvedMic, resolvedSys string
	if !strings.EqualFold(micVal, "none") {
		if micVal == "" || strings.EqualFold(micVal, "default") {
			resolvedMic = findDefault("source")
		} else {
			resolvedMic = micVal
		}
	}
	if !strings.EqualFold(sysVal, "none") {
		if sysVal == "" || strings.EqualFold(sysVal, "default") {
			resolvedSys = findDefault("monitor")
		} else {
			resolvedSys = sysVal
		}
	}
	return resolvedMic, resolvedSys
}

func SendNotification(title, body string, enabled bool, urgency string) {
	if !enabled {
		return
	}
	if urgency == "" {
		urgency = "normal"
	}
	switch runtime.GOOS {
	case "linux":
		if _, err := exec.LookPath("notify-send"); err == nil {
			cmd := exec.Command("notify-send", "-a", "MeetNote", "-u", urgency, title, body)
			_ = cmd.Start()
			go func() { _ = cmd.Wait() }()
		}
	case "darwin":
		if _, err := exec.LookPath("osascript"); err == nil {
			esc := func(s string) string { return strings.ReplaceAll(strings.ReplaceAll(s, `\`, `\\`), `"`, `\"`) }
			script := fmt.Sprintf(`display notification "%s" with title "%s"`, esc(body), esc(title))
			cmd := exec.Command("osascript", "-e", script)
			_ = cmd.Start()
			go func() { _ = cmd.Wait() }()
		}
	}
}

func Doctor(configPath, dataDir string) map[string]any {
	devs := ListAudioDevices()
	micCount, monCount := 0, 0
	var defMic, defMon string
	for _, d := range devs {
		if d.Kind == "source" {
			micCount++
			if d.IsDefault && defMic == "" {
				defMic = d.Name
			}
		} else if d.Kind == "monitor" {
			monCount++
			if d.IsDefault && defMon == "" {
				defMon = d.Name
			}
		}
	}
	hints := []string{}
	ffmpegOK := HasFFmpeg()
	if !ffmpegOK {
		hints = append(hints, "Install ffmpeg so MeetNote can capture audio, build mixed.opus, and import media.")
	}
	if runtime.GOOS == "linux" {
		if _, err := exec.LookPath("pactl"); err != nil {
			hints = append(hints, "Install pulseaudio-utils / pipewire-pulse (`pactl`) for PipeWire device discovery.")
		}
	} else if runtime.GOOS == "darwin" && monCount == 0 {
		hints = append(hints, "Install BlackHole 2ch (`brew install blackhole-2ch`) to capture remote speaker audio on macOS.")
	}
	backend := map[string]string{
		"linux":   "PipeWire / PulseAudio (ffmpeg pulse)",
		"darwin":  "macOS AVFoundation (ffmpeg avfoundation)",
		"windows": "Windows Native WASAPI Loopback (zero-setup pure Go)",
	}[runtime.GOOS]
	if backend == "" {
		backend = runtime.GOOS
	}
	return map[string]any{
		"os":                     runtime.GOOS,
		"arch":                   runtime.GOARCH,
		"runtime":                "go",
		"audio_backend":          backend,
		"ffmpeg_available":       ffmpegOK,
		"mic_count":              micCount,
		"monitor_count":          monCount,
		"default_mic":            defMic,
		"default_system_monitor": defMon,
		"config_path":            configPath,
		"data_dir":               dataDir,
		"hints":                  hints,
	}
}
