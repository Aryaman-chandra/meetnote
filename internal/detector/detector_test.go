package detector

import (
	"context"
	"testing"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/config"
)

type stubDetector struct {
	name string
	tier SignalTier
	sigs []MeetingSignal
}

func (s *stubDetector) Name() string                               { return s.name }
func (s *stubDetector) Tier() SignalTier                           { return s.tier }
func (s *stubDetector) Detect(_ map[int]struct{}) []MeetingSignal  { return s.sigs }

func TestPopularPlatformsNetworkCIDR(t *testing.T) {
	cases := []struct {
		name     string
		sock     UDPSocketEntry
		wantProv string
	}{
		{"Google Meet", UDPSocketEntry{RemoteIP: "74.125.250.10", RemotePort: 19305}, "Google Meet"},
		{"Google Meet v2", UDPSocketEntry{RemoteIP: "142.250.82.42", RemotePort: 19308}, "Google Meet"},
		{"Microsoft Teams", UDPSocketEntry{RemoteIP: "52.113.10.20", RemotePort: 3478}, "Microsoft Teams"},
		{"Zoom", UDPSocketEntry{RemoteIP: "162.12.232.10", RemotePort: 8801}, "Zoom"},
		{"Slack Huddle", UDPSocketEntry{RemoteIP: "99.77.128.15", RemotePort: 22466}, "Slack Huddle"},
		{"Webex", UDPSocketEntry{RemoteIP: "170.72.10.1", RemotePort: 9000}, "Webex"},
		{"Discord Voice", UDPSocketEntry{RemoteIP: "66.22.200.5", RemotePort: 50002, ProcessName: "Discord"}, "Discord"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			det := &NetworkCIDRDetector{
				SocketReader: func() []UDPSocketEntry { return []UDPSocketEntry{tc.sock} },
			}
			sigs := det.Detect(nil)
			if len(sigs) == 0 {
				t.Fatalf("expected signal for %s, got none", tc.name)
			}
			if sigs[0].Provider != tc.wantProv {
				t.Fatalf("got provider %q, want %q", sigs[0].Provider, tc.wantProv)
			}
			if sigs[0].Weight < 0.90 {
				t.Fatalf("expected high deterministic weight, got %.2f", sigs[0].Weight)
			}
		})
	}
}

func TestZoomProcessDetectorLobbyVsCall(t *testing.T) {
	// Zoom open in lobby only -> NO signal
	lobby := &ZoomProcessDetector{
		ProcReader: func() map[int]string { return map[int]string{100: "zoom", 101: "firefox"} },
	}
	if sigs := lobby.Detect(nil); len(sigs) != 0 {
		t.Fatalf("expected 0 signals in Zoom lobby, got %d", len(sigs))
	}

	// Zoom in active meeting spawns cpthost -> strong signal
	active := &ZoomProcessDetector{
		ProcReader: func() map[int]string { return map[int]string{100: "zoom", 200: "cpthost"} },
	}
	sigs := active.Detect(nil)
	if len(sigs) != 1 || sigs[0].Provider != "Zoom" {
		t.Fatalf("expected Zoom cpthost signal, got %+v", sigs)
	}
}

