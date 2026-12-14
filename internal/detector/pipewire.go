package detector

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os/exec"
	"strconv"
	"strings"
	"time"
)

var excludedCreativeApps = []string{
	"ffmpeg", "parec", "pw-record", "meetnote", "audacity", "obs", "obs64",
	"ardour", "reaper", "kdenlive", "cheese", "guvcview", "v4l2loopback",
	"sox", "arecord", "vlc", "mpv", "spotify",
}

var commAndBrowserHints = []string{
	"chrom", "firefox", "brave", "edge", "vivaldi", "opera", "zen", "arc",
	"webkit", "electron", "slack", "discord", "vesktop", "teams", "webex",
	"zoom", "skype", "telegram", "signal", "whatsapp", "element", "jitsi",
	"gather", "tuple", "ringcentral", "chime", "riverside",
}

var nativePWProviders = [][2]string{
	{"zoom", "Zoom"},
	{"teams", "Microsoft Teams"},
	{"slack", "Slack Huddle"},
	{"discord", "Discord"},
	{"vesktop", "Discord"},
	{"webex", "Webex"},
	{"whatsapp", "WhatsApp Call"},
	{"telegram", "Telegram Call"},
	{"signal", "Signal Call"},
	{"skype", "Skype"},
	{"jitsi", "Jitsi Meet"},
}

const lowLatencyThresholdMS = 10.5

func ParseLatencyMS(s string) (float64, bool) {
	parts := strings.SplitN(strings.TrimSpace(s), "/", 2)
	if len(parts) != 2 {
		return 0, false
	}
	num, err1 := strconv.ParseFloat(strings.TrimSpace(parts[0]), 64)
	den, err2 := strconv.ParseFloat(strings.TrimSpace(parts[1]), 64)
	if err1 != nil || err2 != nil || num <= 0 || den <= 0 {
		return 0, false
	}
	return math.Round((num/den)*1000.0*1000) / 1000, true
}

func isExcludedApp(appKey string) bool {
	low := strings.ToLower(appKey)
	for _, ex := range excludedCreativeApps {
		if low == ex || strings.Contains(low, ex) {
			return true
		}
	}
	return false
}

func isCommOrBrowser(appKey string) bool {
	low := strings.ToLower(appKey)
	for _, h := range commAndBrowserHints {
		if strings.Contains(low, h) {
			return true
		}
	}
	return false
}

func canonicalProviderForApp(appKey, display string) string {
	low := strings.ToLower(appKey)
	for _, kv := range nativePWProviders {
		if strings.Contains(low, kv[0]) {
			return kv[1]
		}
	}
	return fmt.Sprintf("Meeting (%s)", display)
}

type PWObject struct {
	Type string `json:"type"`
	Info struct {
		State string         `json:"state"`
		Props map[string]any `json:"props"`
	} `json:"info"`
}

func propStr(props map[string]any, key string) string {
	if props == nil {
		return ""
	}
	v, ok := props[key]
	if !ok || v == nil {
		return ""
	}
	switch t := v.(type) {
	case string:
		return strings.TrimSpace(t)
	case float64:
		return strconv.FormatInt(int64(t), 10)
	case int:
		return strconv.Itoa(t)
	default:
		return fmt.Sprint(t)
	}
}

func propInt(props map[string]any, key string) *int {
	s := propStr(props, key)
	if s == "" {
		return nil
	}
	if v, err := strconv.Atoi(s); err == nil {
		return &v
	}
	return nil
}

