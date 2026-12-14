"""Configuration loading, saving, and defaults for MeetNote."""

from __future__ import annotations

import os
import sys
import tomllib
from pathlib import Path
from typing import Any

import tomli_w
from pydantic import BaseModel, Field


def default_data_dir() -> Path:
    from meetnote.platform import get_platform_backend

    return get_platform_backend().default_data_dir()


def default_config_path() -> Path:
    from meetnote.platform import get_platform_backend

    return get_platform_backend().default_config_path()


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765


class AudioConfig(BaseModel):
    mic_device: str = "default"       # "default" resolves @DEFAULT_SOURCE@ at record start
    system_device: str = "default"    # "default" resolves <@DEFAULT_SINK@>.monitor at record start
    sample_rate: int = 16000
    channels: int = 1
    generate_mixed_opus: bool = True
    archive_wav_after_transcription: bool = False  # Compress raw mic/system WAVs (~230 MB/hr) to Opus (~22 MB/hr) after STT
    notify: bool = True               # Desktop notifications via notify-send
    bleed_dedup: bool = True          # Suppress near-identical duplicate text echoed between mic & speaker
    user_speaker_label: str = "Me"
    remote_speaker_label: str = "Remote"


class STTConfig(BaseModel):
    provider: str = "faster-whisper"  # faster-whisper | whisper-cpp | openai-compatible
    model: str = "base.en"            # tiny.en, base.en, small.en, medium.en, large-v3-turbo, etc.
    language: str | None = "en"       # None for auto-detect
    device: str = "cpu"               # cpu | cuda | auto
    compute_type: str = "int8"        # int8 is fastest & lightest on CPU
    cpu_threads: int = 4
    vad_filter: bool = True
    isolate_subprocess: bool = True   # Run local faster-whisper in short-lived worker so OS reclaims 100% RAM
    low_priority: bool = True         # Lower worker CPU priority (nice / BELOW_NORMAL) to avoid UI/call stutter
    local_files_only: bool = False    # Strict zero-network offline mode once model is cached
    # whisper.cpp options
    whisper_cpp_bin: str = "whisper-cli"
    whisper_cpp_model_path: str = ""
    # OpenAI-compatible STT options (OpenAI, Groq, local Speaches/Whisper server)
    api_base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    api_key: str = ""


class DiarizationConfig(BaseModel):
    provider: str = "none"            # none | lightweight | sherpa-onnx | pyannote
    min_speakers: int = 1
    max_speakers: int = 6
    onnx_embedding_model_path: str = ""  # Optional 3D-Speaker / WeSpeaker .onnx model for sherpa-onnx
    hf_token_env: str = "HF_TOKEN"
    hf_token: str = ""


class LLMConfig(BaseModel):
    provider: str = "none"            # none (use MCP agent!) | ollama | openai-compatible | anthropic | mcp-tool
    model: str = "qwen2.5:3b"
    # Ollama
    ollama_base_url: str = "http://127.0.0.1:11434"
    # OpenAI-compatible (OpenAI, Groq, Gemini OpenAI endpoint, OpenRouter, LM Studio, llama-server)
    api_base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    api_key: str = ""
    # Anthropic
    anthropic_api_key_env: str = "ANTHROPIC_API_KEY"
    anthropic_api_key: str = ""
    # External MCP tool provider (optional: delegate extraction to another MCP server tool)
    mcp_command: list[str] = Field(default_factory=list)
    mcp_tool_name: str = ""
    mcp_args_template: dict[str, Any] = Field(default_factory=dict)
    # Chunking for long meetings on smaller context models
    max_chunk_chars: int = 14000
    temperature: float = 0.2


class ProcessingConfig(BaseModel):
    auto_process_on_stop: bool = False
    auto_transcribe_only: bool = True  # When auto-processing, stop after transcript if llm.provider == "none"


def _default_hotkey_prefix() -> str:
    # Windows intercepts Left Alt+Shift to switch keyboard layouts (e.g. EN-US <-> EN-IN)
    return "<ctrl>+<alt>" if sys.platform.startswith("win") else "<alt>+<shift>"


