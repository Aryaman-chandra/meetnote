"""Deterministic media-relay CIDR & UDP port rules for major meeting platforms."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field


@dataclass(frozen=True)
class PortRange:
    start: int
    end: int

    def contains(self, port: int) -> bool:
        return self.start <= port <= self.end


@dataclass(frozen=True)
class NetworkRule:
    provider: str
    cidrs: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    ports: tuple[PortRange, ...] = ()
    process_hints: tuple[str, ...] = field(default_factory=tuple)

    def matches(self, ip_str: str, port: int, process_name: str | None = None) -> bool:
        if self.ports and not any(pr.contains(port) for pr in self.ports):
            return False
        if self.process_hints:
            pname = (process_name or "").lower()
            if not any(hint in pname for hint in self.process_hints):
                return False
        if self.cidrs:
            try:
                addr = ipaddress.ip_address(ip_str)
            except ValueError:
                return False
            if not any(addr.version == net.version and addr in net for net in self.cidrs):
                return False
        return True


def _nets(*cidrs: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return tuple(ipaddress.ip_network(c, strict=False) for c in cidrs)


# Dedicated conferencing media-relay IP ranges & UDP ports.
# Strictly avoids generic web/QUIC (443) to eliminate browser false positives (YouTube, etc.).
BUILTIN_NETWORK_RULES: tuple[NetworkRule, ...] = (
    # Google Meet dedicated media relays (WebRTC SRTP/STUN)
    NetworkRule(
        provider="Google Meet",
        cidrs=_nets(
            "74.125.250.0/24",
            "142.250.82.0/24",
            "2001:4860:4864:5::/64",
            "2001:4860:4864:6::/64",
        ),
        ports=(PortRange(19302, 19309),),
    ),
    # Microsoft Teams dedicated media relays
    NetworkRule(
        provider="Microsoft Teams",
        cidrs=_nets(
            "52.112.0.0/14",
            "52.120.0.0/14",
            "2603:1063::/38",
        ),
        ports=(PortRange(3478, 3481),),
    ),
    # Zoom published media-relay CIDRs (UDP 8801-8810)
    NetworkRule(
        provider="Zoom",
        cidrs=_nets(
            "3.7.35.0/25",
            "3.21.137.128/25",
            "3.22.11.0/24",
            "3.23.93.0/24",
            "3.25.41.128/25",
            "3.25.42.0/25",
            "3.25.49.0/24",
            "3.80.20.128/25",
            "3.96.19.0/24",
            "3.101.32.128/25",
            "3.101.52.0/25",
            "3.104.34.128/25",
            "3.120.121.0/25",
            "3.127.194.128/25",
            "3.208.72.0/25",
            "3.211.241.0/25",
            "3.235.69.0/25",
            "3.235.71.128/25",
            "3.235.72.0/25",
            "3.235.73.0/25",
            "3.235.82.0/23",
            "3.235.96.0/23",
            "18.205.93.128/25",
            "52.202.62.192/26",
            "64.125.62.0/24",
            "64.211.144.0/24",
            "69.174.57.0/24",
            "69.174.108.0/22",
            "115.110.154.192/26",
            "115.114.56.192/26",
            "115.114.115.0/26",
            "115.114.131.0/26",
            "120.29.148.0/24",
            "134.224.0.0/16",
            "144.195.0.0/16",
            "147.124.96.0/19",
            "156.45.0.0/17",
            "162.12.232.0/22",
            "162.255.36.0/22",
            "170.114.0.0/16",
            "173.231.80.0/20",
            "192.204.12.0/22",
            "198.251.128.0/17",
            "204.80.104.0/21",
            "204.141.28.0/22",
            "206.247.0.0/16",
            "207.226.132.0/24",
            "209.9.211.0/24",
            "209.9.215.0/24",
            "213.19.144.0/24",
            "213.19.153.0/24",
            "213.244.140.0/24",
            "221.122.88.64/27",
            "221.122.88.128/25",
            "221.122.89.128/25",
        ),
        ports=(PortRange(8801, 8810),),
    ),
    # Slack Huddles (AWS Chime / Slack voice media relays)
    NetworkRule(
        provider="Slack Huddle",
        cidrs=_nets(
            "99.77.128.0/18",
            "52.55.192.0/19",
        ),
        ports=(PortRange(3478, 3478), PortRange(22466, 22466)),
    ),
    # Cisco Webex dedicated media relays (UDP 9000 & 5004)
    NetworkRule(
        provider="Webex",
        cidrs=_nets(
            "170.72.0.0/16",
            "64.68.96.0/19",
            "173.243.0.0/20",
            "207.182.160.0/19",
        ),
        ports=(PortRange(9000, 9000), PortRange(5004, 5004)),
    ),
    # Discord native / Electron voice clients (connected voice UDP ephemeral ports 50000-65535)
    NetworkRule(
        provider="Discord",
        cidrs=(),
        ports=(PortRange(50000, 65535),),
        process_hints=("discord", "vesktop", "webcord", "armcord", "dorion"),
    ),
)
