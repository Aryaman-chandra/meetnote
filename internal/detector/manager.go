package detector

import (
	"context"
	"fmt"
	"log"
	"net/netip"
	"os"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/audio"
	"github.com/Aryaman-chandra/meetnote/internal/config"
	"github.com/Aryaman-chandra/meetnote/internal/models"
)

func BuildDefaultDetectors(cfg config.DetectorConfig, browserRTC *BrowserRTCSignalDetector, getRecordingActive func() bool) []Detector {
	rules := append([]NetworkRule(nil), BuiltinNetworkRules...)
	for _, custom := range cfg.CustomRules {
		var cidrs []netip.Prefix
		for _, c := range custom.CIDRs {
			if p, err := netip.ParsePrefix(c); err == nil {
				cidrs = append(cidrs, p)
			}
		}
		var ports []PortRange
		for _, pr := range custom.PortRanges {
			if len(pr) == 2 {
				ports = append(ports, PortRange{Start: pr[0], End: pr[1]})
			}
		}
		rules = append(rules, NetworkRule{
			Provider:     custom.Provider,
			CIDRs:        cidrs,
			Ports:        ports,
			ProcessHints: custom.ProcessHints,
		})
	}

	var dets []Detector
	if browserRTC != nil {
		dets = append(dets, browserRTC)
	}
	dets = append(dets,
		&NetworkCIDRDetector{Rules: rules},
		&ZoomProcessDetector{},
	)
	switch runtime.GOOS {
	case "linux":
		dets = append(dets, &PipeWireInvariantDetector{})
	case "windows":
		dets = append(dets, &WindowsTelemetryDetector{})
	case "darwin":
		dets = append(dets, &MacOSTelemetryDetector{GetRecordingActive: getRecordingActive})
	}
	return dets
}

type Manager struct {
	mu          sync.Mutex
	cfg         config.DetectorConfig
	browserRTC  *BrowserRTCSignalDetector
	detectors   []Detector
	sm          *MeetingStateMachine
	lastChecked *time.Time

	promptPending      bool
	stopPromptPending  bool
	lastProvider       string
	promptDismissed    bool
	manualOverride     bool
	recordingSource    string
	activePromptCancel PromptCancelFunc
	warmUntil          time.Time

	getRecordingActive func() bool
	getExcludedPIDs    func() map[int]struct{}
	onStartRecording   func(title string) error
	onStopRecording    func() error
	onEvent            func(eventType string, payload any)

	wakeCh     chan struct{}
	cancelLoop context.CancelFunc
}

func NewManager(
	cfg config.DetectorConfig,
	getRecordingActive func() bool,
	getExcludedPIDs func() map[int]struct{},
	onStartRecording func(title string) error,
	onStopRecording func() error,
	onEvent func(eventType string, payload any),
) *Manager {
	brtc := NewBrowserRTCSignalDetector(20 * time.Second)
	if getExcludedPIDs == nil {
		getExcludedPIDs = func() map[int]struct{} { return map[int]struct{}{os.Getpid(): {}} }
	}
	if onEvent == nil {
		onEvent = func(string, any) {}
	}
	return &Manager{
		cfg:                cfg,
		browserRTC:         brtc,
		detectors:          BuildDefaultDetectors(cfg, brtc, getRecordingActive),
		sm:                 NewStateMachine(cfg.EnterDebounceSeconds, cfg.ExitDebounceSeconds, cfg.FusionThreshold),
		getRecordingActive: getRecordingActive,
		getExcludedPIDs:    getExcludedPIDs,
		onStartRecording:   onStartRecording,
		onStopRecording:    onStopRecording,
		onEvent:            onEvent,
		wakeCh:             make(chan struct{}, 1),
	}
}

func (m *Manager) UpdateConfig(cfg config.DetectorConfig) {
	m.mu.Lock()
	m.cfg = cfg
	m.sm.EnterDebounce = time.Duration(max(0, cfg.EnterDebounceSeconds) * float64(time.Second))
	m.sm.ExitDebounce = time.Duration(max(0, cfg.ExitDebounceSeconds) * float64(time.Second))
	m.sm.Fusion.Threshold = max(0.05, cfg.FusionThreshold)
	m.detectors = BuildDefaultDetectors(cfg, m.browserRTC, m.getRecordingActive)
	m.mu.Unlock()
}