class HotkeyConfig(BaseModel):
    toggle_recording: str = Field(default_factory=lambda: f"{_default_hotkey_prefix()}+r")
    open_ui: str = Field(default_factory=lambda: f"{_default_hotkey_prefix()}+m")
    bookmark: str = Field(default_factory=lambda: f"{_default_hotkey_prefix()}+b")
    toggle_pause: str = Field(default_factory=lambda: f"{_default_hotkey_prefix()}+p")


class CustomDetectorRuleConfig(BaseModel):
    provider: str
    cidrs: list[str] = Field(default_factory=list)
    port_ranges: list[list[int]] = Field(default_factory=list)
    process_hints: list[str] = Field(default_factory=list)


class DetectorConfig(BaseModel):
    enabled: bool = True
    mode: str = "prompt"  # prompt | auto_record | passive | off
    poll_interval_seconds: float = 2.5         # Active/candidate poll interval (tightens when signal or event fires)
    idle_poll_interval_seconds: float = 6.0    # Relaxed idle poll interval (OS push events still wake in <50ms)
    event_driven: bool = True                  # Use OS push events (Linux pactl subscribe / Windows RegNotifyChangeKeyValue)
    enter_debounce_seconds: float = 5.0
    exit_debounce_seconds: float = 10.0
    prompt_timeout_seconds: int = 25
    on_meeting_end: str = "auto_stop"      # auto_stop | prompt | notify | ignore (manual recordings always prompt instead of force-stop)
    auto_stop_on_meeting_end: bool = True  # Legacy alias; honored alongside on_meeting_end
    enable_media_fallback: bool = True     # Tier 3 general-case heuristics for unlisted & listen-only meeting platforms
    fusion_threshold: float = 0.80         # Weighted evidence fusion threshold (0.0-1.5) required for IN_MEETING
    custom_rules: list[CustomDetectorRuleConfig] = Field(default_factory=list)


class AppConfig(BaseModel):
    data_dir: str = Field(default_factory=lambda: str(default_data_dir()))
    server: ServerConfig = Field(default_factory=ServerConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    diarization: DiarizationConfig = Field(default_factory=DiarizationConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    hotkey: HotkeyConfig = Field(default_factory=HotkeyConfig)
    detector: DetectorConfig = Field(default_factory=DetectorConfig)

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir).expanduser()

    @property
    def meetings_path(self) -> Path:
        return self.data_path / "meetings"

    @property
    def db_path(self) -> Path:
        return self.data_path / "meetnote.db"

    @property
    def server_url(self) -> str:
        return f"http://{self.server.host}:{self.server.port}"


def resolve_secret(direct_value: str, env_var_name: str) -> str:
    """Prefer explicit config value if set, else read from configured environment variable."""
    if direct_value.strip():
        return direct_value.strip()
    if env_var_name.strip():
        return os.environ.get(env_var_name.strip(), "").strip()
    return ""


def _strip_none(obj: Any) -> Any:
    """Recursively strip None values because TOML does not support null."""
    if isinstance(obj, dict):
        return {k: _strip_none(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_none(v) for v in obj if v is not None]
    return obj


class ConfigManager:
    def __init__(self, path: Path | None = None) -> None:
        env_cfg = os.environ.get("MEETNOTE_CONFIG")
        self.path = path or (Path(env_cfg).expanduser() if env_cfg else default_config_path())

    def load(self) -> AppConfig:
        if not self.path.exists():
            cfg = AppConfig()
            env_data = os.environ.get("MEETNOTE_DATA_DIR")
            if env_data:
                cfg.data_dir = env_data
            return cfg

        with self.path.open("rb") as f:
            raw = tomllib.load(f)

        cfg = AppConfig.model_validate(raw)
        env_data = os.environ.get("MEETNOTE_DATA_DIR")
        if env_data:
            cfg.data_dir = env_data
        return cfg

    def save(self, config: AppConfig) -> AppConfig:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = _strip_none(config.model_dump(mode="json"))
        with self.path.open("wb") as f:
            tomli_w.dump(payload, f)
        return config

    def ensure_exists(self) -> AppConfig:
        cfg = self.load()
        if not self.path.exists():
            self.save(cfg)
        return cfg