func TestPipeWireUniversalInvariantsAndAntiFalsePositives(t *testing.T) {
	makeNode := func(state string, props map[string]any) PWObject {
		var o PWObject
		o.Type = "PipeWire:Interface:Node"
		o.Info.State = state
		o.Info.Props = props
		return o
	}

	t.Run("FullDuplexBrowserCall", func(t *testing.T) {
		nodes := []PWObject{
			makeNode("running", map[string]any{
				"media.class":                "Stream/Input/Audio",
				"application.process.id":     "4242",
				"application.process.binary": "firefox",
				"application.name":           "Firefox",
				"node.latency":               "480/48000", // 10ms
			}),
			makeNode("running", map[string]any{
				"media.class":                "Stream/Output/Audio",
				"application.process.id":     "4242",
				"application.process.binary": "firefox",
				"application.name":           "Firefox",
				"node.latency":               "480/48000",
			}),
		}
		sigs := AnalyzePipeWireNodes(nodes, nil)
		res := NewSignalFusionEngine(0.60).Evaluate(sigs)
		if !res.IsMeeting || res.Score < 0.85 {
			t.Fatalf("expected active full-duplex call, got active=%v score=%.2f", res.IsMeeting, res.Score)
		}
	})

	t.Run("MutedVideoCallCameraPlusAudio", func(t *testing.T) {
		nodes := []PWObject{
			makeNode("running", map[string]any{
				"media.class": "Video/Source",
				"media.role":  "Camera",
				"node.name":   "v4l2_input.pci-webcam",
			}),
			makeNode("running", map[string]any{
				"media.class":                "Stream/Output/Audio",
				"application.process.id":     "5000",
				"application.process.binary": "chromium",
				"application.name":           "Chromium",
			}),
		}
		sigs := AnalyzePipeWireNodes(nodes, nil)
		res := NewSignalFusionEngine(0.60).Evaluate(sigs)
		if !res.IsMeeting {
			t.Fatalf("expected muted video call detection, got active=%v score=%.2f sigs=%+v", res.IsMeeting, res.Score, sigs)
		}
	})

	t.Run("AntiFalsePositiveFirefoxYouTube18ms", func(t *testing.T) {
		// Firefox playing YouTube uses 900/48000 = 18.75ms playback-only!
		nodes := []PWObject{
			makeNode("running", map[string]any{
				"media.class":                "Stream/Output/Audio",
				"application.process.id":     "6000",
				"application.process.binary": "firefox",
				"application.name":           "Firefox",
				"node.latency":               "900/48000",
			}),
		}
		sigs := AnalyzePipeWireNodes(nodes, nil)
		res := NewSignalFusionEngine(0.60).Evaluate(sigs)
		if res.IsMeeting || res.Score >= 0.60 {
			t.Fatalf("YouTube playback MUST NOT trigger meeting: active=%v score=%.2f sigs=%+v", res.IsMeeting, res.Score, sigs)
		}
	})

	t.Run("AntiFalsePositiveExcludedOBSAndSelfPID", func(t *testing.T) {
		nodes := []PWObject{
			makeNode("running", map[string]any{
				"media.class":                "Stream/Input/Audio",
				"application.process.id":     "7000",
				"application.process.binary": "obs",
				"application.name":           "OBS Studio",
			}),
			makeNode("running", map[string]any{
				"media.class":                "Stream/Output/Audio",
				"application.process.id":     "7000",
				"application.process.binary": "obs",
				"application.name":           "OBS Studio",
			}),
			makeNode("running", map[string]any{
				"media.class":                "Stream/Input/Audio",
				"application.process.id":     "9999",
				"application.process.binary": "firefox",
				"application.name":           "Firefox",
			}),
			makeNode("running", map[string]any{
				"media.class":                "Stream/Output/Audio",
				"application.process.id":     "9999",
				"application.process.binary": "firefox",
				"application.name":           "Firefox",
			}),
		}
		sigs := AnalyzePipeWireNodes(nodes, map[int]struct{}{9999: {}})
		if len(sigs) != 0 {
			t.Fatalf("OBS and self-excluded PID should produce 0 signals, got %+v", sigs)
		}
	})
}

func TestStateMachineDebounceAndManualIdleRegression(t *testing.T) {
	origPrompt := runOSPromptFn
	runOSPromptFn = func(ctx context.Context, _ string, _ int, _ bool) string {
		<-ctx.Done()
		return "unsupported"
	}
	defer func() { runOSPromptFn = origPrompt }()

	cfg := config.DefaultConfig().Detector
	cfg.EnterDebounceSeconds = 2.0
	cfg.ExitDebounceSeconds = 5.0
	cfg.Mode = "prompt"

	stub := &stubDetector{name: "test", tier: TierNetworkCIDR}
	mgr := NewManager(cfg, func() bool { return false }, nil, nil, nil, nil)
	mgr.SetDetectorsForTest([]Detector{stub})

	base := time.Date(2026, 12, 15, 10, 0, 0, 0, time.UTC)

	// REGRESSION TEST: user manually starts and stops a recording while IDLE.
	// Previously this left manualOverride=true forever, blocking future meeting prompts!
	mgr.NotifyManualStart()
	mgr.NotifyManualStop()
	if st := mgr.Status(); st.ManualOverrideActive {
		t.Fatalf("regression: ManualOverrideActive stayed true after stopping manual recording in IDLE")
	}

	// Now a real Google Meet starts at t=0
	stub.sigs = []MeetingSignal{NewSignal("Google Meet", TierNetworkCIDR, "network_relay", 0.95, "test")}
	st0 := mgr.PollOnce(base)
	if st0.State != StateIDLE {
		t.Fatalf("expected IDLE at t=0 before debounce, got %s", st0.State)
	}
	st1 := mgr.PollOnce(base.Add(1 * time.Second))
	if st1.State != StateIDLE {
		t.Fatalf("expected IDLE at t=1s before 2s debounce, got %s", st1.State)
	}
	st2 := mgr.PollOnce(base.Add(2100 * time.Millisecond))
	if st2.State != StateInMeeting {
		t.Fatalf("expected IN_MEETING at t=2.1s, got %s", st2.State)
	}
	if !st2.PromptPending {
		t.Fatalf("expected PromptPending=true after entering meeting (not blocked by prior manual IDLE stop)")
	}

	// Signals clear -> must wait 5s before exiting to IDLE
	stub.sigs = nil
	if st := mgr.PollOnce(base.Add(4 * time.Second)); st.State != StateInMeeting {
		t.Fatalf("expected IN_MEETING during exit debounce, got %s", st.State)
	}
	if st := mgr.PollOnce(base.Add(10 * time.Second)); st.State != StateIDLE {
		t.Fatalf("expected IDLE after 5s exit debounce, got %s", st.State)
	}
}
