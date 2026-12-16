package detector

import (
	"fmt"
	"strings"
)

var winExactExcludedStems = map[string]bool{
	"python": true, "pythonw": true, "python3": true, "uv": true,
	"obs": true, "obs64": true, "obs32": true, "steam": true,
	"vlc": true, "mpv": true, "pwsh": true, "powershell": true,
	"ffmpeg": true, "meetnote": true,
}

var winSubstrExcludedStems = []string{
	"meetnote", "audacity", "davinci", "premiere", "soundrecorder",
	"voicerecorder", "nvidia broadcast", "spotify",
}

var winNativeProviders = [][2]string{
	{"msteams", "Microsoft Teams"},
	{"ms-teams", "Microsoft Teams"},
	{"teams", "Microsoft Teams"},
	{"zoom", "Zoom"},
	{"cpthost", "Zoom"},
	{"slack", "Slack Huddle"},
	{"discord", "Discord"},
	{"vesktop", "Discord"},
	{"webex", "Webex"},
	{"ciscocollabhost", "Webex"},
	{"whatsapp", "WhatsApp Call"},
	{"skype", "Skype"},
	{"telegram", "Telegram Call"},
	{"signal", "Signal Call"},
}

var winBrowserStems = map[string]string{
	"chrome":   "Chrome",
	"msedge":   "Edge",
	"firefox":  "Firefox",
	"brave":    "Brave",
	"vivaldi":  "Vivaldi",
	"opera":    "Opera",
	"arc":      "Arc",
	"zen":      "Zen",
	"waterfox": "Waterfox",
	"floorp":   "Floorp",
}

// Consulted ONLY after a browser already holds an active mic/cam handle, purely to name the platform cleanly.
// Order matters: "jitsi meet" MUST precede "meet - ".
var winBrowserTitleHints = [][2]string{
	{"google meet", "Google Meet"},
	{"jitsi meet", "Jitsi Meet"},
	{"microsoft teams", "Microsoft Teams"},
	{"zoom workplace", "Zoom"},
	{"zoom meeting", "Zoom"},
	{"huddle", "Slack Huddle"},
	{"slack", "Slack Huddle"},
	{"discord", "Discord"},
	{"webex", "Webex"},
	{"whereby", "Whereby"},
	{"gather", "Gather"},
	{"whatsapp", "WhatsApp Call"},
	{"meet - ", "Google Meet"},
}

type WindowsActiveDeviceUsage struct {
	Capability        string // "microphone" or "webcam"
	RawKey            string
	AppStem           string
	IsPackaged        bool
	StartedAtFiletime uint64
}