func (m *Manager) SetDetectorsForTest(dets []Detector) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.detectors = dets
}

func (m *Manager) TriggerImmediatePoll(_ string) {
	m.mu.Lock()
	wu := time.Now().Add(6 * time.Second)
	if wu.After(m.warmUntil) {
		m.warmUntil = wu
	}
	m.mu.Unlock()
	select {
	case m.wakeCh <- struct{}{}:
	default:
	}
}

func (m *Manager) IngestBrowserRTCSignal(req models.BrowserRTCSignalRequest) DetectorStatus {
	explicit := ""
	if req.Provider != nil {
		explicit = *req.Provider
	}
	m.browserRTC.Ingest(req.Active, req.Origin, explicit, req.HasAudio, req.HasVideo, req.ICEState, time.Now())
	m.TriggerImmediatePoll("browser_rtc")
	return m.Status()
}

func (m *Manager) Status() DetectorStatus {
	m.mu.Lock()
	defer m.mu.Unlock()
	recActive := m.getRecordingActive()
	if !recActive && m.recordingSource != "" {
		m.recordingSource = ""
	}
	var lastProv, recSrc *string
	if m.lastProvider != "" {
		v := m.lastProvider
		lastProv = &v
	}
	if m.recordingSource != "" {
		v := m.recordingSource
		recSrc = &v
	}
	sigs := m.sm.Signals
	if sigs == nil {
		sigs = []MeetingSignal{}
	}
	return DetectorStatus{
		Enabled:                   m.cfg.Enabled,
		State:                     m.sm.State,
		Provider:                  m.sm.Provider,
		Tier:                      m.sm.Tier,
		Confidence:                m.sm.Confidence,
		Threshold:                 m.sm.Fusion.Threshold,
		Signals:                   sigs,
		Since:                     m.sm.Since,
		PromptPending:             m.promptPending,
		StopPromptPending:         m.stopPromptPending,
		LastProvider:              lastProv,
		PromptDismissedForSession: m.promptDismissed,
		ManualOverrideActive:      m.manualOverride,
		RecordingActive:           recActive,
		RecordingSource:           recSrc,
		LastCheckedAt:             m.lastChecked,
	}
}

func (m *Manager) cancelPromptLocked() {
	m.promptPending = false
	m.stopPromptPending = false
	if m.activePromptCancel != nil {
		m.activePromptCancel()
		m.activePromptCancel = nil
	}
}

func (m *Manager) emitStatus() {
	m.onEvent("detector_status", m.Status())
}

func (m *Manager) NotifyManualStart() {
	m.mu.Lock()
	m.cancelPromptLocked()
	m.recordingSource = "manual"
	m.manualOverride = true
	m.mu.Unlock()
	m.emitStatus()
}

func (m *Manager) NotifyManualStop() {
	m.mu.Lock()
	m.cancelPromptLocked()
	m.recordingSource = ""
	if m.sm.State == StateInMeeting {
		// Suppress re-prompting for the rest of THIS meeting only
		m.manualOverride = true
		m.promptDismissed = true
	} else {
		// Never leave override stuck after stopping a non-meeting recording while IDLE
		m.manualOverride = false
		m.promptDismissed = false
	}
	m.mu.Unlock()
	m.emitStatus()
}

func (m *Manager) ConfirmPrompt() bool {
	m.mu.Lock()
	m.cancelPromptLocked()
	if m.getRecordingActive() {
		m.mu.Unlock()
		return false
	}
	prov := "Meeting"
	if m.sm.Provider != nil && *m.sm.Provider != "" {
		prov = *m.sm.Provider
	}
	m.recordingSource = "detector_confirmed"
	m.manualOverride = false
	m.mu.Unlock()

	if err := m.onStartRecording(prov + " Meeting"); err != nil {
		log.Printf("Failed to start recording after prompt confirmation: %v", err)
		m.mu.Lock()
		m.recordingSource = ""
		m.mu.Unlock()
		m.emitStatus()
		return false
	}
	m.emitStatus()
	return true
}

func (m *Manager) DismissPrompt() {
	m.mu.Lock()
	m.cancelPromptLocked()
	m.promptDismissed = true
	m.mu.Unlock()
	m.emitStatus()
}

