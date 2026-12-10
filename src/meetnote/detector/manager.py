"""
MeetingDetectorManager — orchestrates tiered detectors, debounced state machine,
confirmation popups, and STRICT keybinding priority over automatic detection.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

from meetnote.config import DetectorConfig
from meetnote.detector.base import Detector, DetectorStatus, MeetingSignal, PresenceState
from meetnote.detector.detectors import (
    MediaSessionFallbackDetector,
    NetworkCIDRDetector,
    ZoomProcessDetector,
)
from meetnote.detector.prompt import ActivePromptHandle, show_meeting_confirmation_popup
from meetnote.detector.rules import BUILTIN_NETWORK_RULES, NetworkRule, PortRange
from meetnote.detector.state_machine import MeetingStateMachine
from meetnote.models import utc_now

logger = logging.getLogger(__name__)


def build_default_detectors(cfg: DetectorConfig) -> list[Detector]:
    rules = list(BUILTIN_NETWORK_RULES)
    # Allow user-defined custom CIDR/port rules from config.toml
    for custom in cfg.custom_rules:
        try:
            import ipaddress

            cidrs = tuple(ipaddress.ip_network(c, strict=False) for c in custom.cidrs)
            ports = tuple(PortRange(p[0], p[1]) for p in custom.port_ranges)
            rules.append(
                NetworkRule(
                    provider=custom.provider,
                    cidrs=cidrs,
                    ports=ports,
                    process_hints=tuple(custom.process_hints),
                )
            )
        except Exception as exc:
            logger.warning("Skipping invalid custom detector rule %s: %s", custom, exc)

    detectors: list[Detector] = [
        NetworkCIDRDetector(rules=tuple(rules)),
        ZoomProcessDetector(),
    ]
    if cfg.enable_media_fallback:
        detectors.append(MediaSessionFallbackDetector())
    return detectors


class MeetingDetectorManager:
    """
    Runs tiered meeting detectors in the background and coordinates with MeetNoteService.

    Priority contract (manual keybinding ALWAYS wins):
    1. If user manually starts recording (hotkey/CLI/GUI) -> `recording_source = "manual"`,
       pending popup is cancelled, detector NEVER interferes or auto-stops.
    2. If detector prompts and user confirms -> recording starts with
       `recording_source = "detector_confirmed"`.
    3. If user presses the hotkey to stop while recording -> recording stops immediately,
       `manual_override_active = True` for the remainder of this meeting session so the
       detector will NOT re-prompt or restart until the meeting actually ends (`IDLE`).
    4. When the meeting ends (`IN_MEETING -> IDLE`), session suppression resets cleanly.
       If recording was detector-initiated (`detector_confirmed` / `detector_auto`) and
       `auto_stop_on_meeting_end` is True, it auto-stops and saves cleanly; manually
       started recordings are NEVER auto-stopped.
    """

    def __init__(
        self,
        config: DetectorConfig,
        *,
        detectors: list[Detector] | None = None,
        get_recording_active: Callable[[], bool],
        get_excluded_pids: Callable[[], set[int]] | None = None,
        on_start_recording: Callable[[str], None],
        on_stop_recording: Callable[[], None],
        on_event: Callable[[str, Any], None] | None = None,
        prompt_launcher: Callable[..., ActivePromptHandle] | None = None,
    ) -> None:
        self.config = config
        self.detectors = detectors if detectors is not None else build_default_detectors(config)
        self._get_recording_active = get_recording_active
        self._get_excluded_pids = get_excluded_pids or (lambda: {os.getpid()})
        self._on_start_recording = on_start_recording
        self._on_stop_recording = on_stop_recording
        self._on_event = on_event or (lambda _t, _d: None)
        self._prompt_launcher = prompt_launcher or show_meeting_confirmation_popup

        self._lock = threading.RLock()
        self._sm = MeetingStateMachine(
            enter_debounce_seconds=config.enter_debounce_seconds,
            exit_debounce_seconds=config.exit_debounce_seconds,
        )
        self._last_checked_at: datetime | None = None
        self._prompt_pending: bool = False
        self._prompt_dismissed_for_session: bool = False
        self._manual_override_active: bool = False
        self._recording_source: str | None = None  # "manual" | "detector_confirmed" | "detector_auto"
        self._active_prompt: ActivePromptHandle | None = None
        self._task: asyncio.Task[None] | None = None

    def update_config(self, config: DetectorConfig) -> None:
        with self._lock:
            self.config = config
            self._sm.enter_debounce_seconds = config.enter_debounce_seconds
            self._sm.exit_debounce_seconds = config.exit_debounce_seconds
            self.detectors = build_default_detectors(config)

    def status(self) -> DetectorStatus:
        with self._lock:
            rec_active = self._get_recording_active()
            if not rec_active and self._recording_source is not None:
                self._recording_source = None
            return DetectorStatus(
                enabled=self.config.enabled,
                state=self._sm.state,
                provider=self._sm.provider,
                tier=self._sm.tier,
                signals=list(self._sm.signals),
                since=self._sm.since,
                prompt_pending=self._prompt_pending,
                prompt_dismissed_for_session=self._prompt_dismissed_for_session,
                manual_override_active=self._manual_override_active,
                recording_active=rec_active,
                recording_source=self._recording_source,
                last_checked_at=self._last_checked_at,
            )

    def _cancel_prompt_locked(self) -> None:
        self._prompt_pending = False
        if self._active_prompt is not None:
            self._active_prompt.cancel()
            self._active_prompt = None

    def _emit_status(self) -> None:
        self._on_event("detector_status", self.status().model_dump(mode="json"))

    # ------------------------------------------------------------------
    # Manual keybinding / CLI / GUI priority hooks
    # ------------------------------------------------------------------
    def notify_manual_start(self) -> None:
        """Called whenever user manually starts recording (keybinding / CLI / GUI)."""
        with self._lock:
            self._cancel_prompt_locked()
            self._recording_source = "manual"
            self._manual_override_active = True
        self._emit_status()

    def notify_manual_stop(self) -> None:
        """Called whenever user manually stops recording (keybinding / CLI / GUI)."""
        with self._lock:
            self._cancel_prompt_locked()
            self._recording_source = None
            if self._sm.state == PresenceState.IN_MEETING:
                # Suppress re-prompting/auto-restart for the rest of this meeting!
                self._manual_override_active = True
                self._prompt_dismissed_for_session = True
        self._emit_status()

    # ------------------------------------------------------------------
    # Prompt responses (from OS popup OR Web GUI banner OR CLI/API)
    # ------------------------------------------------------------------
    def confirm_prompt(self) -> bool:
        """User confirmed 'Are you in a meeting?' -> start recording unless already recording."""
        provider: str | None = None
        with self._lock:
            self._cancel_prompt_locked()
            if self._get_recording_active():
                return False
            provider = self._sm.provider or "Meeting"
            self._recording_source = "detector_confirmed"
            self._manual_override_active = False

        try:
            self._on_start_recording(f"{provider} Meeting")
        except Exception as exc:
            logger.error("Failed to start recording after prompt confirmation: %s", exc)
            with self._lock:
                self._recording_source = None
            self._emit_status()
            return False

        self._emit_status()
        return True

    def dismiss_prompt(self) -> None:
        """User dismissed the meeting confirmation popup for this session."""
        with self._lock:
            self._cancel_prompt_locked()
            self._prompt_dismissed_for_session = True
        self._emit_status()

    # ------------------------------------------------------------------
    # Single poll step (also directly callable in unit tests & `meetnote detect`)
    # ------------------------------------------------------------------
    def poll_once(self, *, now: float | None = None) -> DetectorStatus:
        excluded = self._get_excluded_pids()
        all_signals: list[MeetingSignal] = []

        for det in self.detectors:
            try:
                all_signals.extend(det.detect(excluded_pids=excluded))
            except Exception as exc:
                logger.debug("Detector %s error: %s", det.name, exc)

        should_prompt = False
        should_auto_start = False
        should_auto_stop = False
        provider_for_action: str | None = None

        with self._lock:
            self._last_checked_at = utc_now()
            transition = self._sm.update(all_signals, now=now)
            rec_active = self._get_recording_active()

            if transition.changed and transition.new_state == PresenceState.IN_MEETING:
                provider_for_action = transition.provider or "Meeting"
                if not rec_active and not self._manual_override_active and not self._prompt_dismissed_for_session:
                    if self.config.mode == "prompt":
                        self._prompt_pending = True
                        should_prompt = True
                    elif self.config.mode == "auto_record":
                        self._recording_source = "detector_auto"
                        should_auto_start = True

            elif transition.changed and transition.new_state == PresenceState.IDLE:
                self._cancel_prompt_locked()
                was_detector_started = self._recording_source in (
                    "detector_confirmed",
                    "detector_auto",
                )
                # Reset per-session suppression so the NEXT meeting behaves fresh
                self._prompt_dismissed_for_session = False
                self._manual_override_active = False

                if rec_active and was_detector_started and self.config.auto_stop_on_meeting_end:
                    should_auto_stop = True
                    self._recording_source = None

        if should_prompt and provider_for_action:
            handle = self._prompt_launcher(
                provider_for_action,
                on_confirm=self.confirm_prompt,
                on_dismiss=self.dismiss_prompt,
                timeout_sec=self.config.prompt_timeout_seconds,
            )
            with self._lock:
                self._active_prompt = handle
            self._on_event(
                "meeting_prompt",
                {
                    "provider": provider_for_action,
                    "message": f"{provider_for_action} detected. Are you in a meeting? Start recording notes?",
                },
            )
        elif should_auto_start and provider_for_action:
            try:
                self._on_start_recording(f"{provider_for_action} Meeting")
            except Exception as exc:
                logger.error("Auto-record start failed: %s", exc)
                with self._lock:
                    self._recording_source = None
        elif should_auto_stop:
            try:
                self._on_stop_recording()
            except Exception as exc:
                logger.error("Auto-stop on meeting end failed: %s", exc)

        if transition.changed:
            self._emit_status()

        return self.status()

    # ------------------------------------------------------------------
    # Background asyncio loop inside MeetNote daemon
    # ------------------------------------------------------------------
    async def _loop(self) -> None:
        while True:
            try:
                if self.config.enabled:
                    await asyncio.to_thread(self.poll_once)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Detector loop tick error: %s", exc)
            await asyncio.sleep(max(0.5, float(self.config.poll_interval_seconds)))

    def start_background(self) -> None:
        if self._task is not None and not self._task.done():
            return
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._loop(), name="meetnote-detector-loop")

    async def stop_background(self) -> None:
        with self._lock:
            self._cancel_prompt_locked()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
