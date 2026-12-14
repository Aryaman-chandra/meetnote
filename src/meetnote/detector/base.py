"""Core models and pluggable Detector interface for deterministic meeting detection."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address

from pydantic import BaseModel, Field

from meetnote.models import utc_now


class PresenceState(StrEnum):
    IDLE = "IDLE"
    IN_MEETING = "IN_MEETING"


class SignalTier(StrEnum):
    BROWSER_RTC = "browser_rtc"            # Tier 0: optional browser RTCPeerConnection push (100% web coverage)
    NETWORK_CIDR = "network_cidr"          # Tier 1: dedicated media-relay CIDR + UDP port
    NATIVE_INVARIANT = "native_invariant"  # Tier 2: native app invariant (Zoom CptHost, Windows ConsentStore)
    OS_INVARIANT = "os_invariant"          # Tier 2.5: OS audio/video physics (PipeWire quantum/role/cam, macOS CoreAudio/CMIO)
    MEDIA_FALLBACK = "media_fallback"      # Tier 3: unlisted platform fallback (duplex mic + media/UDP)


class UDPSocketEntry(BaseModel):
    remote_ip: str
    remote_port: int
    local_port: int = 0
    pid: int | None = None
    process_name: str | None = None
    inode: int | None = None


class MeetingSignal(BaseModel):
    provider: str = Field(..., description="Platform name e.g. 'Google Meet', 'Zoom', 'Microsoft Teams', 'Slack', 'Discord', 'WebRTC Meeting'")
    tier: SignalTier
    reason: str
    kind: str = Field(default="generic", description="Invariant category e.g. network_relay, full_duplex_audio, camera_and_audio, low_latency_voice")
    weight: float = Field(default=1.0, ge=0.0, le=2.0, description="Confidence weight for weighted signal fusion")
    pid: int | None = None
    process_name: str | None = None
    remote_endpoint: str | None = None
    detected_at: datetime = Field(default_factory=utc_now)


class DetectorStatus(BaseModel):
    enabled: bool = True
    state: PresenceState = PresenceState.IDLE
    provider: str | None = None
    tier: SignalTier | None = None
    confidence: float = 0.0
    threshold: float = 0.80
    signals: list[MeetingSignal] = Field(default_factory=list)
    since: datetime | None = None
    prompt_pending: bool = False
    stop_prompt_pending: bool = False
    last_provider: str | None = None
    prompt_dismissed_for_session: bool = False
    manual_override_active: bool = False
    recording_active: bool = False
    recording_source: str | None = None  # "manual" | "detector_confirmed" | "detector_auto" | None
    last_checked_at: datetime | None = None


class Detector(ABC):
    """Pluggable deterministic meeting detector interface."""

    name: str
    tier: SignalTier

    @abstractmethod
    def detect(self, *, excluded_pids: set[int] | None = None) -> list[MeetingSignal]:
        """Return active meeting signals observed at this instant (empty if idle)."""


IPAddress = IPv4Address | IPv6Address
