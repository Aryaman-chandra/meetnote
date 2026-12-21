"""
Pluggable Speaker Diarization providers for separating multiple remote participants:
1. `none`         — Dual-track separation only ('Me' vs 'Remote'). Fastest.
2. `lightweight`  — CPU MFCC + Delta + Pitch (F0) + CMVN + Silhouette Auto-K + temporal smoothing (numpy + scipy).
3. `sherpa-onnx`  — Fast CPU neural speaker embeddings (3D-Speaker / WeSpeaker ONNX, ~30 MB, no PyTorch).
4. `pyannote`     — High-accuracy neural diarization via pyannote.audio (requires PyTorch + HF_TOKEN).
"""

from __future__ import annotations

import importlib.util
import logging
import wave
from pathlib import Path

from meetnote.config import AppConfig, resolve_secret
from meetnote.models import TranscriptSegment
from meetnote.providers.base import DiarizationProvider

logger = logging.getLogger(__name__)


def _hz_to_mel(hz):
    import numpy as np

    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel):
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(n_fft: int, sample_rate: int, n_mels: int = 26, fmin: float = 80.0, fmax: float = 7600.0):
    """Build triangular Mel filterbank matrix of shape (n_mels, n_fft // 2 + 1)."""
    import numpy as np

    fmax = min(fmax, sample_rate / 2.0 - 1.0)
    mel_pts = np.linspace(_hz_to_mel(fmin), _hz_to_mel(fmax), n_mels + 2)
    hz_pts = _mel_to_hz(mel_pts)
    bins = np.floor((n_fft + 1) * hz_pts / sample_rate).astype(int)
    n_freqs = n_fft // 2 + 1
    fb = np.zeros((n_mels, n_freqs), dtype=np.float32)

    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center <= left:
            center = left + 1
        if right <= center:
            right = center + 1
        for k in range(left, min(center, n_freqs)):
            fb[m - 1, k] = (k - left) / float(center - left)
        for k in range(center, min(right, n_freqs)):
            fb[m - 1, k] = (right - k) / float(right - center)
    return fb


def _estimate_frame_pitch_hz(frame, sample_rate: int, fmin: float = 75.0, fmax: float = 380.0) -> float | None:
    """Estimate voiced fundamental frequency F0 (Hz) via normalized autocorrelation."""
    import numpy as np

    frame = frame - np.mean(frame)
    energy = float(np.dot(frame, frame))
    if energy < 1e-6:
        return None
    corr = np.correlate(frame, frame, mode="full")[len(frame) - 1 :]
    min_lag = max(1, int(sample_rate / fmax))
    max_lag = min(len(corr) - 1, int(sample_rate / fmin))
    if max_lag <= min_lag:
        return None
    window = corr[min_lag:max_lag]
    best_idx = int(np.argmax(window))
    peak = float(window[best_idx]) / energy
    if peak < 0.35:
        return None  # Unvoiced / noise frame
    lag = min_lag + best_idx
    return float(sample_rate) / float(lag)


