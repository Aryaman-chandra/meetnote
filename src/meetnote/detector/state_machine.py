"""Debounced IDLE <-> IN_MEETING state machine."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from meetnote.detector.base import MeetingSignal, PresenceState, SignalTier
from meetnote.detector.fusion import TIER_PRIORITY, SignalFusionEngine, is_specific_provider
from meetnote.models import utc_now


@dataclass
class StateTransition:
    changed: bool
    old_state: PresenceState
    new_state: PresenceState
    provider: str | None = None
    tier: SignalTier | None = None
    confidence: float = 0.0
    signals: list[MeetingSignal] = field(default_factory=list)


class MeetingStateMachine:
    """
    Weighted-fusion debounced state machine:
    - Evaluates all signals through `SignalFusionEngine` (`score >= fusion_threshold`)
    - IDLE -> IN_MEETING after fused confidence holds continuously for `enter_debounce_seconds` (default 5s)
    - IN_MEETING -> IDLE after fused confidence stays below threshold for `exit_debounce_seconds` (default 10s)
    """

    def __init__(
        self,
        *,
        enter_debounce_seconds: float = 5.0,
        exit_debounce_seconds: float = 10.0,
        fusion_threshold: float = 0.80,
    ) -> None:
        self.enter_debounce_seconds = max(0.0, enter_debounce_seconds)
        self.exit_debounce_seconds = max(0.0, exit_debounce_seconds)
        self._fusion = SignalFusionEngine(threshold=fusion_threshold)

        self.state: PresenceState = PresenceState.IDLE
        self.provider: str | None = None
        self.tier: SignalTier | None = None
        self.confidence: float = 0.0
        self.signals: list[MeetingSignal] = []
        self.since: datetime | None = None

        self._candidate_enter_since: float | None = None
        self._candidate_exit_since: float | None = None

    @property
    def fusion_threshold(self) -> float:
        return self._fusion.threshold

    @fusion_threshold.setter
    def fusion_threshold(self, value: float) -> None:
        self._fusion.threshold = max(0.05, float(value))

    @property
    def has_pending_transition(self) -> bool:
        """True while debouncing a candidate IDLE->IN_MEETING or IN_MEETING->IDLE transition."""
        return self._candidate_enter_since is not None or self._candidate_exit_since is not None

    @staticmethod
    def _pick_primary_signal(signals: list[MeetingSignal]) -> MeetingSignal | None:
        if not signals:
            return None
        return min(
            signals,
            key=lambda s: (
                0 if is_specific_provider(s.provider) else 1,
                TIER_PRIORITY.get(s.tier, 99),
                -s.weight,
            ),
        )

    def update(
        self,
        signals: list[MeetingSignal],
        *,
        now: float | None = None,
    ) -> StateTransition:
        t = time.monotonic() if now is None else now
        old_state = self.state
        decision = self._fusion.evaluate(signals)
        self.confidence = decision.score
        has_signal = decision.is_meeting
        primary = decision.primary
        fused_signals = decision.signals

        if self.state == PresenceState.IDLE:
            self._candidate_exit_since = None
            if has_signal and primary is not None:
                if self._candidate_enter_since is None:
                    self._candidate_enter_since = t
                if (t - self._candidate_enter_since) >= self.enter_debounce_seconds:
                    self.state = PresenceState.IN_MEETING
                    self.provider = primary.provider
                    self.tier = primary.tier
                    self.signals = list(fused_signals)
                    self.since = utc_now()
                    self._candidate_enter_since = None
                    return StateTransition(
                        changed=True,
                        old_state=old_state,
                        new_state=self.state,
                        provider=self.provider,
                        tier=self.tier,
                        confidence=self.confidence,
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
                confidence=self.confidence,
                signals=list(fused_signals),
            )

        # Currently IN_MEETING
        self._candidate_enter_since = None
        if has_signal and primary is not None:
            self._candidate_exit_since = None
            self.signals = list(fused_signals)
            # Upgrade provider if a more specific platform or higher-priority tier appears
            cur_specific = is_specific_provider(self.provider or "")
            new_specific = is_specific_provider(primary.provider)
            if (
                self.tier is None
                or (new_specific and not cur_specific)
                or (
                    new_specific == cur_specific
                    and TIER_PRIORITY.get(primary.tier, 99) <= TIER_PRIORITY.get(self.tier, 99)
                )
            ):
                self.provider = primary.provider
                self.tier = primary.tier
            return StateTransition(
                changed=False,
                old_state=old_state,
                new_state=self.state,
                provider=self.provider,
                tier=self.tier,
                confidence=self.confidence,
                signals=self.signals,
            )

        # Confidence fell below threshold while IN_MEETING -> debounce exit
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
                confidence=self.confidence,
                signals=[],
            )

        return StateTransition(
            changed=False,
            old_state=old_state,
            new_state=self.state,
            provider=self.provider,
            tier=self.tier,
            confidence=self.confidence,
            signals=self.signals,
        )
