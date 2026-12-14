// Package detector implements MeetNote's universal, 100% local, weighted
// signal-fusion meeting detector with zero screen scraping and zero audio recording.
package detector

import (
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

type PresenceState string

const (
	StateIDLE      PresenceState = "IDLE"
	StateInMeeting PresenceState = "IN_MEETING"
)

type SignalTier string

const (
	TierBrowserRTC      SignalTier = "browser_rtc"
	TierNetworkCIDR     SignalTier = "network_cidr"
	TierNativeInvariant SignalTier = "native_invariant"
	TierOSInvariant     SignalTier = "os_invariant"
	TierMediaFallback   SignalTier = "media_fallback"
)

type UDPSocketEntry struct {
	RemoteIP    string `json:"remote_ip"`
	RemotePort  int    `json:"remote_port"`
	LocalPort   int    `json:"local_port"`
	PID         *int   `json:"pid,omitempty"`
	ProcessName string `json:"process_name,omitempty"`
	Inode       int64  `json:"inode,omitempty"`
}

type MeetingSignal struct {
	Provider       string     `json:"provider"`
	Tier           SignalTier `json:"tier"`
	Reason         string     `json:"reason"`
	Kind           string     `json:"kind"`
	Weight         float64    `json:"weight"`
	PID            *int       `json:"pid"`
	ProcessName    *string    `json:"process_name"`
	RemoteEndpoint *string    `json:"remote_endpoint"`
	DetectedAt     time.Time  `json:"detected_at"`
}

func NewSignal(provider string, tier SignalTier, kind string, weight float64, reason string) MeetingSignal {
	return MeetingSignal{
		Provider:   provider,
		Tier:       tier,
		Kind:       kind,
		Weight:     weight,
		Reason:     reason,
		DetectedAt: models.UTCNow(),
	}
}

type DetectorStatus struct {
	Enabled                   bool            `json:"enabled"`
	State                     PresenceState   `json:"state"`
	Provider                  *string         `json:"provider"`
	Tier                      *SignalTier     `json:"tier"`
	Confidence                float64         `json:"confidence"`
	Threshold                 float64         `json:"threshold"`
	Signals                   []MeetingSignal `json:"signals"`
	Since                     *time.Time      `json:"since"`
	PromptPending             bool            `json:"prompt_pending"`
	StopPromptPending         bool            `json:"stop_prompt_pending"`
	LastProvider              *string         `json:"last_provider"`
	PromptDismissedForSession bool            `json:"prompt_dismissed_for_session"`
	ManualOverrideActive      bool            `json:"manual_override_active"`
	RecordingActive           bool            `json:"recording_active"`
	RecordingSource           *string         `json:"recording_source"`
	LastCheckedAt             *time.Time      `json:"last_checked_at"`
}

type Detector interface {
	Name() string
	Tier() SignalTier
	Detect(excludedPIDs map[int]struct{}) []MeetingSignal
}
