"""Debounced IDLE <-> IN_MEETING state machine."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from meetnote.detector.base import MeetingSignal, PresenceState, SignalTier
from meetnote.models import utc_now

_TIER_PRIORITY = {
    SignalTier.NETWORK_CIDR: 1,
    SignalTier.NATIVE_INVARIANT: 2,
    SignalTier.MEDIA_FALLBACK: 3,
}


@dataclass
class StateTransition:
    changed: bool
    old_state: PresenceState
    new_state: PresenceState
    provider: str | None = None
    tier: SignalTier | None = None
    signals: list[MeetingSignal] = field(default_factory=list)


class MeetingStateMachine:
    """
    Deterministic debounced state machine:
    - IDLE -> IN_MEETING after signal holds continuously for `enter_debounce_seconds` (default 5s)
    - IN_MEETING -> IDLE after signal stays absent continuously for `exit_debounce_seconds` (default 10s)
    """

    def __init__(
        self,
        *,
        enter_debounce_seconds: float = 5.0,
        exit_debounce_seconds: float = 10.0,
    ) -> None:
        self.enter_debounce_seconds = max(0.0, enter_debounce_seconds)
        self.exit_debounce_seconds = max(0.0, exit_debounce_seconds)

        self.state: PresenceState = PresenceState.IDLE
        self.provider: str | None = None
        self.tier: SignalTier | None = None
        self.signals: list[MeetingSignal] = []
        self.since: datetime | None = None

        self._candidate_enter_since: float | None = None
        self._candidate_exit_since: float | None = None

    @property
    def has_pending_transition(self) -> bool:
        """True while debouncing a candidate IDLE->IN_MEETING or IN_MEETING->IDLE transition."""
        return self._candidate_enter_since is not None or self._candidate_exit_since is not None

    @staticmethod
    def _pick_primary_signal(signals: list[MeetingSignal]) -> MeetingSignal | None:
        if not signals:
            return None
        return min(signals, key=lambda s: _TIER_PRIORITY.get(s.tier, 99))

    def update(
        self,
        signals: list[MeetingSignal],
        *,
        now: float | None = None,
    ) -> StateTransition:
        t = time.monotonic() if now is None else now
        old_state = self.state
        has_signal = len(signals) > 0
        primary = self._pick_primary_signal(signals)

        if self.state == PresenceState.IDLE:
            self._candidate_exit_since = None
            if has_signal and primary is not None:
                if self._candidate_enter_since is None:
                    self._candidate_enter_since = t
                if (t - self._candidate_enter_since) >= self.enter_debounce_seconds:
                    self.state = PresenceState.IN_MEETING
                    self.provider = primary.provider
                    self.tier = primary.tier
                    self.signals = list(signals)
                    self.since = utc_now()
                    self._candidate_enter_since = None
                    return StateTransition(
                        changed=True,
                        old_state=old_state,
                        new_state=self.state,
                        provider=self.provider,
                        tier=self.tier,
                        signals=self.signals,
                    )
            else:
                self._candidate_enter_since = None
            return StateTransition(
                changed=False,
                old_state=old_state,
                new_state=self.state,
                provider=self.provider,
                tier=self.tier,
                signals=list(signals),
            )

        # Currently IN_MEETING
        self._candidate_enter_since = None
        if has_signal and primary is not None:
            self._candidate_exit_since = None
            self.signals = list(signals)
            # Upgrade provider if a higher-priority deterministic tier appears (e.g. fallback -> Google Meet CIDR)
            if self.tier is None or _TIER_PRIORITY.get(primary.tier, 99) <= _TIER_PRIORITY.get(self.tier, 99):
                self.provider = primary.provider
                self.tier = primary.tier
            return StateTransition(
                changed=False,
                old_state=old_state,
                new_state=self.state,
                provider=self.provider,
                tier=self.tier,
                signals=self.signals,
            )

        # No signal observed while IN_MEETING -> debounce exit
        if self._candidate_exit_since is None:
            self._candidate_exit_since = t
        if (t - self._candidate_exit_since) >= self.exit_debounce_seconds:
            self.state = PresenceState.IDLE
            prev_provider = self.provider
            self.provider = None
            self.tier = None
            self.signals = []
            self.since = utc_now()
            self._candidate_exit_since = None
            return StateTransition(
                changed=True,
                old_state=old_state,
                new_state=self.state,
                provider=prev_provider,
                tier=None,
                signals=[],
            )

        return StateTransition(
            changed=False,
            old_state=old_state,
            new_state=self.state,
            provider=self.provider,
            tier=self.tier,
            signals=self.signals,
        )
