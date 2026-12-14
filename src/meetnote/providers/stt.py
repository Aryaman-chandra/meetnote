"""Pluggable Speech-to-Text (STT) providers."""

from __future__ import annotations

import gc
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

import httpx

from meetnote.config import AppConfig, resolve_secret
from meetnote.models import TranscriptSegment, WordTimestamp
from meetnote.providers.base import ProgressCallback, STTProvider
from meetnote.transliterate import romanize_segments

logger = logging.getLogger(__name__)

_HINGLISH_ALIASES = {"hinglish", "hi-latn", "hi-en", "roman-hi"}
_HINGLISH_INITIAL_PROMPT = (
    "Hinglish conversation written in Roman English script: "
    "thik hai ye mai dekh lunga, kal meeting mein discuss karenge, haan bilkul sahi baat hai."
)


def resolve_stt_language(raw_language: str | None) -> tuple[str | None, bool, str | None]:
    """
    Resolve configured language string into `(whisper_language, romanize_hinglish, initial_prompt)`.
    - 'hinglish' (or 'hi-latn' / 'hi-en') -> whisper language='hi' + Hinglish prompt + Devanagari->Roman post-pass
      so BOTH mic and system tracks stay consistent and never get mis-translated to English or left in Devanagari.
    - '' / 'auto' / None -> whisper language=None (with per-30s multilingual auto-detect).
    """
    norm = (raw_language or "").strip().lower()
    if norm in ("", "auto", "none"):
        return None, False, None
    if norm in _HINGLISH_ALIASES:
        return "hi", True, _HINGLISH_INITIAL_PROMPT
    return norm, False, None

# Curated local faster-whisper presets surfaced in CLI, Web GUI, and MCP.
STT_MODEL_PRESETS: list[dict[str, Any]] = [
    {
        "id": "large-v3-turbo",
        "label": "Large v3 Turbo — Best Hindi / Hinglish / Multilingual",
        "multilingual": True,
        "size": "~1.6 GB",
        "repo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    },
    {
        "id": "small",
        "label": "Small — Fast Multilingual (Hindi / Hinglish / English)",
        "multilingual": True,
        "size": "~480 MB",
        "repo": "Systran/faster-whisper-small",
    },
    {
        "id": "medium",
        "label": "Medium — High-Accuracy Multilingual",
        "multilingual": True,
        "size": "~1.5 GB",
        "repo": "Systran/faster-whisper-medium",
    },
    {
        "id": "base.en",
        "label": "Base (EN) — Fastest English-Only",
        "multilingual": False,
        "size": "~145 MB",
        "repo": "Systran/faster-whisper-base.en",
    },
    {
        "id": "small.en",
        "label": "Small (EN) — Balanced English-Only",
        "multilingual": False,
        "size": "~480 MB",
        "repo": "Systran/faster-whisper-small.en",
    },
    {
        "id": "tiny.en",
        "label": "Tiny (EN) — Ultra-Fast English-Only",
        "multilingual": False,
        "size": "~75 MB",
        "repo": "Systran/faster-whisper-tiny.en",
    },
]

_FASTER_WHISPER_REPOS: dict[str, str] = {
    "tiny.en": "Systran/faster-whisper-tiny.en",
    "tiny": "Systran/faster-whisper-tiny",
    "base.en": "Systran/faster-whisper-base.en",
    "base": "Systran/faster-whisper-base",
    "small.en": "Systran/faster-whisper-small.en",
    "small": "Systran/faster-whisper-small",
    "medium.en": "Systran/faster-whisper-medium.en",
    "medium": "Systran/faster-whisper-medium",
    "large-v1": "Systran/faster-whisper-large-v1",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "turbo": "mobiuslabsgmbh/faster-whisper-large-v3-turbo",
    "distil-large-v2": "Systran/faster-distil-whisper-large-v2",
    "distil-medium.en": "Systran/faster-distil-whisper-medium.en",
    "distil-small.en": "Systran/faster-distil-whisper-small.en",
    "distil-large-v3": "Systran/faster-distil-whisper-large-v3",
    "distil-large-v3.5": "distil-whisper/distil-large-v3.5-ct2",
}


def _hf_hub_cache_dir() -> Path:
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"]).expanduser()
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]).expanduser() / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def is_stt_model_cached(model_id: str) -> bool:
    """Return True if a faster-whisper model is already downloaded in the local HF cache or on disk."""
    name = (model_id or "").strip()
    if not name:
        return False
    local_path = Path(name).expanduser()
    if local_path.exists():
        return True
    repo = _FASTER_WHISPER_REPOS.get(name, name if "/" in name else "")
    if not repo:
        return False
    repo_dir = _hf_hub_cache_dir() / f"models--{repo.replace('/', '--')}" / "snapshots"
    if not repo_dir.is_dir():
        return False
    try:
        for snap in repo_dir.iterdir():
            if snap.is_dir() and (snap / "model.bin").exists():
                return True
    except OSError:
        return False
    return False


