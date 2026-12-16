package detector

import (
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
)

var macCommHints = [][2]string{
	{"zoom.us", "Zoom"},
	{"cpthost", "Zoom"},
	{"microsoft teams", "Microsoft Teams"},
	{"msteams", "Microsoft Teams"},
	{"slack", "Slack Huddle"},
	{"discord", "Discord"},
	{"webex", "Webex"},
	{"facetime", "FaceTime"},
	{"whatsapp", "WhatsApp Call"},
	{"telegram", "Telegram Call"},
	{"signal", "Signal Call"},
	{"google chrome", "Chrome"},
	{"firefox", "Firefox"},
	{"safari", "Safari"},
	{"arc", "Arc"},
	{"brave", "Brave"},
	{"zen", "Zen"},
	{"microsoft edge", "Edge"},
}

var macBrowserLabels = map[string]bool{
	"Chrome": true, "Firefox": true, "Safari": true, "Arc": true,
	"Brave": true, "Zen": true, "Edge": true,
}

var macCreativeExclusions = []string{
	"obs", "audacity", "logic pro", "garageband", "ableton", "reaper", "screenflow",
}

type MacOSMediaSnapshot struct {
	MicActive          bool
	SpeakerActive      bool
	CameraActive       bool
	OutputBufferFrames int
	OutputSampleRate   float64
	RunningProcesses   []string
}

func (s MacOSMediaSnapshot) OutputLatencyMS() (float64, bool) {
	if s.OutputBufferFrames <= 0 || s.OutputSampleRate <= 0 {
		return 0, false
	}
	return math.Round((float64(s.OutputBufferFrames)/s.OutputSampleRate)*1000.0*1000) / 1000, true
}

func inferMacOSProvider(procs []string) (string, bool) {
	lowerProcs := make([]string, len(procs))
	for i, p := range procs {
		lowerProcs[i] = strings.ToLower(p)
	}
	hasComm := false
	browserFallback := ""
	for _, kv := range macCommHints {
		for _, p := range lowerProcs {
			if strings.Contains(p, kv[0]) {
				hasComm = true
				if macBrowserLabels[kv[1]] {
					if browserFallback == "" {
						browserFallback = fmt.Sprintf("Meeting (%s)", kv[1])
					}
				} else {
					return kv[1], true
				}
				break
			}
		}
	}
	return browserFallback, hasComm
}

// ClassifyMacOSTelemetry turns a macOS CoreAudio/CoreMediaIO snapshot into scored MeetingSignals.
func ClassifyMacOSTelemetry(snap MacOSMediaSnapshot, meetnoteRecordingActive bool) []MeetingSignal {
	provider, hasComm := inferMacOSProvider(snap.RunningProcesses)
	if !hasComm {
		for _, p := range snap.RunningProcesses {
			low := strings.ToLower(p)
			for _, ex := range macCreativeExclusions {
				if strings.Contains(low, ex) {
					return nil
				}
			}
		}
	}

	label := provider
	if label == "" {
		label = "Active Call"
	}

	var signals []MeetingSignal

	// 1. Camera + speaker co-activation (catches muted video calls even while MeetNote records!) -> +0.85
	if snap.CameraActive && snap.SpeakerActive {
		signals = append(signals, NewSignal(label, TierOSInvariant, "camera_and_audio", 0.85,
			"macOS camera + CoreAudio speaker active simultaneously"))
	} else if snap.CameraActive {
		signals = append(signals, NewSignal(label, TierOSInvariant, "camera_active", 0.45,
			"macOS camera hardware active"))
	}

	// 2. Full-duplex mic + speaker (suppress mic flag while MeetNote itself holds mic during recording)
	effectiveMic := snap.MicActive && !meetnoteRecordingActive
	if effectiveMic && snap.SpeakerActive {
		signals = append(signals, NewSignal(label, TierOSInvariant, "full_duplex_audio", 0.85,
			"macOS CoreAudio full-duplex microphone + speaker active"))
	}

	// 3. Low-latency CoreAudio conferencing buffer (<= 10.5 ms) -> +0.60
	if latMS, ok := snap.OutputLatencyMS(); ok && snap.SpeakerActive && hasComm && latMS <= lowLatencyThresholdMS {
		signals = append(signals, NewSignal(label, TierOSInvariant, "low_latency_voice", 0.60,
			fmt.Sprintf("macOS CoreAudio low-latency conferencing buffer (%.1fms)", latMS)))
	}

	// 4. Weak speaker_playback corroborator (0.35 < 0.80 -> never triggers on YouTube alone)
	if snap.SpeakerActive {
		w := 0.15
		if hasComm {
			w = 0.35
		}
		signals = append(signals, NewSignal(label, TierOSInvariant, "speaker_playback", w,
			"macOS CoreAudio speaker playback active"))
	}

	return signals
}

