package detector

import "testing"

func TestWindowsConsentKeyNormalizationAndClassification(t *testing.T) {
	if got := NormalizeConsentKeyToStem(`C:#Program Files#Google#Chrome#Application#chrome.exe`, false); got != "chrome" {
		t.Fatalf("expected 'chrome', got %q", got)
	}
	if got := NormalizeConsentKeyToStem(`MSTeams_8wekyb3d8bbwe`, true); got != "msteams" {
		t.Fatalf("expected 'msteams', got %q", got)
	}

	t.Run("NativeTeamsAndExcludedOBS", func(t *testing.T) {
		usages := []WindowsActiveDeviceUsage{
			{Capability: "microphone", AppStem: "msteams", IsPackaged: true},
			{Capability: "microphone", AppStem: "obs64", IsPackaged: false},
			{Capability: "microphone", AppStem: "meetnote", IsPackaged: false},
		}
		sigs := ClassifyWindowsActiveUsage(usages, nil)
		if len(sigs) != 1 || sigs[0].Provider != "Microsoft Teams" {
			t.Fatalf("expected single Microsoft Teams signal, got %+v", sigs)
		}
		res := NewSignalFusionEngine(0.80).Evaluate(sigs)
		if !res.IsMeeting {
			t.Fatalf("expected Teams session to exceed fusion threshold, score=%.2f", res.Score)
		}
	})

	t.Run("BrowserTitleJitsiVsGoogleMeetRegression", func(t *testing.T) {
		usages := []WindowsActiveDeviceUsage{
			{Capability: "microphone", AppStem: "chrome"},
		}
		sigs := ClassifyWindowsActiveUsage(usages, []string{"Jitsi Meet - Daily Standup - Google Chrome"})
		if len(sigs) != 1 || sigs[0].Provider != "Jitsi Meet" {
			t.Fatalf("regression: Jitsi Meet misclassified as %+v", sigs)
		}
	})

	t.Run("UnlistedAppMicPlusWebcamHeuristic", func(t *testing.T) {
		// Mic-only unlisted app (e.g. random dictaphone) should NOT fire
		micOnly := []WindowsActiveDeviceUsage{{Capability: "microphone", AppStem: "randomrecorder"}}
		if sigs := ClassifyWindowsActiveUsage(micOnly, nil); len(sigs) != 0 {
			t.Fatalf("unlisted mic-only app should not fire, got %+v", sigs)
		}
		// Unlisted app holding BOTH mic + webcam simultaneously DOES fire
		both := []WindowsActiveDeviceUsage{
			{Capability: "microphone", AppStem: "custommeetapp"},
			{Capability: "webcam", AppStem: "custommeetapp"},
		}
		sigs := ClassifyWindowsActiveUsage(both, nil)
		if len(sigs) != 1 || sigs[0].Provider != "Meeting (custommeetapp)" {
			t.Fatalf("expected unlisted mic+cam app signal, got %+v", sigs)
		}
	})
}

func TestMacOSTelemetryAndLsofParser(t *testing.T) {
	t.Run("MutedVideoCallAndSelfRecordingSuppression", func(t *testing.T) {
		snap := MacOSMediaSnapshot{
			MicActive:        true,
			SpeakerActive:    true,
			CameraActive:     true,
			RunningProcesses: []string{"Google Chrome", "Finder"},
		}
		sigs := ClassifyMacOSTelemetry(snap, true) // MeetNote recording -> mic suppressed, camera+speaker still active!
		res := NewSignalFusionEngine(0.80).Evaluate(sigs)
		if !res.IsMeeting || res.Primary == nil || res.Primary.Provider != "Meeting (Chrome)" {
			t.Fatalf("expected active muted video call in Chrome, got %+v", res)
		}
	})

	t.Run("AntiFalsePositiveMacOSYouTubeAndOBS", func(t *testing.T) {
		yt := MacOSMediaSnapshot{
			SpeakerActive:      true,
			OutputBufferFrames: 1024,
			OutputSampleRate:   48000, // 21.3ms > 10.5ms
			RunningProcesses:   []string{"Safari"},
		}
		res := NewSignalFusionEngine(0.80).Evaluate(ClassifyMacOSTelemetry(yt, false))
		if res.IsMeeting {
			t.Fatalf("YouTube on Safari must not fire, got score=%.2f", res.Score)
		}

		obs := MacOSMediaSnapshot{
			MicActive:        true,
			SpeakerActive:    true,
			RunningProcesses: []string{"OBS", "Finder"},
		}
		if sigs := ClassifyMacOSTelemetry(obs, false); len(sigs) != 0 {
			t.Fatalf("OBS solo session must emit 0 signals, got %+v", sigs)
		}
	})

	t.Run("ParseIORegAudioSnapshot", func(t *testing.T) {
		sample := `
+-o AppleHDAEngineInput <class IOAudioEngine>
    "IOAudioEngineState" = 1
    "IOAudioStreamDirection" = 1
+-o AppleHDAEngineOutput <class IOAudioEngine>
    "IOAudioEngineState" = 1
    "IOAudioEngineSampleOffset" = 256
    "IOAudioSampleRate" = {"IOAudioSampleRateWholeNumber" = 48000, "IOAudioSampleRateFraction" = 0}
`
		mic, spk, frames, rate := ParseIORegAudioSnapshot(sample)
		if !mic || !spk || frames != 256 || rate != 48000 {
			t.Fatalf("unexpected ioreg parse: mic=%v spk=%v frames=%d rate=%.0f", mic, spk, frames, rate)
		}
	})

	t.Run("ParseMacOSLsofUDP", func(t *testing.T) {
		sample := "p1234\ncGoogle Chrome\nn192.168.1.5:55000->74.125.250.10:19305\nn127.0.0.1:5000->127.0.0.1:5001\nn[::1]:5000->[2001:4860:4864:5::1]:19306\n"
		entries := ParseMacOSLsofUDP(sample)
		if len(entries) != 2 {
			t.Fatalf("expected 2 non-loopback entries, got %+v", entries)
		}
		if entries[0].RemoteIP != "74.125.250.10" || entries[0].RemotePort != 19305 || entries[0].ProcessName != "Google Chrome" {
			t.Fatalf("unexpected IPv4 entry: %+v", entries[0])
		}
		if entries[1].RemoteIP != "2001:4860:4864:5::1" || entries[1].RemotePort != 19306 {
			t.Fatalf("unexpected IPv6 entry: %+v", entries[1])
		}
	})
}