def _load_audio_16k_float32(audio_path: Path):
    """
    Decode audio directly to 16 kHz mono float32 numpy array without PyAV
    (faster on WAV and immune to PyAV `metadata_errors` breaking changes).
    """
    import numpy as np  # type: ignore[import-not-found]

    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                if (
                    wf.getframerate() == 16000
                    and wf.getnchannels() == 1
                    and wf.getsampwidth() == 2
                ):
                    raw = wf.readframes(wf.getnframes())
                    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        except wave.Error:
            pass

    if shutil.which("ffmpeg"):
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(audio_path),
                "-f",
                "f32le",
                "-ac",
                "1",
                "-ar",
                "16000",
                "pipe:1",
            ],
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return np.frombuffer(proc.stdout, dtype=np.float32).copy()

    return str(audio_path)


def _transcribe_faster_whisper_in_process(
    audio_path: Path,
    *,
    track: str,
    speaker: str,
    config: AppConfig,
    model_override: str | None = None,
    language_override: str | None = None,
    on_progress: ProgressCallback | None = None,
) -> list[TranscriptSegment]:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    stt_cfg = config.stt
    model_name = model_override or stt_cfg.model
    raw_language = language_override if language_override is not None else stt_cfg.language
    whisper_lang, romanize_hinglish, initial_prompt = resolve_stt_language(raw_language)

    if on_progress:
        on_progress(0.05, f"Loading faster-whisper model '{model_name}'...")

    # Try local cache first if local_files_only is enabled (avoids HF Hub network metadata round-trip)
    model = WhisperModel(
        model_name,
        device=stt_cfg.device,
        compute_type=stt_cfg.compute_type,
        cpu_threads=stt_cfg.cpu_threads,
        local_files_only=stt_cfg.local_files_only,
    )
    try:
        audio_input = _load_audio_16k_float32(audio_path)
        transcribe_kwargs: dict[str, Any] = {
            "language": whisper_lang,
            "vad_filter": stt_cfg.vad_filter,
            "vad_parameters": {"min_silence_duration_ms": 400},
            "word_timestamps": True,
            "beam_size": 5,
        }
        if whisper_lang is None:
            # Re-detect language per 30s chunk instead of locking a 2-hour track to the first 30s
            transcribe_kwargs["multilingual"] = True
        if initial_prompt:
            transcribe_kwargs["initial_prompt"] = initial_prompt

        segments_iter, info = model.transcribe(audio_input, **transcribe_kwargs)
        total_dur = max(float(getattr(info, "duration", 0.0) or 0.0), 0.1)
        results: list[TranscriptSegment] = []
        for seg in segments_iter:
            text = seg.text.strip()
            if not text:
                continue
            words = [
                WordTimestamp(
                    start=round(float(w.start), 3),
                    end=round(float(w.end), 3),
                    word=w.word,
                    probability=round(float(w.probability), 3) if w.probability is not None else None,
                )
                for w in (seg.words or [])
            ]
            results.append(
                TranscriptSegment(
                    start=round(float(seg.start), 3),
                    end=round(float(seg.end), 3),
                    speaker=speaker,
                    track=track,
                    text=text,
                    confidence=round(float(seg.avg_logprob), 3)
                    if getattr(seg, "avg_logprob", None) is not None
                    else None,
                    words=words,
                )
            )
            if on_progress:
                frac = min(0.99, float(seg.end) / total_dur)
                on_progress(frac, f"Transcribing {track} ({int(frac * 100)}%)...")
        if romanize_hinglish:
            romanize_segments(results)
        return results
    finally:
        del model
        gc.collect()


