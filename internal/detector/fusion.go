package detector

import (
	"math"
	"sort"
	"strings"
)

var tierPriority = map[SignalTier]int{
	TierBrowserRTC:      0,
	TierNetworkCIDR:     1,
	TierNativeInvariant: 2,
	TierOSInvariant:     3,
	TierMediaFallback:   4,
}

var genericProviderPrefixes = []string{
	"meeting (", "webrtc call", "active ", "audio ", "video ", "bluetooth ", "web call (", "call (",
}

func IsSpecificProvider(provider string) bool {
	low := strings.ToLower(strings.TrimSpace(provider))
	if low == "" || low == "meeting" || low == "active call" || low == "unknown" {
		return false
	}
	for _, p := range genericProviderPrefixes {
		if strings.HasPrefix(low, p) {
			return false
		}
	}
	return true
}

func tierRank(t SignalTier) int {
	if r, ok := tierPriority[t]; ok {
		return r
	}
	return 99
}

type FusionDecision struct {
	IsMeeting bool
	Score     float64
	Threshold float64
	Primary   *MeetingSignal
	Signals   []MeetingSignal
}

type SignalFusionEngine struct {
	Threshold float64
}

func NewSignalFusionEngine(threshold float64) *SignalFusionEngine {
	if threshold < 0.05 {
		threshold = 0.80
	}
	return &SignalFusionEngine{Threshold: threshold}
}

func signalBetter(a, b MeetingSignal) bool {
	aSpec := IsSpecificProvider(a.Provider)
	bSpec := IsSpecificProvider(b.Provider)
	if aSpec != bSpec {
		return aSpec
	}
	ra, rb := tierRank(a.Tier), tierRank(b.Tier)
	if ra != rb {
		return ra < rb
	}
	return a.Weight > b.Weight
}

func (f *SignalFusionEngine) Evaluate(raw []MeetingSignal) FusionDecision {
	if len(raw) == 0 {
		return FusionDecision{Threshold: f.Threshold, Signals: []MeetingSignal{}}
	}

	ordered := append([]MeetingSignal(nil), raw...)
	sort.SliceStable(ordered, func(i, j int) bool { return signalBetter(ordered[i], ordered[j]) })

	type dedupKey struct{ kind, provider, scope string }
	seen := make(map[dedupKey]struct{}, len(ordered))
	deduped := make([]MeetingSignal, 0, len(ordered))

	for _, sig := range ordered {
		scope := sig.Provider
		if sig.ProcessName != nil && *sig.ProcessName != "" {
			scope = *sig.ProcessName
		} else if sig.RemoteEndpoint != nil && *sig.RemoteEndpoint != "" {
			scope = *sig.RemoteEndpoint
		}
		k := dedupKey{
			kind:     sig.Kind,
			provider: strings.ToLower(strings.TrimSpace(sig.Provider)),
			scope:    strings.ToLower(strings.TrimSpace(scope)),
		}
		if _, exists := seen[k]; exists {
			continue
		}
		seen[k] = struct{}{}
		deduped = append(deduped, sig)
	}

	bestByKind := make(map[string]float64)
	for _, sig := range deduped {
		if sig.Weight > bestByKind[sig.Kind] {
			bestByKind[sig.Kind] = sig.Weight
		}
	}
	if _, ok := bestByKind["camera_and_audio"]; ok {
		delete(bestByKind, "camera_active")
		delete(bestByKind, "speaker_playback")
	}
	if _, ok := bestByKind["full_duplex_audio"]; ok {
		delete(bestByKind, "speaker_playback")
	}
	if _, ok := bestByKind["mic_and_webrtc_udp"]; ok {
		delete(bestByKind, "speaker_playback")
	}
	if _, ok := bestByKind["listen_only_webrtc_udp"]; ok {
		delete(bestByKind, "speaker_playback")
	}

	var score float64
	for _, w := range bestByKind {
		score += w
	}
	score = math.Round(score*1000) / 1000
	isMeeting := score >= f.Threshold

	var primary *MeetingSignal
	if isMeeting && len(deduped) > 0 {
		p := deduped[0]
		primary = &p
	}
	return FusionDecision{
		IsMeeting: isMeeting,
		Score:     score,
		Threshold: f.Threshold,
		Primary:   primary,
		Signals:   deduped,
	}
}
