"""Turn raw signals into ranked clip candidates that satisfy the brief.

Approach
--------
1. Build a per-timestep "interest" curve by blending audio energy, speech
   punchiness and shot-change density, weighted by the style profile.
2. Propose window start points from real structural boundaries (shot changes,
   speech-segment starts) rather than a blind grid, so cuts land on beats.
3. Score each window: mean interest, plus a hook bonus for opening strong,
   minus penalties for cutting mid-sentence or landing on dead air.
4. Suppress overlapping windows and return the top N.

Every candidate carries a `reasons` list explaining its score, because a
ranking you cannot interrogate is not much use when picking what to post.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Optional, Sequence

from .models import Brief, Candidate, DurationRange, Segment, SignalSet, TranscriptSegment
from .style import AvoidTerm, StyleProfile, parse_avoid_terms

# Tuning constants
_HOOK_WINDOW_S = 3.0  # how much of the opening counts as "the hook"
_SNAP_TOLERANCE_S = 1.2  # how far we will move a cut to land on a boundary
_NMS_IOU_THRESHOLD = 0.28  # max overlap between two accepted candidates
_MIN_GAP_S = 1.0  # minimum dead space between accepted candidates
_GRID_STEP_S = 1.5  # fallback start-point spacing when structure is sparse
# Floor added to every window's interest. Without it, a source with no usable
# signals scores 0 everywhere, penalties push every window negative, and the
# generator returns nothing instead of degrading to evenly spaced windows.
_BASELINE_INTEREST = 0.15

_FILLER_RE = re.compile(r"\b(um+|uh+|erm|you know|i mean|sort of|kind of|like)\b", re.I)
_EMPHASIS_RE = re.compile(
    r"\b(never|always|nobody|everyone|everybody|literally|actually|insane|crazy|"
    r"wild|best|worst|biggest|first|only|secret|truth|mistake|wrong|right|"
    r"stop|must|need to|have to)\b",
    re.I,
)
_LAUGH_RE = re.compile(r"\[?\b(laugh(s|ter|ing)?|haha+|lol)\b\]?", re.I)
_NUMBER_RE = re.compile(r"[$€£]?\d[\d,.]*\s*(k|m|%|dollars|percent|x)?", re.I)


# --------------------------------------------------------------------------
# Text scoring
# --------------------------------------------------------------------------


def score_transcript_text(text: str) -> tuple[float, list[str]]:
    """Heuristic 'is this a quotable moment' score in roughly 0..1."""
    reasons: list[str] = []
    stripped = text.strip()
    if not stripped:
        return 0.0, reasons

    words = stripped.split()
    n = len(words)
    score = 0.3

    if 4 <= n <= 18:
        score += 0.15
        reasons.append("tight phrasing")
    elif n < 3:
        score -= 0.15
    elif n > 40:
        score -= 0.10

    if stripped.endswith("?"):
        score += 0.15
        reasons.append("ends on a question")
    elif stripped.endswith("!"):
        score += 0.12
        reasons.append("emphatic delivery")

    if _LAUGH_RE.search(stripped):
        score += 0.18
        reasons.append("laughter")

    emphasis_hits = len(_EMPHASIS_RE.findall(stripped))
    if emphasis_hits:
        score += min(0.20, 0.07 * emphasis_hits)
        reasons.append("emphatic/absolute language")

    if _NUMBER_RE.search(stripped):
        score += 0.08
        reasons.append("concrete number")

    filler_hits = len(_FILLER_RE.findall(stripped))
    if filler_hits:
        penalty = min(0.22, 0.06 * filler_hits)
        score -= penalty
        if filler_hits >= 2:
            reasons.append("filler-heavy")

    return max(0.0, min(1.0, score)), reasons


# --------------------------------------------------------------------------
# Interest curve
# --------------------------------------------------------------------------


class InterestCurve:
    """Blended per-timestep interest over one source file."""

    def __init__(self, duration: float, hop: float) -> None:
        self.hop = hop
        self.n = max(1, int(math.ceil(duration / hop)))
        self.duration = duration
        self.audio = [0.0] * self.n
        self.speech = [0.0] * self.n
        self.scenes = [0.0] * self.n

    def index(self, t: float) -> int:
        return max(0, min(self.n - 1, int(t / self.hop)))

    def _mean(self, values: Sequence[float], start: float, end: float) -> float:
        i, j = self.index(start), self.index(end)
        if j <= i:
            return values[i]
        window = values[i:j]
        return sum(window) / len(window) if window else 0.0

    def blended_mean(self, start: float, end: float, profile: StyleProfile) -> dict[str, float]:
        return {
            "audio_energy": self._mean(self.audio, start, end) * profile.weight_audio_energy,
            "speech": self._mean(self.speech, start, end) * profile.weight_speech,
            "scene_density": self._mean(self.scenes, start, end) * profile.weight_scene_density,
        }


def _normalize(values: list[float]) -> list[float]:
    """Scale to 0..1 using percentile bounds, so one spike cannot flatten all."""
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return values
    ordered = sorted(finite)
    lo = ordered[int(0.05 * (len(ordered) - 1))]
    hi = ordered[int(0.95 * (len(ordered) - 1))]
    if hi - lo < 1e-9:
        return [0.0] * len(values)
    return [max(0.0, min(1.0, (v - lo) / (hi - lo))) for v in values]


def build_interest_curve(signals: SignalSet, hop: float = 0.10) -> InterestCurve:
    curve = InterestCurve(signals.duration, hop)

    # Audio energy -> normalised loudness.
    if signals.audio_rms:
        raw = [0.0] * curve.n
        for t, rms in signals.audio_rms:
            raw[curve.index(t)] = max(raw[curve.index(t)], rms)
        # Forward-fill gaps left by differing hop sizes.
        last = 0.0
        for i, v in enumerate(raw):
            if v > 0:
                last = v
            else:
                raw[i] = last
        curve.audio = _normalize(raw)

    # Speech punchiness -> constant over each transcript segment.
    for seg in signals.transcript:
        score, _ = score_transcript_text(seg.text)
        i, j = curve.index(seg.start), curve.index(seg.end)
        for k in range(i, max(i + 1, j)):
            curve.speech[k] = max(curve.speech[k], score)

    # Shot-change density -> cuts per 5s window.
    if signals.scene_cuts:
        raw = [0.0] * curve.n
        half = 2.5
        for cut in signals.scene_cuts:
            i, j = curve.index(cut - half), curve.index(cut + half)
            for k in range(i, max(i + 1, j)):
                raw[k] += 1.0
        curve.scenes = _normalize(raw)

    return curve


# --------------------------------------------------------------------------
# Boundary handling
# --------------------------------------------------------------------------


def _speech_gaps(transcript: list[TranscriptSegment], duration: float) -> list[float]:
    """Midpoints of silences between speech -- natural places to cut."""
    if not transcript:
        return []
    gaps: list[float] = []
    ordered = sorted(transcript, key=lambda s: s.start)
    if ordered[0].start > 0.4:
        gaps.append(max(0.0, ordered[0].start - 0.15))
    for a, b in zip(ordered, ordered[1:]):
        if b.start - a.end > 0.25:
            gaps.append((a.end + b.start) / 2)
    if duration - ordered[-1].end > 0.4:
        gaps.append(min(duration, ordered[-1].end + 0.15))
    return gaps


def _snap(t: float, boundaries: Sequence[float], tolerance: float) -> tuple[float, bool]:
    """Move `t` to the nearest boundary within tolerance."""
    if not boundaries:
        return t, False
    nearest = min(boundaries, key=lambda b: abs(b - t))
    if abs(nearest - t) <= tolerance:
        return nearest, True
    return t, False


def _splits_sentence(t: float, transcript: list[TranscriptSegment]) -> bool:
    """True when `t` falls strictly inside a spoken segment."""
    for seg in transcript:
        if seg.start + 0.2 < t < seg.end - 0.2:
            return True
    return False


# --------------------------------------------------------------------------
# Candidate generation
# --------------------------------------------------------------------------


def _start_points(signals: SignalSet, duration: DurationRange) -> list[float]:
    """Structural start points, backfilled with a coarse grid."""
    points: set[float] = {0.0}
    for cut in signals.scene_cuts:
        points.add(round(cut, 2))
    for seg in signals.transcript:
        points.add(round(max(0.0, seg.start - 0.25), 2))

    latest_start = max(0.0, signals.duration - duration.min_s)
    t = 0.0
    while t <= latest_start:
        points.add(round(t, 2))
        t += _GRID_STEP_S

    return sorted(p for p in points if 0 <= p <= latest_start)


def _transcript_in(
    transcript: list[TranscriptSegment], start: float, end: float
) -> list[TranscriptSegment]:
    return [s for s in transcript if s.end > start and s.start < end]


def _matches_avoid(text: str, avoid_terms: Sequence["AvoidTerm"]) -> Optional[str]:
    """Return the raw avoid phrase whose topic appears in `text`, if any.

    Matches on word boundaries so 'divorce' does not fire on 'divorced-ish'
    substrings of unrelated words, and tolerates a trailing plural 's'.
    """
    lowered = text.lower()
    for term in avoid_terms:
        for keyword in term.keywords:
            if re.search(rf"\b{re.escape(keyword)}s?\b", lowered):
                return term.raw
    return None


def generate_candidates(
    brief: Brief,
    signals: SignalSet,
    profile: StyleProfile,
    *,
    limit: Optional[int] = None,
) -> tuple[list[Candidate], list[str]]:
    """Rank clip windows for one source file.

    Returns `(candidates, notes)`; notes explain anything the caller should
    know about how the ranking was produced.
    """
    notes: list[str] = []
    limit = limit or brief.candidate_count
    duration = brief.required.duration

    if signals.duration < duration.min_s:
        notes.append(
            f"source is {signals.duration:.1f}s but the brief requires at least "
            f"{duration.min_s:g}s -- no candidate can satisfy it"
        )
        return [], notes

    degraded = not any(signals.available.values())
    if degraded:
        notes.append(
            "no analysis signals were available (no scenes, audio energy or "
            "transcript); falling back to evenly spaced windows -- these are "
            "positions, not highlights, so review them yourself"
        )

    curve = build_interest_curve(signals)
    avoid_terms = parse_avoid_terms(brief.avoid_notes)
    gaps = _speech_gaps(signals.transcript, signals.duration)
    cut_boundaries = sorted(set(signals.scene_cuts) | set(gaps))

    target = profile.target_duration(duration)
    trial_durations = sorted(
        {
            round(max(duration.min_s, min(duration.max_s, d)), 2)
            for d in (duration.min_s, target, (target + duration.max_s) / 2, duration.max_s)
        }
    )

    scored: list[Candidate] = []
    excluded: dict[str, int] = {}
    for start in _start_points(signals, duration):
        for want in trial_durations:
            end = start + want
            if end > signals.duration:
                continue

            snapped_start, start_snapped = _snap(start, cut_boundaries, _SNAP_TOLERANCE_S)
            snapped_end, end_snapped = _snap(end, cut_boundaries, _SNAP_TOLERANCE_S)
            if snapped_end - snapped_start < duration.min_s:
                snapped_start, snapped_end = start, end
                start_snapped = end_snapped = False
            if snapped_end > signals.duration or snapped_start < 0:
                continue

            actual = snapped_end - snapped_start
            if not duration.contains(actual):
                continue

            parts = curve.blended_mean(snapped_start, snapped_end, profile)
            base = sum(parts.values()) / max(1, len(parts)) + _BASELINE_INTEREST

            hook_parts = curve.blended_mean(
                snapped_start, min(snapped_start + _HOOK_WINDOW_S, snapped_end), profile
            )
            hook = sum(hook_parts.values()) / max(1, len(hook_parts))
            hook_bonus = 0.35 * profile.hook_weight * hook

            reasons: list[str] = []
            penalty = 0.0

            if degraded:
                reasons.append("evenly spaced fallback (no signals available)")

            if _splits_sentence(snapped_start, signals.transcript):
                penalty += 0.18 * profile.sentence_boundary_weight
                reasons.append("starts mid-sentence")
            if _splits_sentence(snapped_end, signals.transcript):
                penalty += 0.22 * profile.sentence_boundary_weight
                reasons.append("ends mid-sentence")
            if start_snapped or end_snapped:
                reasons.append("cuts snapped to shot/speech boundaries")

            # Prefer durations near the style-implied target.
            span = max(1e-6, duration.max_s - duration.min_s)
            drift = abs(actual - target) / span
            penalty += 0.10 * drift

            segment_texts = _transcript_in(signals.transcript, snapped_start, snapped_end)
            text = " ".join(s.text for s in segment_texts).strip()

            if avoid_terms and text:
                hit = _matches_avoid(text, avoid_terms)
                if hit:
                    # Excluded by the brief's "avoid" note.
                    excluded[hit] = excluded.get(hit, 0) + 1
                    continue

            if segment_texts:
                best = max(
                    (score_transcript_text(s.text) for s in segment_texts),
                    key=lambda r: r[0],
                )
                if best[1]:
                    reasons.extend(best[1][:2])

            score = base + hook_bonus - penalty
            if score <= 0:
                continue

            scored.append(
                Candidate(
                    rank=0,
                    source=signals.source,
                    segment=Segment(round(snapped_start, 3), round(snapped_end, 3)),
                    score=score,
                    signal_scores={
                        **{k: round(v, 4) for k, v in parts.items()},
                        "hook_bonus": round(hook_bonus, 4),
                        "penalty": round(penalty, 4),
                    },
                    reasons=reasons,
                    transcript_text=text,
                )
            )

    for phrase, count in sorted(excluded.items()):
        notes.append(f"excluded {count} window(s) matching the avoid note '{phrase}'")

    if not scored:
        reason = (
            f"no window satisfied the brief's {duration} duration requirement "
            f"within a {signals.duration:.1f}s source"
        )
        if excluded:
            reason += " (every remaining window was removed by the avoid notes)"
        notes.append(reason)
        return [], notes

    # Non-maximum suppression: keep the best, drop anything overlapping it.
    scored.sort(key=lambda c: c.score, reverse=True)
    accepted: list[Candidate] = []
    for cand in scored:
        clash = False
        for kept in accepted:
            if cand.segment.iou(kept.segment) > _NMS_IOU_THRESHOLD:
                clash = True
                break
            if cand.segment.overlap(kept.segment) > 0:
                clash = True
                break
            gap = min(
                abs(cand.segment.start - kept.segment.end),
                abs(kept.segment.start - cand.segment.end),
            )
            if gap < _MIN_GAP_S:
                clash = True
                break
        if not clash:
            accepted.append(cand)
        if len(accepted) >= limit:
            break

    if len(accepted) < limit:
        notes.append(
            f"only {len(accepted)} non-overlapping candidate(s) found "
            f"(requested {limit}); the source may be too short or too uniform"
        )

    # Present in timeline order but keep score-based rank numbering.
    #
    # Order matters here and used to be wrong: numbering ran AFTER the timeline
    # sort, so `rank` — and therefore `candidate_NN` and the clip filename —
    # encoded position in the source, not quality, contradicting the line above.
    # It went unnoticed because the two orders often coincide: a source whose
    # best moment happens to come first looks identical either way. On a real
    # 47s clip they diverged, and candidate_01.mp4 was the WEAKER of two while
    # the dashboard's compare view (which sorts by score) put the other first.
    # The CLI and the UI disagreed about which clip was the pick.
    #
    # `accepted` is still in score-descending order at this point, so number it
    # first, then re-sort for presentation.
    for i, cand in enumerate(accepted, start=1):
        cand.rank = i
    accepted.sort(key=lambda c: c.segment.start)

    return accepted, notes


def generate_for_brief(
    brief: Brief,
    signal_sets: Sequence[SignalSet],
    profile: StyleProfile,
) -> tuple[list[Candidate], list[str]]:
    """Generate across every source file, then merge and re-rank globally."""
    notes: list[str] = []
    pool: list[Candidate] = []

    for signals in signal_sets:
        cands, source_notes = generate_candidates(
            brief, signals, profile, limit=brief.candidate_count
        )
        for note in source_notes:
            notes.append(f"[{Path(signals.source).name}] {note}")
        pool.extend(cands)

    if not pool:
        return [], notes

    pool.sort(key=lambda c: c.score, reverse=True)
    selected = pool[: brief.candidate_count]
    # Number by SCORE, then re-sort for presentation -- same ordering trap as in
    # generate_candidates, and this is the copy that actually reaches the CLI.
    # `rank` drives slug() and therefore candidate_NN.mp4, so numbering after the
    # (source, start) sort made the filename encode position in the footage
    # rather than quality: on a real 47s clip, candidate_01.mp4 was the weaker of
    # two while the dashboard's compare view put the other first.
    for i, cand in enumerate(selected, start=1):
        cand.rank = i
    selected.sort(key=lambda c: (str(c.source), c.segment.start))

    return selected, notes
