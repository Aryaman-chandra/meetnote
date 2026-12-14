"""
Windows-native deterministic meeting telemetry (100% local, zero admin rights, <1ms overhead).

Uses Windows 10/11's built-in `CapabilityAccessManager\\ConsentStore\\microphone` (and `webcam`)
registry keys, which Windows AudioSrv updates in real time whenever any Win32 or Store/MSIX app
opens (`LastUsedTimeStop == 0`) or closes (`LastUsedTimeStop > 0`) a microphone/camera handle.
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_CONSENT_BASE = r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"

_SELF_PROCESS_STEMS = {
    "python",
    "pythonw",
    "meetnote",
    "ffmpeg",
    "uv",
    "pwsh",
    "powershell",
    "audacity",
    "obs",
    "obs64",
    "davinci",
    "premiere",
    "soundrecorder",
    "voicerecorder",
}

# Direct native conferencing app stems -> canonical platform label
_NATIVE_APP_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("msteams", "Microsoft Teams"),
    ("ms-teams", "Microsoft Teams"),
    ("teams", "Microsoft Teams"),
    ("zoom", "Zoom"),
    ("cpthost", "Zoom"),
    ("slack", "Slack Huddle"),
    ("discord", "Discord"),
    ("vesktop", "Discord"),
    ("webex", "Webex"),
    ("ciscocollabhost", "Webex"),
    ("whatsapp", "WhatsApp Call"),
    ("skype", "Skype"),
    ("telegram", "Telegram Call"),
    ("signal", "Signal Call"),
)

# Browser executable stems whose active mic/cam handle signals a web meeting
_BROWSER_STEMS: dict[str, str] = {
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "brave": "Brave",
    "vivaldi": "Vivaldi",
    "opera": "Opera",
    "arc": "Arc",
    "zen": "Zen",
    "waterfox": "Waterfox",
    "floorp": "Floorp",
}

# Only consulted AFTER a browser already holds an active mic/cam handle, purely to name the platform cleanly
_BROWSER_TITLE_HINTS: tuple[tuple[str, str], ...] = (
    ("google meet", "Google Meet"),
    ("jitsi meet", "Jitsi Meet"),
    ("microsoft teams", "Microsoft Teams"),
    ("zoom workplace", "Zoom"),
    ("zoom meeting", "Zoom"),
    ("huddle", "Slack Huddle"),
    ("slack", "Slack Huddle"),
    ("discord", "Discord"),
    ("webex", "Webex"),
    ("whereby", "Whereby"),
    ("gather", "Gather"),
    ("whatsapp", "WhatsApp Call"),
    ("meet - ", "Google Meet"),
)


@dataclass(frozen=True)
class WindowsActiveDeviceUsage:
    capability: str       # "microphone" or "webcam"
    raw_key: str
    app_stem: str         # normalized lowercase stem e.g. "chrome", "msteams", "zoom"
    is_packaged: bool
    started_at_filetime: int


def normalize_consent_key_to_stem(raw_key: str, *, is_packaged: bool) -> str:
    """
    Convert a Windows ConsentStore subkey name into a clean lowercase executable/package stem.
    Examples:
      - 'C:#Program Files#Google#Chrome#Application#chrome.exe' -> 'chrome'
      - 'MSTeams_8wekyb3d8bbwe' -> 'msteams'
      - '5319275A.WhatsAppDesktop_cv1g1gvanyjgm' -> '5319275a.whatsappdesktop'
    """
    if not is_packaged:
        # NonPackaged replaces '\' with '#'
        leaf = raw_key.replace("\\", "#").rsplit("#", 1)[-1].strip().lower()
        if leaf.endswith(".exe"):
            leaf = leaf[:-4]
        return leaf
    # Packaged (Store / MSIX) format: <PackageName>_<PublisherId>
    return raw_key.split("_", 1)[0].strip().lower()


def classify_windows_active_usage(
    usages: list[WindowsActiveDeviceUsage],
    *,
    window_titles: list[str] | None = None,
) -> list[tuple[str, str]]:
    """
    Turn active Windows ConsentStore mic/webcam entries into deterministic `(provider, reason)` pairs.
    - Tier 2: Known native conferencing apps & browsers holding mic/camera handles.
    - Tier 3 General-Case Heuristic: ANY unknown non-excluded Win32/MSIX app simultaneously
      holding BOTH microphone AND webcam handles (catches niche/custom desktop meeting apps
      while ignoring local audio-only tools like Audacity or video-only camera previews).
    """
    results: list[tuple[str, str]] = []
    seen_providers: set[str] = set()
    lower_titles = [t.lower() for t in (window_titles or []) if t]
    caps_by_stem: dict[str, set[str]] = {}
    for u in usages:
        if u.app_stem:
            caps_by_stem.setdefault(u.app_stem, set()).add(u.capability)

    for u in usages:
        stem = u.app_stem
        if not stem or stem in _SELF_PROCESS_STEMS or any(s in stem for s in _SELF_PROCESS_STEMS):
            continue

        # 1. Native conferencing app (Teams, Zoom, Slack, Discord, Webex, WhatsApp...)
        matched_native: str | None = None
        for hint, provider in _NATIVE_APP_PROVIDERS:
            if hint in stem:
                matched_native = provider
                break
        if matched_native:
            if matched_native not in seen_providers:
                seen_providers.add(matched_native)
                results.append(
                    (
                        matched_native,
                        f"Active Windows {u.capability} session in {u.app_stem}",
                    )
                )
            continue

        # 2. Browser holding an active mic/camera handle -> web meeting!
        browser_label = _BROWSER_STEMS.get(stem)
        if browser_label:
            inferred_provider: str | None = None
            for title in lower_titles:
                for kw, prov in _BROWSER_TITLE_HINTS:
                    if kw in title:
                        inferred_provider = prov
                        break
                if inferred_provider:
                    break
            provider = inferred_provider or f"Meeting ({browser_label})"
            if provider not in seen_providers:
                seen_providers.add(provider)
                results.append(
                    (
                        provider,
                        f"Active Windows {u.capability} session in {browser_label}",
                    )
                )
            continue

        # 3. General-case heuristic: unlisted app holding BOTH mic + webcam simultaneously
        if caps_by_stem.get(stem, set()) >= {"microphone", "webcam"}:
            provider = f"Meeting ({stem})"
            if provider not in seen_providers:
                seen_providers.add(provider)
                results.append(
                    (
                        provider,
                        f"Active Windows microphone + webcam call in unlisted app '{stem}'",
                    )
                )
    return results


def _read_consent_subkey(winreg_mod, capability: str, subkey_path: str, *, is_packaged: bool) -> list[WindowsActiveDeviceUsage]:
    active: list[WindowsActiveDeviceUsage] = []
    try:
        key = winreg_mod.OpenKey(winreg_mod.HKEY_CURRENT_USER, subkey_path)
    except OSError:
        return active

    try:
        idx = 0
        while True:
            try:
                name = winreg_mod.EnumKey(key, idx)
            except OSError:
                break
            idx += 1
            if is_packaged and name.lower() == "nonpackaged":
                continue
            try:
                sub = winreg_mod.OpenKey(key, name)
            except OSError:
                continue
            try:
                start_val, _ = winreg_mod.QueryValueEx(sub, "LastUsedTimeStart")
                stop_val, _ = winreg_mod.QueryValueEx(sub, "LastUsedTimeStop")
                start_int = int(start_val)
                stop_int = int(stop_val)
                if start_int > 0 and stop_int == 0:
                    active.append(
                        WindowsActiveDeviceUsage(
                            capability=capability,
                            raw_key=name,
                            app_stem=normalize_consent_key_to_stem(name, is_packaged=is_packaged),
                            is_packaged=is_packaged,
                            started_at_filetime=start_int,
                        )
                    )
            except OSError:
                pass
            finally:
                winreg_mod.CloseKey(sub)
    finally:
        winreg_mod.CloseKey(key)
    return active


def read_windows_active_device_usages() -> list[WindowsActiveDeviceUsage]:
    """Read currently active mic & webcam handles from Windows HKCU ConsentStore (<1ms)."""
    if not sys.platform.startswith("win"):
        return []
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return []

    usages: list[WindowsActiveDeviceUsage] = []
    for cap in ("microphone", "webcam"):
        base = f"{_CONSENT_BASE}\\{cap}"
        usages.extend(_read_consent_subkey(winreg, cap, f"{base}\\NonPackaged", is_packaged=False))
        usages.extend(_read_consent_subkey(winreg, cap, base, is_packaged=True))
    return usages


def list_windows_visible_titles() -> list[str]:
    """Read visible top-level window titles via user32 EnumWindows (only called when a browser holds mic/cam)."""
    if not sys.platform.startswith("win"):
        return []
    titles: list[str] = []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    if buf.value:
                        titles.append(buf.value)
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception as exc:
        logger.debug("EnumWindows failed: %s", exc)
    return titles
