"""Typed representations of a campaign brief and generated clip candidates."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# --------------------------------------------------------------------------
# Brief primitives
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AspectRatio:
    w: int
    h: int

    @property
    def value(self) -> float:
        return self.w / self.h

    @property
    def is_vertical(self) -> bool:
        return self.h > self.w

    def __str__(self) -> str:
        return f"{self.w}:{self.h}"


VERTICAL_9_16 = AspectRatio(9, 16)


@dataclass(frozen=True)
class DurationRange:
    min_s: float
    max_s: float

    def clamp(self, seconds: float) -> float:
        return max(self.min_s, min(self.max_s, seconds))

    def contains(self, seconds: float) -> bool:
        # Half-second tolerance; frame-accurate enforcement happens at render.
        return self.min_s - 0.5 <= seconds <= self.max_s + 0.5

    @property
    def midpoint(self) -> float:
        return (self.min_s + self.max_s) / 2

    def __str__(self) -> str:
        return f"{self.min_s:g}-{self.max_s:g}s"


@dataclass
class RequiredElements:
    """Everything the brief marks REQUIRED. Violating any of these = rejection."""

    aspect_ratio: AspectRatio
    duration: DurationRange
    # Exact audio file (resolved path) the brief mandates, or None.
    audio_file: Optional[Path] = None
    # True when the brief says to keep the source's own audio.
    use_source_audio: bool = True
    # Verbatim on-screen text/caption wording the brief mandates, or None.
    on_screen_text: Optional[str] = None
    hashtags: list[str] = field(default_factory=list)
    mentions: list[str] = field(default_factory=list)
    # Verbatim FTC/sponsorship disclosure the brief mandates, or None. Lives in
    # the POST CAPTION, not the video, so `compliance.py` cannot check it --
    # `post_caption.verify_caption` is what enforces it. None means the brief
    # named none, which is NOT the same as "none is needed": see
    # `CaptionSpec.payout_without_disclosure`.
    disclosure: Optional[str] = None
    # Any other REQUIRED lines pasted verbatim from the campaign doc.
    other: list[str] = field(default_factory=list)


@dataclass
class CreativeGuidance:
    tone: Optional[str] = None
    moment_type: Optional[str] = None
    cta: Optional[str] = None
    # How the brief wants the post's caption/description written. Flexible
    # guidance, not a REQUIRED element -- the required parts of a caption are
    # the hashtags, mentions and disclosure above.
    caption_guidelines: Optional[str] = None


@dataclass
class StyleReference:
    """The 'Style reference' block that steers pacing and edit feel."""

    reference_posts: Optional[str] = None
    why_it_worked: Optional[str] = None
    editing_patterns: Optional[str] = None

    @property
    def is_filled(self) -> bool:
        return any([self.reference_posts, self.why_it_worked, self.editing_patterns])

    def combined_text(self) -> str:
        return " \n".join(
            t for t in (self.reference_posts, self.why_it_worked, self.editing_patterns) if t
        )


@dataclass
class ChecklistItem:
    text: str
    checked: bool


@dataclass
class Brief:
    """Fully parsed + validated brief.md."""

    campaign_name: str
    campaign_dir: Path
    required: RequiredElements
    source_files: list[Path] = field(default_factory=list)
    source_platform: Optional[str] = None
    target_platforms: list[str] = field(default_factory=list)
    payout: Optional[str] = None
    creative: CreativeGuidance = field(default_factory=CreativeGuidance)
    style: StyleReference = field(default_factory=StyleReference)
    candidate_count: int = 4
    avoid_notes: Optional[str] = None
    quality_checklist: list[ChecklistItem] = field(default_factory=list)
    # Normalized field key -> raw string, for anything we did not model.
    raw_fields: dict[str, str] = field(default_factory=dict)

    @property
    def output_dir(self) -> Path:
        return self.campaign_dir / "output"


# --------------------------------------------------------------------------
# Candidate generation
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def overlap(self, other: "Segment") -> float:
        """Seconds of overlap with another segment (0 if disjoint)."""
        return max(0.0, min(self.end, other.end) - max(self.start, other.start))

    def iou(self, other: "Segment") -> float:
        inter = self.overlap(other)
        if inter <= 0:
            return 0.0
        union = self.duration + other.duration - inter
        return inter / union if union > 0 else 0.0

    def timecode(self) -> str:
        def fmt(t: float) -> str:
            m, s = divmod(max(0.0, t), 60)
            return f"{int(m):02d}:{s:05.2f}"

        return f"{fmt(self.start)} - {fmt(self.end)}"

    def __str__(self) -> str:
        return f"{self.timecode()} ({self.duration:.1f}s)"


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class SignalSet:
    """Everything we measured about one source file."""

    source: Path
    duration: float
    # Timestamps (seconds) of detected shot changes.
    scene_cuts: list[float] = field(default_factory=list)
    # (time, rms) pairs at a fixed hop; rms is linear amplitude 0..1.
    audio_rms: list[tuple[float, float]] = field(default_factory=list)
    audio_hop_s: float = 0.1
    transcript: list[TranscriptSegment] = field(default_factory=list)
    # Which analyses actually ran, for honest reporting.
    available: dict[str, bool] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    @property
    def has_transcript(self) -> bool:
        return bool(self.transcript)

    @property
    def has_audio_energy(self) -> bool:
        return bool(self.audio_rms)


@dataclass
class Candidate:
    """One proposed clip window, before any rendering happens."""

    rank: int
    source: Path
    segment: Segment
    score: float
    # Per-signal contribution, for explaining the ranking.
    signal_scores: dict[str, float] = field(default_factory=dict)
    # Human-readable justifications shown in the report.
    reasons: list[str] = field(default_factory=list)
    # Transcript text falling inside the window, if transcription ran.
    transcript_text: str = ""
    # Populated when the window had to be trimmed to satisfy the brief.
    adjustments: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.segment.duration

    def slug(self) -> str:
        return f"candidate_{self.rank:02d}"

    def to_dict(self) -> dict:
        return {
            "rank": self.rank,
            "source": str(self.source),
            "start": round(self.segment.start, 3),
            "end": round(self.segment.end, 3),
            "duration": round(self.duration, 3),
            "score": round(self.score, 4),
            "signal_scores": {k: round(v, 4) for k, v in self.signal_scores.items()},
            "reasons": self.reasons,
            "adjustments": self.adjustments,
            "transcript_text": self.transcript_text,
        }


def safe_float(value: object, default: float = math.nan) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