class FasterWhisperSTTProvider(STTProvider):
    name = "faster-whisper"
    description = "Local CTranslate2 Whisper (int8 CPU / CUDA, Silero VAD, isolated low-priority worker). Fast & private."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        if importlib.util.find_spec("faster_whisper") is None:
            return False, "Install optional extra: `uv sync --extra local-stt`"
        return True, None

    def _transcribe_isolated(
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
        with tempfile.TemporaryDirectory(prefix="meetnote_stt_worker_") as tmp:
            cfg_file = Path(tmp) / "config.json"
            out_file = Path(tmp) / "segments.json"
            cfg_file.write_text(config.model_dump_json(), encoding="utf-8")

            cmd = [
                sys.executable,
                "-m",
                "meetnote.providers.stt_worker",
                "--audio",
                str(audio_path),
                "--track",
                track,
                "--speaker",
                speaker,
                "--config-json",
                str(cfg_file),
                "--output-json",
                str(out_file),
                "--language-override",
                "__UNSET__" if language_override is None else language_override,
            ]
            if model_override:
                cmd.extend(["--model-override", model_override])
            if config.stt.low_priority:
                cmd.append("--low-priority")

            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=flags,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    if ev.get("type") == "progress" and on_progress:
                        on_progress(float(ev.get("progress", 0.0)), str(ev.get("message", "")))
                except json.JSONDecodeError:
                    pass

            stderr_text = proc.stderr.read().strip() if proc.stderr else ""
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"Isolated faster-whisper worker failed (exit {rc}): {stderr_text}")
            if not out_file.exists():
                raise RuntimeError("Isolated faster-whisper worker did not write segments output")

            raw = json.loads(out_file.read_text(encoding="utf-8"))
            return [TranscriptSegment.model_validate(item) for item in raw]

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
        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"faster-whisper unavailable: {reason}")

        if config.stt.isolate_subprocess:
            return self._transcribe_isolated(
                audio_path,
                track=track,
                speaker=speaker,
                config=config,
                model_override=model_override,
                language_override=language_override,
                on_progress=on_progress,
            )

        return _transcribe_faster_whisper_in_process(
            audio_path,
            track=track,
            speaker=speaker,
            config=config,
            model_override=model_override,
            language_override=language_override,
            on_progress=on_progress,
        )


class WhisperCppSTTProvider(STTProvider):
    name = "whisper-cpp"
    description = "Local whisper.cpp CLI (`whisper-cli`) for ultra-low RAM CPU transcription."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        bin_name = config.stt.whisper_cpp_bin or "whisper-cli"
        if not shutil.which(bin_name):
            return False, f"Binary '{bin_name}' not found in PATH"
        model_path = Path(config.stt.whisper_cpp_model_path).expanduser() if config.stt.whisper_cpp_model_path else None
        if not model_path or not model_path.exists():
            return False, "Set `stt.whisper_cpp_model_path` to a ggml-*.bin model file"
        return True, None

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
        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"whisper-cpp unavailable: {reason}")

        stt_cfg = config.stt
        model_path = Path(model_override or stt_cfg.whisper_cpp_model_path).expanduser()
        raw_language = language_override if language_override is not None else (stt_cfg.language or "auto")
        whisper_lang, romanize_hinglish, _ = resolve_stt_language(raw_language)
        language = whisper_lang or "auto"

        if on_progress:
            on_progress(0.1, f"Running {stt_cfg.whisper_cpp_bin} on {track}...")

        with tempfile.TemporaryDirectory(prefix="meetnote_wcpp_") as tmp:
            out_prefix = Path(tmp) / "out"
            cmd = [
                stt_cfg.whisper_cpp_bin,
                "-m",
                str(model_path),
                "-f",
                str(audio_path),
                "-l",
                language,
                "-t",
                str(stt_cfg.cpu_threads),
                "-oj",
                "-of",
                str(out_prefix),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"whisper-cpp failed: {proc.stderr.strip() or proc.stdout.strip()}")

            json_file = Path(f"{out_prefix}.json")
            if not json_file.exists():
                raise RuntimeError("whisper-cpp did not produce expected JSON output")

            data = json.loads(json_file.read_text(encoding="utf-8"))
            results: list[TranscriptSegment] = []
            for item in data.get("transcription", []):
                text = (item.get("text") or "").strip()
                if not text:
                    continue
                offsets = item.get("offsets") or {}
                start_ms = float(offsets.get("from", 0))
                end_ms = float(offsets.get("to", start_ms))
                results.append(
                    TranscriptSegment(
                        start=round(start_ms / 1000.0, 3),
                        end=round(end_ms / 1000.0, 3),
                        speaker=speaker,
                        track=track,
                        text=text,
                    )
                )
            if romanize_hinglish:
                romanize_segments(results)
            if on_progress:
                on_progress(1.0, f"Finished {track}")
            return results


