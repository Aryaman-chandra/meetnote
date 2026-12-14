package detector

import (
	"time"

	"github.com/Aryaman-chandra/meetnote/internal/models"
)

type StateTransition struct {
	Changed    bool
	OldState   PresenceState
	NewState   PresenceState
	Provider   string
	Tier       *SignalTier
	Confidence float64
	Signals    []MeetingSignal
}

type MeetingStateMachine struct {
	EnterDebounce time.Duration
	ExitDebounce  time.Duration
	Fusion        *SignalFusionEngine

	State      PresenceState
	Provider   *string
	Tier       *SignalTier
	Confidence float64
	Signals    []MeetingSignal
	Since      *time.Time

	candEnterSince *time.Time
	candExitSince  *time.Time
}

func NewStateMachine(enterSec, exitSec, fusionThreshold float64) *MeetingStateMachine {
	return &MeetingStateMachine{
		EnterDebounce: time.Duration(max(0, enterSec) * float64(time.Second)),
		ExitDebounce:  time.Duration(max(0, exitSec) * float64(time.Second)),
		Fusion:        NewSignalFusionEngine(fusionThreshold),
		State:         StateIDLE,
		Signals:       []MeetingSignal{},
	}
}

func (sm *MeetingStateMachine) HasPendingTransition() bool {
	return sm.candEnterSince != nil || sm.candExitSince != nil
}

func (sm *MeetingStateMachine) SecondsUntilTransition(now time.Time) (float64, bool) {
	if now.IsZero() {
		now = time.Now()
	}
	if sm.candEnterSince != nil {
		rem := sm.EnterDebounce - now.Sub(*sm.candEnterSince)
		if rem < 0 {
			rem = 0
		}
		return rem.Seconds(), true
	}
	if sm.candExitSince != nil {
		rem := sm.ExitDebounce - now.Sub(*sm.candExitSince)
		if rem < 0 {
			rem = 0
		}
		return rem.Seconds(), true
	}
	return 0, false
}

func (sm *MeetingStateMachine) Update(signals []MeetingSignal, now time.Time) StateTransition {
	if now.IsZero() {
		now = time.Now()
	}
	oldState := sm.State
	dec := sm.Fusion.Evaluate(signals)
	sm.Confidence = dec.Score

	if sm.State == StateIDLE {
		sm.candExitSince = nil
		if dec.IsMeeting && dec.Primary != nil {
			if sm.candEnterSince == nil {
				t := now
				sm.candEnterSince = &t
			}
			if now.Sub(*sm.candEnterSince) >= sm.EnterDebounce {
				sm.State = StateInMeeting
				p := dec.Primary.Provider
				tier := dec.Primary.Tier
				sm.Provider = &p
				sm.Tier = &tier
				sm.Signals = dec.Signals
				s := models.UTCNow()
				sm.Since = &s
				sm.candEnterSince = nil
				return StateTransition{
					Changed:    true,
					OldState:   oldState,
					NewState:   sm.State,
					Provider:   p,
					Tier:       &tier,
					Confidence: sm.Confidence,
					Signals:    sm.Signals,
				}
			}
		} else {
			sm.candEnterSince = nil
		}
		return StateTransition{
			Changed:    false,
			OldState:   oldState,
			NewState:   sm.State,
			Confidence: sm.Confidence,
			Signals:    dec.Signals,
		}
	}

	// Currently IN_MEETING
	sm.candEnterSince = nil
	if dec.IsMeeting && dec.Primary != nil {
		sm.candExitSince = nil
		sm.Signals = dec.Signals
		curSpec := sm.Provider != nil && IsSpecificProvider(*sm.Provider)
		newSpec := IsSpecificProvider(dec.Primary.Provider)
		if sm.Tier == nil || (newSpec && !curSpec) || (newSpec == curSpec && tierRank(dec.Primary.Tier) <= tierRank(*sm.Tier)) {
			p := dec.Primary.Provider
			tier := dec.Primary.Tier
			sm.Provider = &p
			sm.Tier = &tier
		}
		prov := ""
		if sm.Provider != nil {
			prov = *sm.Provider
		}
		return StateTransition{
			Changed:    false,
			OldState:   oldState,
			NewState:   sm.State,
			Provider:   prov,
			Tier:       sm.Tier,
			Confidence: sm.Confidence,
			Signals:    sm.Signals,
		}
	}

	if sm.candExitSince == nil {
		t := now
		sm.candExitSince = &t
	}
	if now.Sub(*sm.candExitSince) >= sm.ExitDebounce {
		prevProv := ""
		if sm.Provider != nil {
			prevProv = *sm.Provider
		}
		sm.State = StateIDLE
		sm.Provider = nil
		sm.Tier = nil
		sm.Signals = []MeetingSignal{}
		s := models.UTCNow()
		sm.Since = &s
		sm.candExitSince = nil
		return StateTransition{
			Changed:    true,
			OldState:   oldState,
			NewState:   sm.State,
			Provider:   prevProv,
			Confidence: sm.Confidence,
			Signals:    []MeetingSignal{},
		}
	}

	prov := ""
	if sm.Provider != nil {
		prov = *sm.Provider
	}
	return StateTransition{
		Changed:    false,
		OldState:   oldState,
		NewState:   sm.State,
		Provider:   prov,
		Tier:       sm.Tier,
		Confidence: sm.Confidence,
		Signals:    sm.Signals,
	}
}
