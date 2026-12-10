"""Pluggable Speaker Diarization providers for separating multiple remote participants."""

from __future__ import annotations

import importlib.util
import logging
import wave
from pathlib import Path

from meetnote.config import AppConfig, resolve_secret
from meetnote.models import TranscriptSegment
from meetnote.providers.base import DiarizationProvider

logger = logging.getLogger(__name__)


class NoneDiarizationProvider(DiarizationProvider):
    name = "none"
    description = "Dual-track separation only ('Me' from mic vs 'Remote' from speaker output). Fastest."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        return True, None

    def diarize(
        self,
        audio_path: Path,
        segments: list[TranscriptSegment],
        *,
        config: AppConfig,
        base_label: str = "Remote",
    ) -> list[TranscriptSegment]:
        return segments


class LightweightDiarizationProvider(DiarizationProvider):
    """CPU-friendly acoustic clustering on the remote track using numpy + scipy."""

    name = "lightweight"
    description = "Fast CPU spectral-clustering diarizer on the remote track (requires numpy + scipy)."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        if importlib.util.find_spec("numpy") is None or importlib.util.find_spec("scipy") is None:
            return False, "Install optional extra: `uv sync --extra diarize-light`"
        return True, None

    def diarize(
        self,
        audio_path: Path,
        segments: list[TranscriptSegment],
        *,
        config: AppConfig,
        base_label: str = "Remote",
    ) -> list[TranscriptSegment]:
        if len(segments) <= 1 or not audio_path.exists():
            return segments

        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"lightweight diarizer unavailable: {reason}")

        import numpy as np  # type: ignore[import-not-found]
        from scipy.cluster.hierarchy import fcluster, linkage  # type: ignore[import-not-found]
        from scipy.spatial.distance import pdist  # type: ignore[import-not-found]

        with wave.open(str(audio_path), "rb") as wf:
            rate = wf.getframerate()
            channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())

        pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            pcm = pcm.reshape(-1, channels).mean(axis=1)

        # Extract compact acoustic fingerprint per segment (log-band energies + spectral centroid + ZCR)
        features = []
        valid_indices = []
        n_fft = 512
        window = np.hanning(n_fft)
        freqs = np.fft.rfftfreq(n_fft, d=1.0 / rate)
        band_edges = np.geomspace(80.0, min(7500.0, rate / 2.0 - 1.0), num=17)

        for idx, seg in enumerate(segments):
            s0 = max(0, int(seg.start * rate))
            s1 = min(len(pcm), int(seg.end * rate))
            chunk = pcm[s0:s1]
            if len(chunk) < n_fft:
                continue

            # Frame the segment and average spectral features
            hop = 256
            frames = []
            for pos in range(0, len(chunk) - n_fft + 1, hop):
                frame = chunk[pos : pos + n_fft] * window
                energy = float(np.sqrt(np.mean(frame**2)))
                if energy < 0.005:
                    continue
                spec = np.abs(np.fft.rfft(frame)) + 1e-8
                band_vals = []
                for b in range(len(band_edges) - 1):
                    mask = (freqs >= band_edges[b]) & (freqs < band_edges[b + 1])
                    band_vals.append(float(np.log(np.mean(spec[mask]) + 1e-6)))
                centroid = float(np.sum(freqs * spec) / np.sum(spec)) / (rate / 2.0)
                zcr = float(np.mean(np.abs(np.diff(np.signbit(frame)))))
                frames.append(band_vals + [centroid, zcr])

            if frames:
                vec = np.mean(frames, axis=0)
                norm = np.linalg.norm(vec)
                features.append(vec / norm if norm > 0 else vec)
                valid_indices.append(idx)

        if len(features) < 2:
            return segments

        mat = np.vstack(features)
        dists = pdist(mat, metric="cosine")
        if len(dists) == 0 or float(np.max(dists)) < 0.04:
            # Voices look nearly identical -> likely single remote speaker
            return [seg.model_copy(update={"speaker": f"{base_label} 1"}) for seg in segments]

        Z = linkage(dists, method="average")
        # Determine clusters using cosine distance threshold, capped at max_speakers
        labels = fcluster(Z, t=0.14, criterion="distance")
        max_spk = max(1, config.diarization.max_speakers)
        if len(set(labels)) > max_spk:
            labels = fcluster(Z, t=max_spk, criterion="maxclust")

        # Relabel sequentially in order of first appearance (Remote 1, Remote 2, ...)
        order_map: dict[int, int] = {}
        assigned: dict[int, str] = {}
        for idx, raw_lbl in zip(valid_indices, labels, strict=False):
            lbl_int = int(raw_lbl)
            if lbl_int not in order_map:
                order_map[lbl_int] = len(order_map) + 1
            assigned[idx] = f"{base_label} {order_map[lbl_int]}"

        updated: list[TranscriptSegment] = []
        last_label = f"{base_label} 1"
        for idx, seg in enumerate(segments):
            spk = assigned.get(idx, last_label)
            last_label = spk
            updated.append(seg.model_copy(update={"speaker": spk}))
        return updated


class PyannoteDiarizationProvider(DiarizationProvider):
    """High-accuracy neural speaker diarization via pyannote.audio."""

    name = "pyannote"
    description = "Neural speaker diarization via pyannote.audio (high accuracy, requires HF_TOKEN)."
    requires_api_key = True

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        try:
            spec = importlib.util.find_spec("pyannote.audio")
        except ModuleNotFoundError:
            spec = None
        if spec is None:
            return False, "Install optional extra: `uv sync --extra diarize-pyannote`"
        token = resolve_secret(config.diarization.hf_token, config.diarization.hf_token_env)
        if not token:
            return False, f"Set `{config.diarization.hf_token_env}` or `diarization.hf_token`"
        return True, None

    def diarize(
        self,
        audio_path: Path,
        segments: list[TranscriptSegment],
        *,
        config: AppConfig,
        base_label: str = "Remote",
    ) -> list[TranscriptSegment]:
        if not segments or not audio_path.exists():
            return segments

        avail, reason = self.is_available(config)
        if not avail:
            raise RuntimeError(f"pyannote unavailable: {reason}")

        from pyannote.audio import Pipeline  # type: ignore[import-not-found]

        token = resolve_secret(config.diarization.hf_token, config.diarization.hf_token_env)
        pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            use_auth_token=token,
        )
        diarization = pipeline(
            str(audio_path),
            min_speakers=config.diarization.min_speakers,
            max_speakers=config.diarization.max_speakers,
        )

        turns: list[tuple[float, float, str]] = [
            (float(turn.start), float(turn.end), str(spk))
            for turn, _, spk in diarization.itertracks(yield_label=True)
        ]
        if not turns:
            return segments

        speaker_order: dict[str, int] = {}
        updated: list[TranscriptSegment] = []
        for seg in segments:
            overlap_by_spk: dict[str, float] = {}
            for t_start, t_end, spk in turns:
                ov = max(0.0, min(seg.end, t_end) - max(seg.start, t_start))
                if ov > 0:
                    overlap_by_spk[spk] = overlap_by_spk.get(spk, 0.0) + ov
            if overlap_by_spk:
                best_spk = max(overlap_by_spk.items(), key=lambda kv: kv[1])[0]
                if best_spk not in speaker_order:
                    speaker_order[best_spk] = len(speaker_order) + 1
                label = f"{base_label} {speaker_order[best_spk]}"
            else:
                label = seg.speaker
            updated.append(seg.model_copy(update={"speaker": label}))
        return updated