// NormalizeConsentKeyToStem converts a Windows CapabilityAccessManager ConsentStore
// subkey name into a clean lowercase executable/package stem.
func NormalizeConsentKeyToStem(rawKey string, isPackaged bool) string {
	if !isPackaged {
		norm := strings.ReplaceAll(rawKey, `\`, "#")
		parts := strings.Split(norm, "#")
		leaf := strings.ToLower(strings.TrimSpace(parts[len(parts)-1]))
		leaf = strings.TrimSuffix(leaf, ".exe")
		return leaf
	}
	parts := strings.SplitN(rawKey, "_", 2)
	return strings.ToLower(strings.TrimSpace(parts[0]))
}

func isWinExcludedStem(stem string) bool {
	if stem == "" {
		return true
	}
	if winExactExcludedStems[stem] {
		return true
	}
	for _, ex := range winSubstrExcludedStems {
		if strings.Contains(stem, ex) {
			return true
		}
	}
	return false
}

// ClassifyWindowsActiveUsage turns active Windows ConsentStore mic/webcam entries into scored MeetingSignals.
func ClassifyWindowsActiveUsage(usages []WindowsActiveDeviceUsage, windowTitles []string) []MeetingSignal {
	if len(usages) == 0 {
		return nil
	}
	lowerTitles := make([]string, 0, len(windowTitles))
	for _, t := range windowTitles {
		if s := strings.ToLower(strings.TrimSpace(t)); s != "" {
			lowerTitles = append(lowerTitles, s)
		}
	}

	capsByStem := make(map[string]map[string]bool)
	for _, u := range usages {
		if u.AppStem == "" {
			continue
		}
		if capsByStem[u.AppStem] == nil {
			capsByStem[u.AppStem] = make(map[string]bool)
		}
		capsByStem[u.AppStem][u.Capability] = true
	}

	var signals []MeetingSignal
	seenProviders := make(map[string]struct{})

	for _, u := range usages {
		stem := u.AppStem
		if isWinExcludedStem(stem) {
			continue
		}
		caps := capsByStem[stem]
		hasBoth := caps["microphone"] && caps["webcam"]

		// 1. Known native conferencing app
		matchedNative := ""
		for _, kv := range winNativeProviders {
			if strings.Contains(stem, kv[0]) {
				matchedNative = kv[1]
				break
			}
		}
		if matchedNative != "" {
			if _, dup := seenProviders[matchedNative]; !dup {
				seenProviders[matchedNative] = struct{}{}
				weight := 0.90
				kind := "windows_comm_device"
				if hasBoth {
					weight = 0.95
					kind = "camera_and_audio"
				}
				sig := NewSignal(matchedNative, TierNativeInvariant, kind, weight,
					fmt.Sprintf("Active Windows %s session in %s", u.Capability, stem))
				pn := stem
				sig.ProcessName = &pn
				signals = append(signals, sig)
			}
			continue
		}

		// 2. Browser holding an active mic/camera handle -> web meeting!
		if browserLabel, ok := winBrowserStems[stem]; ok {
			provider := ""
			for _, title := range lowerTitles {
				for _, kv := range winBrowserTitleHints {
					if strings.Contains(title, kv[0]) {
						provider = kv[1]
						break
					}
				}
				if provider != "" {
					break
				}
			}
			if provider == "" {
				provider = fmt.Sprintf("Meeting (%s)", browserLabel)
			}
			if _, dup := seenProviders[provider]; !dup {
				seenProviders[provider] = struct{}{}
				weight := 0.85
				kind := "windows_browser_media"
				if hasBoth {
					weight = 0.95
					kind = "camera_and_audio"
				}
				sig := NewSignal(provider, TierOSInvariant, kind, weight,
					fmt.Sprintf("Active Windows %s session in %s", u.Capability, browserLabel))
				pn := browserLabel
				sig.ProcessName = &pn
				signals = append(signals, sig)
			}
			continue
		}

		// 3. General-case invariant: any unlisted app holding BOTH mic + webcam simultaneously
		if hasBoth {
			provider := fmt.Sprintf("Meeting (%s)", stem)
			if _, dup := seenProviders[provider]; !dup {
				seenProviders[provider] = struct{}{}
				sig := NewSignal(provider, TierOSInvariant, "camera_and_audio", 0.85,
					fmt.Sprintf("Active Windows microphone + webcam call in '%s'", stem))
				pn := stem
				sig.ProcessName = &pn
				signals = append(signals, sig)
			}
		}
	}
	return signals
}

type WindowsTelemetryDetector struct {
	UsageReader func() []WindowsActiveDeviceUsage
	TitleReader func() []string
}

func (d *WindowsTelemetryDetector) Name() string     { return "windows_telemetry" }
func (d *WindowsTelemetryDetector) Tier() SignalTier { return TierOSInvariant }

func (d *WindowsTelemetryDetector) Detect(_ map[int]struct{}) []MeetingSignal {
	uReader := d.UsageReader
	if uReader == nil {
		uReader = readWindowsActiveDeviceUsages
	}
	usages := uReader()
	if len(usages) == 0 {
		return nil
	}
	// Only query visible window titles if a browser is holding an active mic/camera handle
	needTitles := false
	for _, u := range usages {
		if _, isBrowser := winBrowserStems[u.AppStem]; isBrowser {
			needTitles = true
			break
		}
	}
	var titles []string
	if needTitles {
		tReader := d.TitleReader
		if tReader == nil {
			tReader = listWindowsVisibleTitles
		}
		titles = tReader()
	}
	return ClassifyWindowsActiveUsage(usages, titles)
}
