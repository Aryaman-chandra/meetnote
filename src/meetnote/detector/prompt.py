"""Cross-platform interactive confirmation popup: 'Are you in a meeting? Start recording notes?'"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)


class ActivePromptHandle:
    """Allows cancelling an open OS confirmation popup (e.g. if user already pressed the hotkey!)."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self._cancelled = threading.Event()
        self._lock = threading.Lock()

    def attach(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            if self._cancelled.is_set():
                proc.terminate()
                return
            self._proc = proc

    def cancel(self) -> None:
        self._cancelled.set()
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except OSError:
                    pass

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()


def _run_linux_prompt(provider: str, handle: ActivePromptHandle, timeout_sec: int) -> str:
    if not shutil.which("notify-send"):
        return "unsupported"
    # Actionable notification supported by SwayNC, Dunst, Mako, GNOME, KDE on Linux
    cmd = [
        "notify-send",
        "-a",
        "MeetNote",
        "-u",
        "normal",
        "-t",
        str(timeout_sec * 1000),
        "--action=record=Record Notes",
        "--action=dismiss=Not Now",
        "Are you in a meeting?",
        f"{provider} detected. Click 'Record Notes' or press your MeetNote hotkey to start.",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    handle.attach(proc)
    try:
        out, _ = proc.communicate(timeout=timeout_sec + 3)
        choice = (out or "").strip().lower()
        return "confirm" if choice == "record" else "dismiss"
    except subprocess.TimeoutExpired:
        proc.terminate()
        return "timeout"


def _run_macos_prompt(provider: str, handle: ActivePromptHandle, timeout_sec: int) -> str:
    if not shutil.which("osascript"):
        return "unsupported"
    safe_prov = provider.replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'display dialog "{safe_prov} detected. Are you in a meeting and want to record notes?" '
        f'with title "MeetNote" buttons {{"Not Now", "Record Notes"}} '
        f'default button "Record Notes" giving up after {timeout_sec}'
    )
    proc = subprocess.Popen(
        ["osascript", "-e", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    handle.attach(proc)
    try:
        out, _ = proc.communicate(timeout=timeout_sec + 5)
        if "Record Notes" in (out or "") and "gave up:true" not in (out or ""):
            return "confirm"
        return "dismiss"
    except subprocess.TimeoutExpired:
        proc.terminate()
        return "timeout"


def _run_windows_prompt(provider: str, handle: ActivePromptHandle, timeout_sec: int) -> str:
    if not shutil.which("powershell"):
        return "unsupported"
    safe_prov = provider.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        f"$r = [System.Windows.Forms.MessageBox]::Show("
        f"'{safe_prov} detected. Are you in a meeting? Start recording notes?', "
        "'MeetNote', [System.Windows.Forms.MessageBoxButtons]::YesNo, "
        "[System.Windows.Forms.MessageBoxIcon]::Question); "
        "Write-Output $r"
    )
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=flags,
    )
    handle.attach(proc)
    try:
        out, _ = proc.communicate(timeout=timeout_sec + 5)
        return "confirm" if (out or "").strip().lower() == "yes" else "dismiss"
    except subprocess.TimeoutExpired:
        proc.terminate()
        return "timeout"


def show_meeting_confirmation_popup(
    provider: str,
    *,
    on_confirm: Callable[[], None],
    on_dismiss: Callable[[], None],
    timeout_sec: int = 25,
) -> ActivePromptHandle:
    """
    Launch a non-blocking OS confirmation popup asking 'Are you in a meeting?'.
    Returns an ActivePromptHandle that can cancel the popup immediately if the user
    presses their keybinding or responds via the Web GUI first.
    """
    handle = ActivePromptHandle()

    def _worker() -> None:
        try:
            if sys.platform.startswith("linux"):
                res = _run_linux_prompt(provider, handle, timeout_sec)
            elif sys.platform == "darwin":
                res = _run_macos_prompt(provider, handle, timeout_sec)
            elif sys.platform.startswith("win"):
                res = _run_windows_prompt(provider, handle, timeout_sec)
            else:
                res = "unsupported"

            if handle.is_cancelled:
                return
            if res == "confirm":
                on_confirm()
            elif res in ("dismiss", "timeout"):
                on_dismiss()
        except Exception as exc:
            logger.debug("Confirmation popup error: %s", exc)

    threading.Thread(target=_worker, daemon=True, name="meetnote-confirm-popup").start()
    return handle
