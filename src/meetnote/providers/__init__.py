"""Provider registry wiring built-in STT, Diarization, and LLM providers."""

from __future__ import annotations

from meetnote.config import AppConfig
from meetnote.models import ProviderInfo
from meetnote.providers.base import DiarizationProvider, LLMProvider, Registry, STTProvider
from meetnote.providers.diarization import (
    LightweightDiarizationProvider,
    NoneDiarizationProvider,
    PyannoteDiarizationProvider,
    SherpaOnnxDiarizationProvider,
)
from meetnote.providers.llm import (
    AnthropicLLMProvider,
    MCPToolLLMProvider,
    NoneLLMProvider,
    OllamaLLMProvider,
    OpenAICompatibleLLMProvider,
)
from meetnote.providers.stt import (
    FasterWhisperSTTProvider,
    OpenAICompatibleSTTProvider,
    WhisperCppSTTProvider,
)


class ProviderHub:
    """Central pluggable registry. Add custom providers via `.stt.register(...)` etc."""

    def __init__(self) -> None:
        self.stt: Registry[STTProvider] = Registry()
        self.diarization: Registry[DiarizationProvider] = Registry()
        self.llm: Registry[LLMProvider] = Registry()

        # Built-in STT
        self.stt.register("faster-whisper", FasterWhisperSTTProvider())
        self.stt.register("whisper-cpp", WhisperCppSTTProvider())
        self.stt.register("openai-compatible", OpenAICompatibleSTTProvider())

        # Built-in Diarization
        self.diarization.register("none", NoneDiarizationProvider())
        self.diarization.register("lightweight", LightweightDiarizationProvider())
        self.diarization.register("sherpa-onnx", SherpaOnnxDiarizationProvider())
        self.diarization.register("pyannote", PyannoteDiarizationProvider())

        # Built-in LLM / Extraction
        self.llm.register("none", NoneLLMProvider())
        self.llm.register("ollama", OllamaLLMProvider())
        self.llm.register("openai-compatible", OpenAICompatibleLLMProvider())
        self.llm.register("anthropic", AnthropicLLMProvider())
        self.llm.register("mcp-tool", MCPToolLLMProvider())

    def list_all(self, config: AppConfig) -> list[ProviderInfo]:
        infos: list[ProviderInfo] = []
        infos.extend(p.info(config) for p in self.stt.all())
        infos.extend(p.info(config) for p in self.diarization.all())
        infos.extend(p.info(config) for p in self.llm.all())
        return infos
