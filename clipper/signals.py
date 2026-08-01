"""Extract highlight signals from a source file: scenes, audio energy, speech.

Every analysis here degrades gracefully. If PySceneDetect or faster-whisper is
not installed, or a particular source has no audio track, the run continues
with fewer signals and records *which* ones were unavailable, so the final
report never implies more analysis happened than actually did.
"""

from __future__ import annotations

import tempfile
import wave
from pathlib import Path
from typing import Optional

from .media import MediaInfo, extract_audio_pcm, ffmpeg_path, probe, run
from .models import SignalSet, TranscriptSegment

# Analysis constants
_RMS_HOP_S = 0.10  # audio energy resolution
_SCENE_THRESHOLD = 27.0  # PySceneDetect ContentDetector default-ish
_FFMPEG_SCENE_THRESHOLD = 0.30  # fallback scene filter sensitivity


# --------------------------------------------------------------------------
# Scene detection
# --------------------------------------------------------------------------


def detect_scenes(path: Path, info: MediaInfo, notes: list[str]) -> tuple[list[float], bool]:
    """Return (cut timestamps, ran_successfully)."""
    if not info.has_video:
        notes.append("scene detection skipped: source has no video stream")
        return [], False

    cuts = _detect_scenes_pyscenedetect(path, notes)
    if cuts is not None:
        return cuts, True

    cuts = _detect_scenes_ffmpeg(path, notes)
    if cuts is not None:
        return cuts, True

    return [], False


def _detect_scenes_pyscenedetect(path: Path, notes: list[str]) -> Optional[list[float]]:
    try:
        from scenedetect import ContentDetector, detect  # type: ignore
    except ImportError:
        notes.append("scenedetect not installed; falling back to ffmpeg scene filter")
        return None

    try:
        scene_list = detect(str(path), ContentDetector(threshold=_SCENE_THRESHOLD))
    except Exception as exc:  # noqa: BLE001 - third-party can raise broadly
        notes.append(f"scenedetect failed ({type(exc).__name__}: {exc}); trying ffmpeg fallback")
        return None

    cuts = [scene[0].get_seconds() for scene in scene_list]
    return sorted({round(c, 3) for c in cuts if c > 0})


def _detect_scenes_ffmpeg(path: Path, notes: list[str]) -> Optional[list[float]]:
    ff = ffmpeg_path()
    if not ff:
        notes.append("ffmpeg unavailable; no scene detection")
        return None

    try:
        proc = run(
            [
                ff, "-hide_banner", "-nostdin",
                "-i", str(path),
                "-filter:v", f"select='gt(scene,{_FFMPEG_SCENE_THRESHOLD})',showinfo",
                "-f", "null", "-",
            ],
            timeout=1800,
        )
    except Exception as exc:  # noqa: BLE001
        notes.append(f"ffmpeg scene detection failed: {exc}")
        return None

    cuts: list[float] = []
    for line in (proc.stderr or "").splitlines():
        if "showinfo" not in line or "pts_time:" not in line:
            continue
        try:
            token = line.split("pts_time:", 1)[1].split()[0]
            cuts.append(round(float(token), 3))
        except (IndexError, ValueError):
            continue
    return sorted(set(cuts))


# --------------------------------------------------------------------------
# Audio energy
# --------------------------------------------------------------------------


def compute_audio_rms(
    wav_path: Path, hop_s: float = _RMS_HOP_S
) -> list[tuple[float, float]]:
    """Windowed RMS over a mono 16-bit PCM WAV, normalised to 0..1."""
    try:
        import numpy as np
    except ImportError:
        return []

    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
            return []
        sample_rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())

    if not frames:
        return []

    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    hop = max(1, int(sample_rate * hop_s))
    usable = (len(samples) // hop) * hop
    if usable == 0:
        return []

    windows = samples[:usable].reshape(-1, hop)
    rms = np.sqrt(np.mean(windows**2, axis=1))
    times = np.arange(len(rms)) * hop_s
    return [(float(t), float(r)) for t, r in zip(times, rms)]


def detect_audio_clipping(wav_path: Path, threshold: float = 0.995) -> float:
    """Fraction of samples at/near full scale -- a proxy for distortion."""
    try:
        import numpy as np
    except ImportError:
        return 0.0

    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2:
            return 0.0
        frames = wf.readframes(wf.getnframes())
    if not frames:
        return 0.0

    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size == 0:
        return 0.0
    return float((np.abs(samples) >= threshold).mean())


# --------------------------------------------------------------------------
# Transcription
# --------------------------------------------------------------------------


def transcribe(
    wav_path: Path,
    notes: list[str],
    model_size: str = "base",
    language: Optional[str] = None,
) -> list[TranscriptSegment]:
    """Local transcription via faster-whisper. Returns [] if unavailable."""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError:
        notes.append(
            "faster-whisper not installed; skipping transcript analysis "
            "(scene + audio-energy signals only)"
        )
        return []

    try:
        model = WhisperModel(model_size, device="auto", compute_type="int8")
        segments, _ = model.transcribe(
            str(wav_path),
            language=language,
            vad_filter=True,
            beam_size=5,
        )
        out = [
            TranscriptSegment(start=float(s.start), end=float(s.end), text=s.text.strip())
            for s in segments
            if s.text and s.text.strip()
        ]
    except Exception as exc:  # noqa: BLE001 - model load/runtime can raise broadly
        notes.append(f"transcription failed ({type(exc).__name__}: {exc}); continuing without it")
        return []

    if not out:
        notes.append("transcription produced no speech segments")
    return out


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def analyze_source(
    path: Path,
    *,
    enable_transcript: bool = True,
    whisper_model: str = "base",
    language: Optional[str] = None,
    workdir: Optional[Path] = None,
) -> tuple[SignalSet, MediaInfo]:
    """Run every available analysis over one source file."""
    info = probe(path)
    notes: list[str] = []
    signals = SignalSet(source=path, duration=info.duration, audio_hop_s=_RMS_HOP_S)

    cuts, scenes_ok = detect_scenes(path, info, notes)
    signals.scene_cuts = cuts
    signals.available["scenes"] = scenes_ok

    signals.available["audio_energy"] = False
    signals.available["transcript"] = False

    if not info.has_audio:
        notes.append(
            "source has no audio stream: audio-energy and transcript signals unavailable"
        )
    else:
        tmp_holder = None
        if workdir is None:
            tmp_holder = tempfile.TemporaryDirectory(prefix="clipper_")
            workdir = Path(tmp_holder.name)
        workdir.mkdir(parents=True, exist_ok=True)
        wav_path = workdir / f"{path.stem}.analysis.wav"

        try:
            extract_audio_pcm(path, wav_path)
            signals.audio_rms = compute_audio_rms(wav_path, _RMS_HOP_S)
            signals.available["audio_energy"] = bool(signals.audio_rms)
            if not signals.audio_rms:
                notes.append("audio energy analysis produced no windows (numpy missing?)")

            clip_fraction = detect_audio_clipping(wav_path)
            if clip_fraction > 0.005:
                notes.append(
                    f"WARNING: {clip_fraction * 100:.2f}% of audio samples are at full "
                    f"scale -- source audio may be clipped/distorted"
                )

            if enable_transcript:
                signals.transcript = transcribe(
                    wav_path, notes, model_size=whisper_model, language=language
                )
                signals.available["transcript"] = bool(signals.transcript)
            else:
                notes.append("transcript analysis disabled by --no-transcript")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"audio analysis failed: {exc}")
        finally:
            if tmp_holder is not None:
                tmp_holder.cleanup()

    signals.notes = notes
    return signals, info