// AnalyzePipeWireNodes inspects a `pw-dump` JSON snapshot and emits scored universal
// conferencing invariants (full-duplex, Communication role, <=10.5ms quantum, camera+audio, BT HFP).
func AnalyzePipeWireNodes(nodes []PWObject, excludedPIDs map[int]struct{}) []MeetingSignal {
	type streamEntry struct {
		pid       *int
		appKey    string
		display   string
		role      string
		latencyMS float64
		hasLat    bool
	}

	var micStreams, spkStreams []streamEntry
	var cameraNodes, btHFPNodes []string

	for _, obj := range nodes {
		if obj.Type != "PipeWire:Interface:Node" {
			continue
		}
		if !strings.EqualFold(obj.Info.State, "running") {
			continue
		}
		props := obj.Info.Props
		mediaClass := propStr(props, "media.class")
		mediaRole := strings.ToLower(propStr(props, "media.role"))
		nodeName := propStr(props, "node.name")

		btProfile := strings.ToLower(propStr(props, "api.bluez5.profile"))
		if btProfile != "" && (strings.HasPrefix(btProfile, "headset-head-unit") || strings.Contains(btProfile, "handsfree")) {
			lbl := nodeName
			if lbl == "" {
				lbl = "Bluetooth"
			}
			btHFPNodes = append(btHFPNodes, fmt.Sprintf("%s (%s)", lbl, btProfile))
		}

		if mediaClass == "Video/Source" && (mediaRole == "camera" || strings.Contains(strings.ToLower(nodeName), "v4l2_input") || strings.Contains(strings.ToLower(nodeName), "libcamera")) {
			if nodeName == "" {
				nodeName = "Camera"
			}
			cameraNodes = append(cameraNodes, nodeName)
			continue
		}

		if mediaClass != "Stream/Input/Audio" && mediaClass != "Stream/Output/Audio" {
			continue
		}

		pid := propInt(props, "application.process.id")
		if pid != nil && excludedPIDs != nil {
			if _, skip := excludedPIDs[*pid]; skip {
				continue
			}
		}

		binary := propStr(props, "application.process.binary")
		appName := propStr(props, "application.name")
		if appName == "" {
			appName = binary
		}
		if appName == "" {
			appName = nodeName
		}
		if appName == "" {
			appName = "Unknown App"
		}
		appKey := strings.ToLower(binary)
		if appKey == "" {
			appKey = strings.ToLower(appName)
		}
		if isExcludedApp(appKey) {
			continue
		}

		latMS, hasLat := ParseLatencyMS(propStr(props, "node.latency"))
		entry := streamEntry{
			pid:       pid,
			appKey:    appKey,
			display:   appName,
			role:      mediaRole,
			latencyMS: latMS,
			hasLat:    hasLat,
		}
		if mediaClass == "Stream/Input/Audio" {
			micStreams = append(micStreams, entry)
		} else {
			spkStreams = append(spkStreams, entry)
		}
	}

	var signals []MeetingSignal
	spkByKey := make(map[string]streamEntry, len(spkStreams))
	for _, s := range spkStreams {
		spkByKey[s.appKey] = s
	}
	seenDuplex := make(map[string]struct{})

	// 1. Full-duplex audio (same app holding running mic + speaker) -> +0.85
	for _, m := range micStreams {
		if _, ok := spkByKey[m.appKey]; ok {
			if _, dup := seenDuplex[m.appKey]; !dup {
				seenDuplex[m.appKey] = struct{}{}
				sig := NewSignal(canonicalProviderForApp(m.appKey, m.display), TierOSInvariant, "full_duplex_audio", 0.85,
					fmt.Sprintf("PipeWire full-duplex mic + speaker call active in %s", m.display))
				sig.PID = m.pid
				disp := m.display
				sig.ProcessName = &disp
				signals = append(signals, sig)
			}
		}
	}

	// 2. Explicit VoIP/Communication role -> +0.70
	allStreams := append(append([]streamEntry(nil), micStreams...), spkStreams...)
	for _, s := range allStreams {
		switch s.role {
		case "communication", "phone", "call", "voip":
			sig := NewSignal(canonicalProviderForApp(s.appKey, s.display), TierOSInvariant, "communication_role", 0.70,
				fmt.Sprintf("PipeWire stream tagged media.role=%s in %s", s.role, s.display))
			sig.PID = s.pid
			disp := s.display
			sig.ProcessName = &disp
			signals = append(signals, sig)
		}
	}

	// 3. Low-latency conferencing quantum (<= 10.5 ms) on browser/comm playback -> +0.60
	for _, s := range spkStreams {
		if s.hasLat && s.latencyMS <= lowLatencyThresholdMS && isCommOrBrowser(s.appKey) {
			sig := NewSignal(canonicalProviderForApp(s.appKey, s.display), TierOSInvariant, "low_latency_voice", 0.60,
				fmt.Sprintf("PipeWire low-latency conferencing audio (%.1fms) in %s", s.latencyMS, s.display))
			sig.PID = s.pid
			disp := s.display
			sig.ProcessName = &disp
			signals = append(signals, sig)
		}
	}

	// 4. Camera + speaker co-activation (catches muted video calls!) -> +0.85
	if len(cameraNodes) > 0 {
		if len(spkStreams) > 0 {
			primary := spkStreams[0]
			for _, s := range spkStreams {
				if isCommOrBrowser(s.appKey) {
					primary = s
					break
				}
			}
			sig := NewSignal(canonicalProviderForApp(primary.appKey, primary.display), TierOSInvariant, "camera_and_audio", 0.85,
				fmt.Sprintf("Active camera (%s) + audio playback in %s", cameraNodes[0], primary.display))
			sig.PID = primary.pid
			disp := primary.display
			sig.ProcessName = &disp
			signals = append(signals, sig)
		} else {
			signals = append(signals, NewSignal("Active Video Call", TierOSInvariant, "camera_active", 0.45,
				fmt.Sprintf("Active PipeWire camera node (%s)", cameraNodes[0])))
		}
	}

	// 5. Bluetooth HFP/HSP hands-free profile active -> +0.45
	if len(btHFPNodes) > 0 {
		signals = append(signals, NewSignal("Active Voice Call", TierOSInvariant, "bluetooth_hfp", 0.45,
			fmt.Sprintf("Bluetooth hands-free call profile active (%s)", btHFPNodes[0])))
	}

	// 6. Weak speaker_playback corroborator (0.35 < 0.80 -> never fires on YouTube alone)
	if len(spkStreams) > 0 {
		target := spkStreams[0]
		weight := 0.15
		for _, s := range spkStreams {
			if isCommOrBrowser(s.appKey) {
				target = s
				weight = 0.35
				break
			}
		}
		sig := NewSignal(canonicalProviderForApp(target.appKey, target.display), TierOSInvariant, "speaker_playback", weight,
			fmt.Sprintf("Active audio playback in %s", target.display))
		sig.PID = target.pid
		disp := target.display
		sig.ProcessName = &disp
		signals = append(signals, sig)
	}

	return signals
}

func ReadPipeWireDump() []PWObject {
	if _, err := exec.LookPath("pw-dump"); err != nil {
		return nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
	defer cancel()
	out, err := exec.CommandContext(ctx, "pw-dump").Output()
	if err != nil || len(out) == 0 {
		return nil
	}
	var objs []PWObject
	if err := json.Unmarshal(out, &objs); err != nil {
		return nil
	}
	return objs
}

type PipeWireInvariantDetector struct {
	Reader func() []PWObject
}

func (d *PipeWireInvariantDetector) Name() string     { return "pipewire_invariants" }
func (d *PipeWireInvariantDetector) Tier() SignalTier { return TierOSInvariant }

func (d *PipeWireInvariantDetector) Detect(excludedPIDs map[int]struct{}) []MeetingSignal {
	reader := d.Reader
	if reader == nil {
		reader = ReadPipeWireDump
	}
	nodes := reader()
	if len(nodes) == 0 {
		return nil
	}
	return AnalyzePipeWireNodes(nodes, excludedPIDs)
}