var (
	reIORegState   = regexp.MustCompile(`"IOAudioEngineState"\s*=\s*(\d+)`)
	reIORegInputs  = regexp.MustCompile(`"IOAudioEngineNumActiveUserClients"\s*=\s*(\d+)`)
	reIORegBufSize = regexp.MustCompile(`"IOAudioEngineSampleOffset"\s*=\s*(\d+)`)
	reIORegRate    = regexp.MustCompile(`"IOAudioSampleRate"\s*=\s*\{"IOAudioSampleRateWholeNumber"\s*=\s*(\d+)`)
)

// ParseIORegAudioSnapshot parses `ioreg -r -c IOAudioEngine` output into mic/speaker active flags
// and low-latency buffer metrics without triggering any macOS privacy prompts.
func ParseIORegAudioSnapshot(raw string) (micActive, spkActive bool, bufFrames int, sampleRate float64) {
	blocks := strings.Split(raw, "+-o ")
	for _, blk := range blocks {
		if !strings.Contains(blk, "IOAudioEngineState") {
			continue
		}
		mState := reIORegState.FindStringSubmatch(blk)
		if len(mState) < 2 || mState[1] != "1" {
			continue
		}
		low := strings.ToLower(blk)
		isInput := strings.Contains(low, "input") || strings.Contains(low, "microphone") || strings.Contains(low, "mic")
		isOutput := strings.Contains(low, "output") || strings.Contains(low, "speaker") || strings.Contains(low, "headphone")
		if !isInput && !isOutput {
			// Fallback: check stream direction property (1 = input, 0 = output)
			if strings.Contains(blk, `"IOAudioStreamDirection" = 1`) {
				isInput = true
			} else {
				isOutput = true
			}
		}
		if isInput {
			micActive = true
		}
		if isOutput {
			spkActive = true
			if mRate := reIORegRate.FindStringSubmatch(blk); len(mRate) >= 2 {
				if r, err := strconv.ParseFloat(mRate[1], 64); err == nil && r > 0 {
					sampleRate = r
				}
			}
			if mBuf := reIORegBufSize.FindStringSubmatch(blk); len(mBuf) >= 2 {
				if b, err := strconv.Atoi(mBuf[1]); err == nil && b > 0 && (bufFrames == 0 || b < bufFrames) {
					bufFrames = b
				}
			}
		}
	}
	_ = reIORegInputs
	return micActive, spkActive, bufFrames, sampleRate
}

type MacOSTelemetryDetector struct {
	SnapshotReader     func() MacOSMediaSnapshot
	GetRecordingActive func() bool
}

func (d *MacOSTelemetryDetector) Name() string     { return "macos_telemetry" }
func (d *MacOSTelemetryDetector) Tier() SignalTier { return TierOSInvariant }

func (d *MacOSTelemetryDetector) Detect(_ map[int]struct{}) []MeetingSignal {
	reader := d.SnapshotReader
	if reader == nil {
		reader = readMacOSMediaSnapshot
	}
	snap := reader()
	recActive := false
	if d.GetRecordingActive != nil {
		recActive = d.GetRecordingActive()
	}
	return ClassifyMacOSTelemetry(snap, recActive)
}
