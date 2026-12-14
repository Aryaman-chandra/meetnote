"""Weighted Signal Fusion Engine for platform-agnostic meeting detection.

Combines deterministic platform signals (CIDR relays, Zoom CptHost, Browser RTC,
Windows ConsentStore) with universal physical invariants of real-time conferencing
(full-duplex audio, low-latency audio quantum / Communication role, camera+audio
co-activation, Bluetooth HFP/HSP switch, non-443 WebRTC UDP) while preventing
duplicate counting and passive-media false positives (YouTube, Spotify, OBS).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from meetnote.detector.base import MeetingSignal, SignalTier

TIER_PRIORITY: dict[SignalTier, int] = {
    SignalTier.BROWSER_RTC: 0,
    SignalTier.NETWORK_CIDR: 1,
    SignalTier.NATIVE_INVARIANT: 2,
    SignalTier.OS_INVARIANT: 3,
    SignalTier.MEDIA_FALLBACK: 4,
}

# Generic provider labels that should defer to a named platform when both exist
_GENERIC_PROVIDER_PREFIXES = (
    "meeting (",
    "webrtc call",
    "active ",
    "audio ",
    "video ",
    "bluetooth ",
    "web call (",
    "call (",
)


def is_specific_provider(provider: str) -> bool:
    """Return True if the provider identifies a concrete platform (e.g. 'Google Meet', 'Zoom')."""
    low = (provider or "").strip().lower()
    if not low or low in ("meeting", "active call", "unknown"):
        return False
    return not any(low.startswith(p) for p in _GENERIC_PROVIDER_PREFIXES)


@dataclass
class FusionDecision:
    is_meeting: bool
    score: float
    threshold: float
    primary: MeetingSignal | None = None
    signals: list[MeetingSignal] = field(default_factory=list)


class SignalFusionEngine:
    """
    Deduplicates overlapping invariant evidence and fuses distinct real-time
    conferencing signals into a single confidence score.

    Key anti-false-positive rule:
      Each invariant `kind` (e.g. `speaker_playback`, `low_latency_voice`,
      `full_duplex_audio`) contributes AT MOST ONCE per evaluation cycle (taking
      the max weight observed for that kind). That guarantees 10 open YouTube
      tabs (`speaker_playback = 0.35`) never sum to `3.50` — they stay `0.35 < 0.80`!
    """

    def __init__(self, *, threshold: float = 0.80) -> None:
        self.threshold = max(0.05, float(threshold))

    def evaluate(self, raw_signals: list[MeetingSignal]) -> FusionDecision:
        if not raw_signals:
            return FusionDecision(
                is_meeting=False,
                score=0.0,
                threshold=self.threshold,
                primary=None,
                signals=[],
            )

        # 1. Deduplicate identical (kind, provider, process) signals while preserving
        #    all distinct named platform detections for display.
        deduped: list[MeetingSignal] = []
        seen_keys: set[tuple[str, str, str]] = set()
        # Sort strongest first so deduplication keeps the highest-tier/highest-weight entry
        ordered = sorted(
            raw_signals,
            key=lambda s: (
                0 if is_specific_provider(s.provider) else 1,
                TIER_PRIORITY.get(s.tier, 99),
                -s.weight,
            ),
        )
        for sig in ordered:
            scope = (sig.process_name or sig.remote_endpoint or sig.provider).strip().lower()
            key = (sig.kind, sig.provider.strip().lower(), scope)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            deduped.append(sig)

        # 2. Compute fused confidence: max weight per distinct invariant `kind`.
        #    Note: if two detectors report the same physical fact under different kinds
        #    that subsume each other (e.g. `camera_and_audio` already includes `camera_active`
        #    and `speaker_playback`), don't double-count the subsumed weaker kinds.
        best_by_kind: dict[str, float] = {}
        for sig in deduped:
            prev = best_by_kind.get(sig.kind, 0.0)
            if sig.weight > prev:
                best_by_kind[sig.kind] = sig.weight

        if "camera_and_audio" in best_by_kind:
            best_by_kind.pop("camera_active", None)
            best_by_kind.pop("speaker_playback", None)
        if "full_duplex_audio" in best_by_kind:
            best_by_kind.pop("speaker_playback", None)
        if "mic_and_webrtc_udp" in best_by_kind or "listen_only_webrtc_udp" in best_by_kind:
            best_by_kind.pop("speaker_playback", None)

        score = round(sum(best_by_kind.values()), 3)
        is_meeting = score >= self.threshold

        # 3. Pick primary signal for provider labeling:
        #    Prefer concrete platform names (Google Meet, Zoom, Teams, Slack, Webex, Discord)
        #    over generic labels, then highest tier, then highest weight.
        primary = min(
            deduped,
            key=lambda s: (
                0 if is_specific_provider(s.provider) else 1,
                TIER_PRIORITY.get(s.tier, 99),
                -s.weight,
            ),
        )

        return FusionDecision(
            is_meeting=is_meeting,
            score=score,
            threshold=self.threshold,
            primary=primary if is_meeting else None,
            signals=deduped,
        )
