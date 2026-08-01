"""Persist analysis results so a later re-cut does not re-run Whisper.

The chat refinement layer re-renders clips with new in/out points. Rebuilding
burned captions for a new window needs the *timed* transcript, not the flat
`transcript_text` that `candidates.json` stores per candidate. Without this
cache a re-cut would silently drop its captions -- which is exactly the kind of
quiet degradation this project is meant not to do.

Audio RMS is stored too, so `list_alternate_moments` can rescore windows the
original run did not pick. It is rounded hard: at a 0.1s hop a ten-minute
source is ~6000 samples, and four decimal places is far more precision than a
percentile-normalised interest curve can use.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional

from .models import SignalSet, TranscriptSegment

CACHE_NAME = "signals.json"
_FORMAT_VERSION = 1


def _serialize(signals: SignalSet) -> dict:
    return {
        "source": str(signals.source),
        "duration": round(signals.duration, 3),
        "scene_cuts": [round(t, 3) for t in signals.scene_cuts],
        "audio_hop_s": signals.audio_hop_s,
        "audio_rms": [[round(t, 3), round(v, 4)] for t, v in signals.audio_rms],
        "transcript": [
            {"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text}
            for s in signals.transcript
        ],
        "available": dict(signals.available),
        "notes": list(signals.notes),
    }


def _deserialize(payload: dict) -> SignalSet:
    return SignalSet(
        source=Path(payload["source"]),
        duration=float(payload.get("duration", 0.0)),
        scene_cuts=[float(t) for t in payload.get("scene_cuts", [])],
        audio_rms=[(float(t), float(v)) for t, v in payload.get("audio_rms", [])],
        audio_hop_s=float(payload.get("audio_hop_s", 0.1)),
        transcript=[
            TranscriptSegment(
                start=float(s["start"]), end=float(s["end"]), text=s.get("text", "")
            )
            for s in payload.get("transcript", [])
        ],
        available=dict(payload.get("available", {})),
        notes=list(payload.get("notes", [])),
    )


def save_signals(output_dir: Path, signal_sets: Iterable[SignalSet]) -> Path:
    path = output_dir / CACHE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "format_version": _FORMAT_VERSION,
        "sources": [_serialize(s) for s in signal_sets],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def load_signals(output_dir: Path) -> tuple[dict[str, SignalSet], Optional[str]]:
    """Return {source_path: SignalSet} and a note when the cache is unusable.

    A missing or unreadable cache is never fatal: the caller falls back to
    rendering without transcript-derived captions and says so.
    """
    path = output_dir / CACHE_NAME
    if not path.is_file():
        return {}, (
            f"no {CACHE_NAME} in {output_dir} -- re-cuts cannot rebuild speech "
            f"captions. Re-run `python clipper.py run` to regenerate it."
        )

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return {}, f"{CACHE_NAME} could not be read ({exc}); ignoring it."

    if payload.get("format_version") != _FORMAT_VERSION:
        return {}, (
            f"{CACHE_NAME} was written by a different version "
            f"({payload.get('format_version')!r}); ignoring it."
        )

    out: dict[str, SignalSet] = {}
    for item in payload.get("sources", []):
        try:
            signals = _deserialize(item)
        except (KeyError, TypeError, ValueError) as exc:
            return out, f"{CACHE_NAME} has a malformed entry ({exc}); ignoring it."
        out[str(signals.source)] = signals
    return out, None