class OpenAICompatibleSTTProvider(STTProvider):
    name = "openai-compatible"
    description = "OpenAI-compatible /audio/transcriptions API (OpenAI, Groq Whisper, local Speaches/Whisper server)."
    requires_api_key = True

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        base = config.stt.api_base_url.strip()
        if not base:
            return False, "Set `stt.api_base_url`"
        key = resolve_secret(config.stt.api_key, config.stt.api_key_env)
        is_local = "127.0.0.1" in base or "localhost" in base
        if not key and not is_local:
            return False, f"Set `{config.stt.api_key_env}` or `stt.api_key`"
        return True, None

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
        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"openai-compatible STT unavailable: {reason}")

        stt_cfg = config.stt
        api_key = resolve_secret(stt_cfg.api_key, stt_cfg.api_key_env) or "local"
        base_url = stt_cfg.api_base_url.rstrip("/")
        model = model_override or stt_cfg.model or "whisper-1"
        raw_language = language_override if language_override is not None else stt_cfg.language
        language, romanize_hinglish, initial_prompt = resolve_stt_language(raw_language)

        if on_progress:
            on_progress(0.15, f"Uploading {track} to {base_url}...")

        # Compress to lightweight ogg/opus if WAV is large (>20MB) so cloud API 25MB limit isn't hit
        upload_path = audio_path
        tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        if audio_path.stat().st_size > 20 * 1024 * 1024 and shutil.which("ffmpeg"):
            tmp_dir = tempfile.TemporaryDirectory(prefix="meetnote_stt_")
            compressed = Path(tmp_dir.name) / f"{track}.ogg"
            res = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(audio_path),
                    "-c:a",
                    "libopus",
                    "-b:a",
                    "32k",
                    str(compressed),
                ],
                capture_output=True,
                check=False,
            )
            if res.returncode == 0 and compressed.exists():
                upload_path = compressed

        try:
            data: dict[str, str] = {
                "model": model,
                "response_format": "verbose_json",
            }
            if language:
                data["language"] = language
            if initial_prompt:
                data["prompt"] = initial_prompt

            headers = {"Authorization": f"Bearer {api_key}"}
            with upload_path.open("rb") as f:
                files = {"file": (upload_path.name, f, "application/octet-stream")}
                with httpx.Client(timeout=300.0) as client:
                    resp = client.post(
                        f"{base_url}/audio/transcriptions",
                        headers=headers,
                        data=data,
                        files=files,
                    )
                    resp.raise_for_status()
                    payload = resp.json()

            results: list[TranscriptSegment] = []
            raw_segments = payload.get("segments") or []
            if raw_segments:
                for seg in raw_segments:
                    text = (seg.get("text") or "").strip()
                    if not text:
                        continue
                    results.append(
                        TranscriptSegment(
                            start=round(float(seg.get("start", 0.0)), 3),
                            end=round(float(seg.get("end", 0.0)), 3),
                            speaker=speaker,
                            track=track,
                            text=text,
                        )
                    )
            elif payload.get("text"):
                results.append(
                    TranscriptSegment(
                        start=0.0,
                        end=float(payload.get("duration", 0.0) or 0.0),
                        speaker=speaker,
                        track=track,
                        text=str(payload["text"]).strip(),
                    )
                )

            if romanize_hinglish:
                romanize_segments(results)
            if on_progress:
                on_progress(1.0, f"Received {len(results)} segments for {track}")
            return results
        finally:
            if tmp_dir is not None:
                tmp_dir.cleanup()
