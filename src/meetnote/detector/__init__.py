"""Local deterministic meeting detector package."""

from meetnote.detector.base import (
    Detector,
    DetectorStatus,
    MeetingSignal,
    PresenceState,
    SignalTier,
    UDPSocketEntry,
)
from meetnote.detector.detectors import (
    MediaSessionFallbackDetector,
    NetworkCIDRDetector,
    WindowsCapabilityDetector,
    ZoomProcessDetector,
)
from meetnote.detector.manager import MeetingDetectorManager, build_default_detectors
from meetnote.detector.rules import BUILTIN_NETWORK_RULES, NetworkRule, PortRange
from meetnote.detector.state_machine import MeetingStateMachine, StateTransition

__all__ = [
    "BUILTIN_NETWORK_RULES",
    "Detector",
    "DetectorStatus",
    "MediaSessionFallbackDetector",
    "MeetingDetectorManager",
    "MeetingSignal",
    "MeetingStateMachine",
    "NetworkCIDRDetector",
    "NetworkRule",
    "PortRange",
    "PresenceState",
    "SignalTier",
    "StateTransition",
    "UDPSocketEntry",
    "WindowsCapabilityDetector",
    "ZoomProcessDetector",
    "build_default_detectors",
]
