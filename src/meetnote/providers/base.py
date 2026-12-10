"""Abstract interfaces and registry for pluggable STT, Diarization, and LLM providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from pathlib import Path
from typing import Generic, TypeVar

from meetnote.config import AppConfig
from meetnote.models import Bookmark, MeetingNotes, ProviderInfo, TranscriptSegment

ProgressCallback = Callable[[float, str], None]


class STTProvider(ABC):
    name: str
    description: str
    requires_api_key: bool = False

    @abstractmethod
    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        """Return (available, reason_if_unavailable)."""

    @abstractmethod
    def transcribe(
        self,
        audio_path: Path,
        *,
        track: str,
        speaker: str,
        config: AppConfig,
        model_override: str | None = None,
        language_override: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> list[TranscriptSegment]:
        """Transcribe an audio file into timestamped TranscriptSegments."""

    def info(self, config: AppConfig) -> ProviderInfo:
        avail, reason = self.is_available(config)
        return ProviderInfo(
            name=self.name,
            kind="stt",
            description=self.description,
            available=avail,
            reason=reason,
            requires_api_key=self.requires_api_key,
        )


class DiarizationProvider(ABC):
    name: str
    description: str
    requires_api_key: bool = False

    @abstractmethod
    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        """Return (available, reason_if_unavailable)."""

    @abstractmethod
    def diarize(
        self,
        audio_path: Path,
        segments: list[TranscriptSegment],
        *,
        config: AppConfig,
        base_label: str = "Remote",
    ) -> list[TranscriptSegment]:
        """Assign speaker labels (e.g. 'Remote 1', 'Remote 2') to remote-track segments."""

    def info(self, config: AppConfig) -> ProviderInfo:
        avail, reason = self.is_available(config)
        return ProviderInfo(
            name=self.name,
            kind="diarization",
            description=self.description,
            available=avail,
            reason=reason,
            requires_api_key=self.requires_api_key,
        )


class LLMProvider(ABC):
    name: str
    description: str
    requires_api_key: bool = False

    @abstractmethod
    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        """Return (available, reason_if_unavailable)."""

    @abstractmethod
    async def extract_notes(
        self,
        *,
        meeting_title: str,
        segments: list[TranscriptSegment],
        config: AppConfig,
        model_override: str | None = None,
        extra_instructions: str | None = None,
        bookmarks: list[Bookmark] | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> MeetingNotes | None:
        """Extract timestamped breakdown, decisions, and action items from transcript."""

    def info(self, config: AppConfig) -> ProviderInfo:
        avail, reason = self.is_available(config)
        return ProviderInfo(
            name=self.name,
            kind="llm",
            description=self.description,
            available=avail,
            reason=reason,
            requires_api_key=self.requires_api_key,
        )


T = TypeVar("T")


class Registry(Generic[T]):
    def __init__(self) -> None:
        self._items: dict[str, T] = {}

    def register(self, name: str, provider: T) -> None:
        self._items[name.lower()] = provider

    def get(self, name: str) -> T:
        key = name.lower()
        if key not in self._items:
            available = ", ".join(sorted(self._items))
            raise ValueError(f"Unknown provider '{name}'. Available: {available}")
        return self._items[key]

    def all(self) -> list[T]:
        return list(self._items.values())

    def names(self) -> list[str]:
        return sorted(self._items)