def _extract_segment_voiceprint(chunk, rate: int, mel_fb, dct_mat):
    """
    Extract an acoustic speaker voiceprint combining:
    - Mean + Std of MFCCs C1..C13 (dropping C0 energy -> volume-invariant vocal tract shape)
    - Median & IQR of voiced fundamental frequency F0 (log-Hz pitch separates deeper vs higher voices)
    - Spectral centroid & rolloff (timbre brightness)
    """
    import numpy as np

    n_fft = 512
    hop = 256
    if len(chunk) < n_fft:
        return None

    # Pre-emphasis filter highlights vocal formants
    emphasized = np.append(chunk[0], chunk[1:] - 0.97 * chunk[:-1])
    window = np.hanning(n_fft).astype(np.float32)
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / rate)

    frame_mfccs = []
    frame_pitches = []
    frame_centroids = []

    for pos in range(0, len(emphasized) - n_fft + 1, hop):
        raw_frame = chunk[pos : pos + n_fft]
        rms = float(np.sqrt(np.mean(raw_frame**2)))
        if rms < 0.006:
            continue
        frame = emphasized[pos : pos + n_fft] * window
        power = (np.abs(np.fft.rfft(frame)) ** 2) + 1e-10
        mel_energies = np.log(np.dot(mel_fb, power) + 1e-10)
        mfcc = np.dot(dct_mat, mel_energies)[1:14]  # C1..C13 (skip C0 loudness)
        frame_mfccs.append(mfcc)

        f0 = _estimate_frame_pitch_hz(raw_frame, rate)
        if f0 is not None:
            frame_pitches.append(float(np.log2(f0 / 100.0)))

        mag = np.sqrt(power)
        frame_centroids.append(float(np.sum(freqs * mag) / (np.sum(mag) + 1e-8)) / (rate / 2.0))

    if not frame_mfccs:
        return None

    mfcc_mat = np.vstack(frame_mfccs)
    mean_mfcc = np.mean(mfcc_mat, axis=0)
    std_mfcc = np.std(mfcc_mat, axis=0)
    # Weight pitch strongly (scaled to match MFCC magnitude) since F0 is a top speaker discriminator
    pitch_med = float(np.median(frame_pitches)) * 3.0 if frame_pitches else 0.0
    pitch_std = float(np.std(frame_pitches)) * 1.5 if len(frame_pitches) > 1 else 0.0
    cent_med = float(np.median(frame_centroids)) * 2.5 if frame_centroids else 0.0

    return np.concatenate([mean_mfcc, std_mfcc * 0.5, np.array([pitch_med, pitch_std, cent_med], dtype=np.float32)])


def _cosine_silhouette_score(dist_matrix, labels) -> float:
    """Pure numpy silhouette score (no scikit-learn dependency required!)."""
    import numpy as np

    unique = np.unique(labels)
    if len(unique) < 2 or len(labels) <= len(unique):
        return -1.0

    scores = []
    for i in range(len(labels)):
        lbl = labels[i]
        same = (labels == lbl)
        same[i] = False
        if not np.any(same):
            scores.append(0.0)
            continue
        a_i = float(np.mean(dist_matrix[i, same]))
        b_i = float("inf")
        for other in unique:
            if other == lbl:
                continue
            other_mask = labels == other
            if np.any(other_mask):
                b_i = min(b_i, float(np.mean(dist_matrix[i, other_mask])))
        denom = max(a_i, b_i)
        scores.append((b_i - a_i) / denom if denom > 1e-9 else 0.0)
    return float(np.mean(scores))


def _smooth_short_speaker_flips(
    segments: list[TranscriptSegment],
    labels: list[str],
    *,
    max_flip_duration: float = 0.85,
    max_flip_words: int = 3,
) -> list[str]:
    """Smooth brief isolated micro-backchannel flips (e.g. 'yeah' / 'right') flanked by the same speaker."""
    if len(labels) < 3:
        return labels
    out = list(labels)
    for i in range(1, len(out) - 1):
        dur = max(0.0, segments[i].end - segments[i].start)
        word_count = len(segments[i].text.split())
        if (
            dur <= max_flip_duration
            and word_count <= max_flip_words
            and out[i - 1] == out[i + 1]
            and out[i] != out[i - 1]
        ):
            # Only smooth if adjacent turns are temporally close (< 2.0s gap)
            gap_prev = segments[i].start - segments[i - 1].end
            gap_next = segments[i + 1].start - segments[i].end
            if gap_prev <= 2.0 and gap_next <= 2.0:
                out[i] = out[i - 1]
    return out


