"""Detect captions already burned into the source footage.

Clipping work almost always starts from content that has been published once
already -- a Short, a Reel, a TikTok -- and published short-form usually has
subtitles burned into the pixels. This tool then burns its own on top, and the
result is two stacked layers of text. Both real clips tested against this
pipeline had it.

This is advisory only. It cannot be a hard block: a brief may legitimately
REQUIRE on-screen text, and the renderer has no way to reuse someone else's
burned captions. So the aim is a warning before the double-burn, not a refusal
after it, and a false positive is cheaper than a miss.

The heuristic is deliberately dumb: burned captions are a horizontal band of
high edge density that stays in the same place while the picture behind it
changes. Scene detail is busy too, but it moves. So the signal is TEMPORAL
PERSISTENCE of edge-dense rows, not edge density alone.

Structured as a pure core (`find_caption_band`, operating on a frames x rows
array of edge densities) plus a thin decoding wrapper, so the decision logic is
testable without ffmpeg, OpenCV or any media.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

# A row counts as "edge dense" for one frame when its edge fraction exceeds the
# frame's own median row by this much. Per-frame rather than global so a dark
# scene and a bright one are judged on their own terms.
_ROW_MULTIPLIER = 2.2

# ...and it has to clear this absolute floor too, so a frame that is almost
# entirely flat cannot promote near-zero noise into a "band" on ratio alone.
_ROW_FLOOR = 0.02

# A row must be edge dense in at least this fraction of sampled frames. This is
# the whole discriminator: captions persist, scene content moves.
#
# Tuned down from 0.6 against real footage. One of the two test clips cuts
# between shots framed differently, so its subtitles sit at slightly different
# heights and no single row is dense in most frames -- individual rows peaked at
# 0.64 but too few were strictly contiguous to form a band. Warning is cheap and
# missing a double-burn is not, so this leans permissive on purpose.
_PERSISTENCE = 0.45

# Rows that just miss the threshold should not split one caption region into two
# sub-minimum fragments. Bridging a few rows is what lets a band survive
# captions that shift a little between shots.
_BRIDGE_ROWS = 3

# Bands thinner than this are noise (a hairline, a horizon). Bands thicker than
# this are the picture itself, not a caption.
_MIN_BAND_FRAC = 0.015
_MAX_BAND_FRAC = 0.30

# Where captions actually live. Searching the whole frame turns every busy
# skyline into a detection; short-form subtitles sit low or centre.
_SEARCH_TOP_FRAC = 0.35

_FRAME_SAMPLES = 14


@dataclass
class CaptionBand:
    """What the detector found. `detected` False means 'no evidence', never 'no captions'."""

    detected: bool
    detail: str
    top_frac: Optional[float] = None
    bottom_frac: Optional[float] = None
    persistence: float = 0.0
    frames_used: int = 0

    def warning(self) -> Optional[str]:
        """The line the CLI shows. None when there is nothing to say."""
        if not self.detected:
            return None
        where = _describe_position(self.top_frac or 0.0, self.bottom_frac or 0.0)
        return (
            f"source appears to already have burned-in captions ({where}). "
            f"This tool will burn its own on top, so the clip may end up with two "
            f"stacked layers of text. Check the render, and consider "
            f"--no-transcript if the existing captions are good enough."
        )


def _describe_position(top: float, bottom: float) -> str:
    mid = (top + bottom) / 2
    if mid >= 0.78:
        return "bottom of frame"
    if mid >= 0.55:
        return "lower third"
    return "centre of frame"


def find_caption_band(
    profiles: Sequence[Sequence[float]],
    *,
    persistence: float = _PERSISTENCE,
) -> CaptionBand:
    """Pure core: given per-frame edge density per row, find a persistent band.

    `profiles` is frames x rows. Each value is the fraction of pixels in that
    row that are edges, in 0..1. No decoding happens here, which is what makes
    the decision testable against fabricated input.
    """
    frames = [list(p) for p in profiles if len(p) > 0]
    if len(frames) < 2:
        return CaptionBand(False, "not enough sample frames to judge", frames_used=len(frames))

    height = len(frames[0])
    if any(len(f) != height for f in frames):
        return CaptionBand(False, "inconsistent frame heights", frames_used=len(frames))
    if height < 20:
        return CaptionBand(False, "frame too small to judge", frames_used=len(frames))

    # Per row, how often was it edge-dense relative to its OWN frame?
    hits = [0] * height
    for rows in frames:
        ordered = sorted(rows)
        median = ordered[len(ordered) // 2]
        cutoff = max(median * _ROW_MULTIPLIER, _ROW_FLOOR)
        for i, value in enumerate(rows):
            if value >= cutoff:
                hits[i] += 1

    n = len(frames)
    persistent = [h / n >= persistence for h in hits]

    # Close gaps of up to _BRIDGE_ROWS so a caption whose position drifts a
    # little between shots stays one band instead of several thin ones.
    for i, on in enumerate(persistent):
        if not on:
            continue
        limit = min(len(persistent), i + _BRIDGE_ROWS + 2)
        for j in range(i + 2, limit):
            if persistent[j]:
                for k in range(i + 1, j):
                    persistent[k] = True
                break

    # Only look where captions actually sit.
    start_row = int(height * _SEARCH_TOP_FRAC)
    best: Optional[tuple[int, int, float]] = None
    i = start_row
    while i < height:
        if not persistent[i]:
            i += 1
            continue
        j = i
        while j + 1 < height and persistent[j + 1]:
            j += 1
        band_frac = (j - i + 1) / height
        if _MIN_BAND_FRAC <= band_frac <= _MAX_BAND_FRAC:
            strength = sum(hits[i : j + 1]) / (n * (j - i + 1))
            if best is None or strength > best[2]:
                best = (i, j, strength)
        i = j + 1

    if best is None:
        return CaptionBand(
            False,
            f"no persistent text-like band across {n} frames",
            frames_used=n,
        )

    top, bottom, strength = best
    return CaptionBand(
        True,
        f"persistent high-edge band across {int(strength * 100)}% of {n} sampled "
        f"frames, rows {top}-{bottom} of {height}",
        top_frac=top / height,
        bottom_frac=(bottom + 1) / height,
        persistence=strength,
        frames_used=n,
    )


def row_edge_profiles(path: Path, samples: int = _FRAME_SAMPLES) -> list[list[float]]:
    """Decode a few frames and reduce each to a per-row edge density.

    Returns [] when the video cannot be read, so the caller degrades to "no
    evidence" rather than failing a run over an advisory check.
    """
    try:
        import cv2  # type: ignore
        import numpy as np
    except ImportError:
        return []

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return []

    profiles: list[list[float]] = []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            return []
        lo, hi = int(total * 0.05), int(total * 0.95)
        indices = [int(lo + (hi - lo) * i / max(1, samples - 1)) for i in range(samples)]

        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            # Normalise width so thresholds mean the same thing on a 360px
            # phone clip and a 1080p master.
            h, w = grey.shape[:2]
            if w != 320:
                grey = cv2.resize(grey, (320, max(20, int(h * 320 / w))))
            edges = cv2.Canny(grey, 80, 200)
            profiles.append((np.count_nonzero(edges, axis=1) / edges.shape[1]).tolist())
    finally:
        cap.release()

    return profiles


def detect_burned_captions(path: Path, samples: int = _FRAME_SAMPLES) -> CaptionBand:
    """Convenience wrapper: decode, then judge."""
    profiles = row_edge_profiles(path, samples=samples)
    if not profiles:
        return CaptionBand(False, "could not sample frames; not checked")
    return find_caption_band(profiles)