func (m *Manager) ConfirmStopPrompt() bool {
	m.mu.Lock()
	m.cancelPromptLocked()
	if !m.getRecordingActive() {
		m.mu.Unlock()
		return false
	}
	m.recordingSource = ""
	m.mu.Unlock()

	if err := m.onStopRecording(); err != nil {
		log.Printf("Failed to stop recording on meeting-end confirm: %v", err)
		m.emitStatus()
		return false
	}
	m.emitStatus()
	return true
}

func (m *Manager) KeepRecordingPrompt() {
	m.mu.Lock()
	m.cancelPromptLocked()
	m.mu.Unlock()
	m.emitStatus()
}

func (m *Manager) Respond(action string) (DetectorStatus, error) {
	switch strings.ToLower(strings.TrimSpace(action)) {
	case "confirm", "record", "yes":
		m.ConfirmPrompt()
	case "dismiss", "no", "cancel":
		m.DismissPrompt()
	case "confirm_stop", "stop", "stop_recording":
		m.ConfirmStopPrompt()
	case "keep", "keep_recording":
		m.KeepRecordingPrompt()
	default:
		return DetectorStatus{}, fmt.Errorf("unknown detector prompt action: %s", action)
	}
	return m.Status(), nil
}

func (m *Manager) PollOnce(now time.Time) DetectorStatus {
	if now.IsZero() {
		now = time.Now()
	}
	excluded := m.getExcludedPIDs()

	m.mu.Lock()
	dets := append([]Detector(nil), m.detectors...)
	m.mu.Unlock()

	var allSignals []MeetingSignal
	for _, d := range dets {
		allSignals = append(allSignals, d.Detect(excluded)...)
	}

	var (
		shouldPrompt     bool
		shouldAutoStart  bool
		shouldAutoStop   bool
		shouldStopPrompt bool
		shouldEndNotify  bool
		providerAction   string
		timeoutSec       int
	)

	m.mu.Lock()
	checked := models.UTCNow()
	m.lastChecked = &checked
	tr := m.sm.Update(allSignals, now)
	recActive := m.getRecordingActive()
	timeoutSec = m.cfg.PromptTimeoutSeconds
	if timeoutSec <= 0 {
		timeoutSec = 25
	}

	if tr.Changed && tr.NewState == StateInMeeting {
		providerAction = tr.Provider
		if providerAction == "" {
			providerAction = "Meeting"
		}
		m.lastProvider = providerAction
		m.stopPromptPending = false
		log.Printf("Detector IDLE -> IN_MEETING: provider=%s confidence=%.2f/%.2f (mode=%s rec=%v override=%v dismissed=%v)",
			providerAction, tr.Confidence, m.sm.Fusion.Threshold, m.cfg.Mode, recActive, m.manualOverride, m.promptDismissed)
		if !recActive && !m.manualOverride && !m.promptDismissed {
			switch m.cfg.Mode {
			case "prompt":
				m.promptPending = true
				shouldPrompt = true
			case "auto_record":
				m.recordingSource = "detector_auto"
				shouldAutoStart = true
			}
		}
	} else if tr.Changed && tr.NewState == StateIDLE {
		m.cancelPromptLocked()
		ended := tr.Provider
		if ended == "" {
			ended = m.lastProvider
		}
		if ended == "" {
			ended = "Meeting"
		}
		providerAction = ended
		m.lastProvider = ended
		wasDetStarted := m.recordingSource == "detector_confirmed" || m.recordingSource == "detector_auto"
		log.Printf("Detector IN_MEETING -> IDLE: provider=%s (rec=%v detector_started=%v)", ended, recActive, wasDetStarted)

		m.promptDismissed = false
		m.manualOverride = false

		if recActive {
			endPolicy := strings.ToLower(m.cfg.OnMeetingEnd)
			if endPolicy == "" {
				endPolicy = "auto_stop"
			}
			if !m.cfg.AutoStopOnMeetingEnd && endPolicy == "auto_stop" {
				endPolicy = "prompt"
			}
			switch endPolicy {
			case "auto_stop":
				if wasDetStarted {
					shouldAutoStop = true
					m.recordingSource = ""
				} else {
					m.stopPromptPending = true
					shouldStopPrompt = true
				}
			case "prompt":
				m.stopPromptPending = true
				shouldStopPrompt = true
			case "notify":
				shouldEndNotify = true
			}
		}
	}
	m.mu.Unlock()

	switch {
	case shouldPrompt:
		cancel := showConfirmationPopup(providerAction, timeoutSec, func() { m.ConfirmPrompt() }, m.DismissPrompt)
		m.mu.Lock()
		m.activePromptCancel = cancel
		m.mu.Unlock()
		m.onEvent("meeting_prompt", map[string]any{
			"provider": providerAction,
			"message":  fmt.Sprintf("%s detected. Are you in a meeting? Start recording notes?", providerAction),
		})
	case shouldAutoStart:
		if err := m.onStartRecording(providerAction + " Meeting"); err != nil {
			log.Printf("Auto-record start failed: %v", err)
			m.mu.Lock()
			m.recordingSource = ""
			m.mu.Unlock()
		}
	case shouldAutoStop:
		if err := m.onStopRecording(); err != nil {
			log.Printf("Auto-stop on meeting end failed: %v", err)
		} else {
			m.onEvent("meeting_ended", map[string]any{"provider": providerAction, "action": "auto_stopped"})
		}
	case shouldStopPrompt:
		cancel := showMeetingEndPopup(providerAction, timeoutSec, func() { m.ConfirmStopPrompt() }, m.KeepRecordingPrompt)
		m.mu.Lock()
		m.activePromptCancel = cancel
		m.mu.Unlock()
		m.onEvent("meeting_end_prompt", map[string]any{
			"provider": providerAction,
			"message":  fmt.Sprintf("%s ended, but MeetNote is still recording. Stop and save?", providerAction),
		})
	case shouldEndNotify:
		audio.SendNotification("Meeting Ended", fmt.Sprintf("%s ended — still recording. Press your hotkey to stop.", providerAction), true, "normal")
		m.onEvent("meeting_ended", map[string]any{"provider": providerAction, "action": "notified"})
	case tr.Changed && tr.NewState == StateIDLE:
		m.onEvent("meeting_ended", map[string]any{"provider": providerAction, "action": "idle"})
	}

	if tr.Changed {
		m.emitStatus()
	}
	return m.Status()
}

