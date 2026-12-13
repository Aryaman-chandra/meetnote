"""
Isolated low-priority worker subprocess for local faster-whisper transcription.

Running CTranslate2 / ONNXRuntime inside a short-lived worker process guarantees the OS
reclaims 100% of native library + heap arena memory (~250 MB - 2 GB) as soon as
transcription completes, keeping the MeetNote daemon permanently lean (~55-60 MB RSS).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from meetnote.config import AppConfig


def _apply_low_cpu_priority() -> None:
    """Lower worker CPU scheduling priority so multitasking/calls stay smooth on 4-core CPUs."""
    try:
        if sys.platform.startswith("win"):
            import ctypes

            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)  # type: ignore[attr-defined]
        else:
            os.nice(10)
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated faster-whisper STT worker")
    parser.add_argument("--audio", required=True)
    parser.add_argument("--track", required=True)
    parser.add_argument("--speaker", required=True)
    parser.add_argument("--config-json", required=True)
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--model-override", default=None)
    parser.add_argument("--language-override", default=None)
    parser.add_argument("--low-priority", action="store_true")
    args = parser.parse_args(argv)

    if args.low_priority:
        _apply_low_cpu_priority()

    cfg = AppConfig.model_validate_json(Path(args.config_json).read_text(encoding="utf-8"))
    from meetnote.providers.stt import _transcribe_faster_whisper_in_process

    def on_progress(frac: float, msg: str) -> None:
        print(json.dumps({"type": "progress", "progress": frac, "message": msg}), flush=True)

    lang_override = args.language_override
    if lang_override == "__UNSET__":
        lang_override = None

    segments = _transcribe_faster_whisper_in_process(
        Path(args.audio),
        track=args.track,
        speaker=args.speaker,
        config=cfg,
        model_override=args.model_override or None,
        language_override=lang_override,
        on_progress=on_progress,
    )
    payload = [s.model_dump(mode="json") for s in segments]
    Path(args.output_json).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
