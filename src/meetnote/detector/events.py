"""
Event-driven OS audio/device wakeup watchers for near-0% idle CPU meeting detection.

- Linux: `pactl subscribe` (blocks in kernel pipe read; wakes instantly when any app opens/closes a mic or speaker stream)
- Windows: `RegNotifyChangeKeyValue` via `advapi32.dll` on HKCU ConsentStore\\microphone & webcam (kernel wakes in <1ms)
- macOS / fallback: no-op (detector falls back gracefully to adaptive polling)
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)


class OSEventWatcher:
    """Base interface for push-based OS meeting/audio wakeup watchers."""

    def start(self) -> bool:
        return False

    def stop(self) -> None:
        return None


class LinuxPactlEventWatcher(OSEventWatcher):
    """Watches PipeWire/PulseAudio stream events via `pactl subscribe` with ~0% idle CPU."""

    def __init__(self, on_wakeup: Callable[[str], None]) -> None:
        self._on_wakeup = on_wakeup
        self._stop = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if not shutil.which("pactl"):
            return False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="meetnote-pactl-events"
        )
        self._thread.start()
        return True

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._proc = subprocess.Popen(
                    ["pactl", "subscribe"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                assert self._proc.stdout is not None
                for line in self._proc.stdout:
                    if self._stop.is_set():
                        break
                    if ("source-output" in line or "sink-input" in line) and (
                        "'new'" in line or "'remove'" in line or "'change'" in line
                    ):
                        self._on_wakeup(line.strip())
            except Exception as exc:
                logger.debug("pactl subscribe watcher error: %s", exc)
            finally:
                if self._proc is not None and self._proc.poll() is None:
                    try:
                        self._proc.terminate()
                    except OSError:
                        pass
                self._proc = None
            if not self._stop.is_set():
                self._stop.wait(3.0)

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class WindowsRegistryEventWatcher(OSEventWatcher):
    """
    Kernel event-driven Windows watcher using `RegNotifyChangeKeyValue` on
    HKCU\\...\\CapabilityAccessManager\\ConsentStore\\microphone and webcam.
    Sleeps at 0.00% CPU until Windows AudioSrv updates any app's mic/camera handle.
    """

    _SUBKEYS = (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone",
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\webcam",
    )

    def __init__(self, on_wakeup: Callable[[str], None]) -> None:
        self._on_wakeup = on_wakeup
        self._stop = threading.Event()
        self._stop_win_event: int | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if not sys.platform.startswith("win"):
            return False
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="meetnote-winreg-events"
        )
        self._thread.start()
        return True

    def _run(self) -> None:
        try:
            import ctypes
            from ctypes import wintypes

            advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

            HKEY_CURRENT_USER = 0x80000001
            KEY_NOTIFY = 0x0010
            REG_NOTIFY_CHANGE_NAME = 0x00000001
            REG_NOTIFY_CHANGE_LAST_SET = 0x00000004
            NOTIFY_FILTER = REG_NOTIFY_CHANGE_NAME | REG_NOTIFY_CHANGE_LAST_SET
            INFINITE = 0xFFFFFFFF

            stop_evt = kernel32.CreateEventW(None, True, False, None)
            self._stop_win_event = int(stop_evt)

            hkeys: list[int] = []
            events: list[int] = [int(stop_evt)]
            for path in self._SUBKEYS:
                hk = wintypes.HKEY()
                rc = advapi32.RegOpenKeyExW(HKEY_CURRENT_USER, path, 0, KEY_NOTIFY, ctypes.byref(hk))
                if rc == 0:
                    hkeys.append(int(hk.value))
                    ev = kernel32.CreateEventW(None, False, False, None)
                    events.append(int(ev))

            if len(events) <= 1:
                return

            arr_type = wintypes.HANDLE * len(events)
            handles = arr_type(*events)

            try:
                while not self._stop.is_set():
                    for hk, ev in zip(hkeys, events[1:], strict=True):
                        advapi32.RegNotifyChangeKeyValue(hk, True, NOTIFY_FILTER, ev, True)
                    res = kernel32.WaitForMultipleObjects(len(events), handles, False, INFINITE)
                    if res == 0 or self._stop.is_set():
                        break
                    self._on_wakeup("windows_consent_store_changed")
            finally:
                for hk in hkeys:
                    advapi32.RegCloseKey(hk)
                for ev in events:
                    kernel32.CloseHandle(ev)
        except Exception as exc:
            logger.debug("Windows RegNotifyChangeKeyValue watcher unavailable: %s", exc)

    def stop(self) -> None:
        self._stop.set()
        if self._stop_win_event is not None and sys.platform.startswith("win"):
            try:
                import ctypes

                ctypes.windll.kernel32.SetEvent(self._stop_win_event)  # type: ignore[attr-defined]
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def create_os_event_watcher(on_wakeup: Callable[[str], None]) -> OSEventWatcher:
    if sys.platform.startswith("linux"):
        return LinuxPactlEventWatcher(on_wakeup)
    if sys.platform.startswith("win"):
        return WindowsRegistryEventWatcher(on_wakeup)
    return OSEventWatcher()