def _cluster_embeddings_auto_k(
    embeddings,
    *,
    min_speakers: int = 1,
    max_speakers: int = 6,
    single_speaker_dispersion_threshold: float = 0.14,
    durations: list[float] | None = None,
    min_centroid_cosine_distance: float = 0.24,
) -> list[int]:
    """
    Cluster L2-normalized speaker embeddings using Ward Agglomerative Clustering
    with strict centroid-separation validation (preventing false multi-speaker splits
    on 1-on-1 calls!).

    Key safeguards:
    - Never mean-centers embeddings before clustering (mean-centering a single speaker
      shatters one voice around the origin and falsely inflates K up to max_speakers).
    - Fits clusters on clean turns (>= 1.5s when enough exist) and assigns short turns
      (< 1.5s backchannels) to their nearest surviving cluster centroid.
    - Absorbs tiny outlier clusters (< max(2, 4% of turns)) and requires EVERY surviving
      pair of clusters to have raw centroid cosine distance >= `min_centroid_cosine_distance`.
    """
    import numpy as np
    from scipy.cluster.hierarchy import fcluster, linkage  # type: ignore[import-not-found]
    from scipy.spatial.distance import pdist, squareform  # type: ignore[import-not-found]

    n = len(embeddings)
    if n <= 1:
        return [1] * n

    raw_norms = np.linalg.norm(embeddings, axis=1, keepdims=True)
    raw_normed = np.where(raw_norms > 1e-8, embeddings / np.maximum(raw_norms, 1e-8), embeddings)

    raw_dists = pdist(raw_normed, metric="cosine")
    if len(raw_dists) == 0 or float(np.percentile(raw_dists, 90)) < single_speaker_dispersion_threshold:
        if min_speakers <= 1:
            return [1] * n

    # Fit clusters on longer, acoustically reliable turns (>= 1.5s) when available
    if durations is not None and len(durations) == n:
        dur_arr = np.asarray(durations, dtype=np.float32)
        fit_mask = dur_arr >= 1.5
        if int(np.sum(fit_mask)) >= max(6, min_speakers * 2):
            fit_normed = raw_normed[fit_mask]
        else:
            fit_normed = raw_normed
    else:
        fit_normed = raw_normed

    n_fit = len(fit_normed)
    lo = max(2, min_speakers)
    hi = min(max(lo, max_speakers), n_fit - 1)
    if hi < 2:
        return [1] * n

    # Ward linkage on L2-normalized vectors minimizes within-cluster cosine variance cleanly
    Z = linkage(fit_normed, method="ward")
    fit_dists = np.nan_to_num(pdist(fit_normed, metric="cosine"), nan=0.0, posinf=1.0, neginf=0.0)
    fit_dist_mat = squareform(fit_dists)

    min_cluster_size = 1 if n_fit < 12 else max(2, int(round(n_fit * 0.04)))

    best_k = 1
    best_score = 0.16 if min_speakers <= 1 else -2.0
    best_centroids = None

    for k in range(lo, hi + 1):
        cand = fcluster(Z, t=k, criterion="maxclust")
        uniq, cnts = np.unique(cand, return_counts=True)
        major_ids = [int(u) for u, c in zip(uniq, cnts, strict=True) if int(c) >= min_cluster_size]
        if len(major_ids) < 2:
            continue

        # Compute L2-normalized centroids of major clusters
        centroids = []
        for u in major_ids:
            c_vec = fit_normed[cand == u].mean(axis=0)
            c_norm = float(np.linalg.norm(c_vec))
            centroids.append(c_vec / max(c_norm, 1e-8))
        cent_mat = np.vstack(centroids)

        # Reassign any absorbed outlier points to nearest major centroid
        sims = fit_normed @ cent_mat.T
        clean_labels = np.argmax(sims, axis=1) + 1
        if len(np.unique(clean_labels)) < 2:
            continue

        # Recompute centroids after outlier absorption and enforce minimum inter-speaker separation
        final_cents = []
        for cid in sorted(np.unique(clean_labels)):
            c_vec = fit_normed[clean_labels == cid].mean(axis=0)
            c_norm = float(np.linalg.norm(c_vec))
            final_cents.append(c_vec / max(c_norm, 1e-8))
        final_cent_mat = np.vstack(final_cents)

        min_pair_dist = float("inf")
        for i in range(len(final_cents)):
            for j in range(i + 1, len(final_cents)):
                cd = 1.0 - float(np.dot(final_cents[i], final_cents[j]))
                if cd < min_pair_dist:
                    min_pair_dist = cd

        if min_speakers <= 1 and min_pair_dist < min_centroid_cosine_distance:
            continue

        score = _cosine_silhouette_score(fit_dist_mat, clean_labels)
        if score > best_score:
            best_score = score
            best_k = len(final_cents)
            best_centroids = final_cent_mat

    if best_centroids is None or best_k <= 1:
        logger.debug("Diarization auto-K stayed at k=1 (no split passed centroid separation %.2f)", min_centroid_cosine_distance)
        return [1] * n

    # Assign ALL segments (including short <1.5s backchannels) to their nearest cluster centroid
    all_sims = raw_normed @ best_centroids.T
    assigned = np.argmax(all_sims, axis=1) + 1
    logger.debug("Diarization auto-K selected k=%d (silhouette=%.3f)", best_k, best_score)
    return [int(x) for x in assigned]