func (m *Manager) nextPollDelay(now time.Time) time.Duration {
	m.mu.Lock()
	defer m.mu.Unlock()
	active := max(0.5, m.cfg.PollIntervalSeconds)
	idle := max(active, m.cfg.IdlePollIntervalSeconds)
	if rem, pending := m.sm.SecondsUntilTransition(now); pending {
		d := min(active, rem+0.05)
		if d < 0.2 {
			d = 0.2
		}
		return time.Duration(d * float64(time.Second))
	}
	if m.sm.State == StateInMeeting {
		return time.Duration(active * float64(time.Second))
	}
	if now.Before(m.warmUntil) {
		return time.Duration(min(0.75, active) * float64(time.Second))
	}
	return time.Duration(idle * float64(time.Second))
}

func (m *Manager) StartBackground(parent context.Context) {
	m.mu.Lock()
	if m.cancelLoop != nil {
		m.mu.Unlock()
		return
	}
	ctx, cancel := context.WithCancel(parent)
	m.cancelLoop = cancel
	eventDriven := m.cfg.EventDriven
	m.mu.Unlock()

	if eventDriven {
		startOSEventWatcher(ctx, m.TriggerImmediatePoll)
	}

	go func() {
		for {
			m.mu.Lock()
			enabled := m.cfg.Enabled
			m.mu.Unlock()
			if enabled {
				m.PollOnce(time.Now())
			}
			delay := m.nextPollDelay(time.Now())
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-m.wakeCh:
				timer.Stop()
				// Brief 150ms coalesce window so bursty stream opens settle into 1 poll
				select {
				case <-ctx.Done():
					return
				case <-time.After(150 * time.Millisecond):
				}
			case <-timer.C:
			}
		}
	}()
}

func (m *Manager) StopBackground() {
	m.mu.Lock()
	m.cancelPromptLocked()
	cancel := m.cancelLoop
	m.cancelLoop = nil
	m.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}
