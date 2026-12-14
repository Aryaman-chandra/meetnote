"""Local universal meeting detection engine (weighted signal fusion + deterministic platform rules)."""

from meetnote.detector.base import (
    Detector,
    DetectorStatus,
    MeetingSignal,
    PresenceState,
    SignalTier,
    UDPSocketEntry,
)
from meetnote.detector.detectors import (
    BrowserRTCSignalDetector,
    MediaSessionFallbackDetector,
    NetworkCIDRDetector,
    WindowsCapabilityDetector,
    ZoomProcessDetector,
)
from meetnote.detector.fusion import FusionDecision, SignalFusionEngine
from meetnote.detector.macos_telemetry import MacOSMediaSnapshot, MacOSMediaTelemetryDetector
from meetnote.detector.manager import MeetingDetectorManager, build_default_detectors
from meetnote.detector.pipewire import PipeWireInvariantDetector
from meetnote.detector.rules import BUILTIN_NETWORK_RULES, NetworkRule, PortRange
from meetnote.detector.state_machine import MeetingStateMachine, StateTransition

__all__ = [
    "BUILTIN_NETWORK_RULES",
    "BrowserRTCSignalDetector",
    "Detector",
    "DetectorStatus",
    "FusionDecision",
    "MacOSMediaSnapshot",
    "MacOSMediaTelemetryDetector",
    "MediaSessionFallbackDetector",
    "MeetingDetectorManager",
    "MeetingSignal",
    "MeetingStateMachine",
    "NetworkCIDRDetector",
    "NetworkRule",
    "PipeWireInvariantDetector",
    "PortRange",
    "PresenceState",
    "SignalFusionEngine",
    "SignalTier",
    "StateTransition",
    "UDPSocketEntry",
    "WindowsCapabilityDetector",
    "ZoomProcessDetector",
    "build_default_detectors",
]