def _load_wav_mono_float32(audio_path: Path):
    import numpy as np

    with wave.open(str(audio_path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())

    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    return pcm, rate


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
    """
    CPU-optimized MFCC + Pitch (F0) + Silhouette Auto-K speaker diarizer (requires numpy + scipy only).
    Zero PyTorch download, volume-invariant, automatically avoids false splits on 1-on-1 calls,
    and smooths short backchannel flips.
    """

    name = "lightweight"
    description = "Fast CPU MFCC + Pitch + Auto-K diarizer on the remote track (numpy + scipy, no PyTorch)."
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
        from scipy.fft import dct  # type: ignore[import-not-found]

        pcm, rate = _load_wav_mono_float32(audio_path)
        n_mels = 26
        mel_fb = _build_mel_filterbank(512, rate, n_mels=n_mels)
        dct_mat = dct(np.eye(n_mels, dtype=np.float32), type=2, norm="ortho", axis=0)

        features = []
        valid_indices = []
        valid_durations = []
        for idx, seg in enumerate(segments):
            s0 = max(0, int(seg.start * rate))
            s1 = min(len(pcm), int(seg.end * rate))
            vec = _extract_segment_voiceprint(pcm[s0:s1], rate, mel_fb, dct_mat)
            if vec is not None:
                features.append(vec)
                valid_indices.append(idx)
                valid_durations.append(max(0.0, seg.end - seg.start))

        if len(features) < 2:
            return segments

        mat = np.vstack(features)
        raw_clusters = _cluster_embeddings_auto_k(
            mat,
            min_speakers=config.diarization.min_speakers,
            max_speakers=config.diarization.max_speakers,
            durations=valid_durations,
        )

        # Relabel sequentially by first appearance (Remote 1, Remote 2, ...)
        order_map: dict[int, int] = {}
        assigned: dict[int, str] = {}
        for idx, raw_lbl in zip(valid_indices, raw_clusters, strict=False):
            if raw_lbl not in order_map:
                order_map[raw_lbl] = len(order_map) + 1
            assigned[idx] = f"{base_label} {order_map[raw_lbl]}"

        labels: list[str] = []
        last_label = f"{base_label} 1"
        for idx in range(len(segments)):
            spk = assigned.get(idx, last_label)
            last_label = spk
            labels.append(spk)

        smoothed = _smooth_short_speaker_flips(segments, labels)
        return [
            seg.model_copy(update={"speaker": spk})
            for seg, spk in zip(segments, smoothed, strict=True)
        ]


class SherpaOnnxDiarizationProvider(DiarizationProvider):
    """
    Fast CPU neural speaker embedding diarizer via `sherpa-onnx` (3D-Speaker / WeSpeaker ONNX).
    Gives near-pyannote neural accuracy on CPU (~30 MB model, 10x lighter & faster than PyTorch).
    """

    name = "sherpa-onnx"
    description = "Fast CPU neural speaker embeddings via sherpa-onnx (~30 MB ONNX model, no PyTorch)."
    requires_api_key = False

    def is_available(self, config: AppConfig) -> tuple[bool, str | None]:
        if importlib.util.find_spec("sherpa_onnx") is None:
            return False, "Install optional extra: `uv sync --extra diarize-onnx`"
        model_path = Path(config.diarization.onnx_embedding_model_path).expanduser() if config.diarization.onnx_embedding_model_path else None
        if not model_path or not model_path.exists():
            return False, "Set `diarization.onnx_embedding_model_path` to a 3D-Speaker / WeSpeaker .onnx model"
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
            raise RuntimeError(f"sherpa-onnx diarizer unavailable: {reason}")

        import numpy as np  # type: ignore[import-not-found]
        import sherpa_onnx  # type: ignore[import-not-found]

        model_path = str(Path(config.diarization.onnx_embedding_model_path).expanduser())
        extractor_cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=model_path,
            num_threads=max(1, config.stt.cpu_threads),
            provider="cpu",
        )
        extractor = sherpa_onnx.SpeakerEmbeddingExtractor(extractor_cfg)
        pcm, rate = _load_wav_mono_float32(audio_path)

        embeddings = []
        valid_indices = []
        for idx, seg in enumerate(segments):
            s0 = max(0, int(seg.start * rate))
            s1 = min(len(pcm), int(seg.end * rate))
            chunk = pcm[s0:s1]
            if len(chunk) < int(rate * 0.25):
                continue
            stream = extractor.create_stream()
            stream.accept_waveform(sample_rate=rate, waveform=chunk.tolist())
            stream.input_finished()
            if extractor.is_ready(stream):
                emb = np.array(extractor.compute(stream), dtype=np.float32)
                embeddings.append(emb)
                valid_indices.append(idx)

        if len(embeddings) < 2:
            return segments

        raw_clusters = _cluster_embeddings_auto_k(
            np.vstack(embeddings),
            min_speakers=config.diarization.min_speakers,
            max_speakers=config.diarization.max_speakers,
            single_speaker_dispersion_threshold=0.22,
        )
        order_map: dict[int, int] = {}
        assigned: dict[int, str] = {}
        for idx, raw_lbl in zip(valid_indices, raw_clusters, strict=False):
            if raw_lbl not in order_map:
                order_map[raw_lbl] = len(order_map) + 1
            assigned[idx] = f"{base_label} {order_map[raw_lbl]}"

        labels = []
        last_label = f"{base_label} 1"
        for idx in range(len(segments)):
            spk = assigned.get(idx, last_label)
            last_label = spk
            labels.append(spk)

        smoothed = _smooth_short_speaker_flips(segments, labels)
        return [
            seg.model_copy(update={"speaker": spk})
            for seg, spk in zip(segments, smoothed, strict=True)
        ]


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

        import gc
        import inspect

        import torch  # type: ignore[import-not-found]
        from pyannote.audio import Pipeline  # type: ignore[import-not-found]

        token = resolve_secret(config.diarization.hf_token, config.diarization.hf_token_env)
        sig = inspect.signature(Pipeline.from_pretrained)
        auth_kw = {"token": token} if "token" in sig.parameters else {"use_auth_token": token}

        pipeline = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            **auth_kw,
        )
        try:
            # Pass in-memory float32 waveform tensor so we never break on torchaudio/torchcodec backends
            pcm, rate = _load_wav_mono_float32(audio_path)
            waveform = torch.from_numpy(pcm).unsqueeze(0)
            raw_out = pipeline(
                {"waveform": waveform, "sample_rate": rate},
                min_speakers=config.diarization.min_speakers,
                max_speakers=config.diarization.max_speakers,
            )
            # pyannote.audio 4.x wraps Annotation in DiarizeOutput.speaker_diarization
            annotation = getattr(raw_out, "speaker_diarization", raw_out)

            turns: list[tuple[float, float, str]] = [
                (float(turn.start), float(turn.end), str(spk))
                for turn, _, spk in annotation.itertracks(yield_label=True)
            ]
        finally:
            del pipeline
            gc.collect()

        if not turns:
            return segments

        speaker_order: dict[str, int] = {}
        labels: list[str] = []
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
            labels.append(label)

        smoothed = _smooth_short_speaker_flips(segments, labels)
        return [
            seg.model_copy(update={"speaker": spk})
            for seg, spk in zip(segments, smoothed, strict=True)
        ]
