"""Platform backend factory (auto-selects Linux, macOS, or Windows)."""

from __future__ import annotations

import sys

from meetnote.platform.base import PlatformBackend, TrackCaptureHandle
from meetnote.platform.linux import LinuxPlatformBackend
from meetnote.platform.macos import MacOSPlatformBackend
from meetnote.platform.windows import WindowsPlatformBackend

_BACKEND: PlatformBackend | None = None


def create_platform_backend(platform_name: str | None = None) -> PlatformBackend:
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("darwin") or plat == "macos":
        return MacOSPlatformBackend()
    if plat.startswith("win"):
        return WindowsPlatformBackend()
    return LinuxPlatformBackend()


def get_platform_backend() -> PlatformBackend:
    global _BACKEND
    if _BACKEND is None:
        _BACKEND = create_platform_backend()
    return _BACKEND


def set_platform_backend(backend: PlatformBackend | None) -> None:
    """Override platform backend (primarily for tests or custom platform plugins)."""
    global _BACKEND
    _BACKEND = backend


__all__ = [
    "LinuxPlatformBackend",
    "MacOSPlatformBackend",
    "PlatformBackend",
    "TrackCaptureHandle",
    "WindowsPlatformBackend",
    "create_platform_backend",
    "get_platform_backend",
    "set_platform_backend",
]
