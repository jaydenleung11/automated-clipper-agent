"""Turn the brief's free-text 'Style reference' notes into scoring weights.

This is deliberately a transparent keyword model rather than anything clever.
Every knob it sets is reported back in the run output, so when a candidate
looks wrong you can see which phrase in the brief caused it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .models import Brief, DurationRange


@dataclass
class StyleProfile:
    """Weights derived from the style notes, used by the candidate scorer."""

    # Where in [min, max] duration to aim. 0.0 = min, 1.0 = max.
    duration_bias: float = 0.45
    # Multipliers on each signal's contribution.
    weight_audio_energy: float = 1.0
    weight_speech: float = 1.0
    weight_scene_density: float = 1.0
    # How hard to insist a candidate opens on a strong beat.
    hook_weight: float = 1.0
    # Penalty multiplier for cutting mid-sentence.
    sentence_boundary_weight: float = 1.0
    # Flags consumed by the (later) render stage.
    wants_burned_subtitles: bool = False
    wants_zoom_punch: bool = False
    wants_fast_cuts: bool = False
    # True only when the brief asks for a visual *treatment* (look/grade/medium),
    # not merely a pacing pattern. This is the gate for offering a Higgsfield
    # restyle -- fast cuts and subtitle burns are ffmpeg's job, not a restyle.
    wants_visual_restyle: bool = False
    restyle_cues: list[str] = field(default_factory=list)
    # Human-readable trace of which phrases matched.
    matched: list[str] = field(default_factory=list)

    def describe(self) -> list[str]:
        lines = [
            f"duration bias: {self.duration_bias:.2f} "
            f"(0=shortest allowed, 1=longest allowed)",
            f"signal weights: audio={self.weight_audio_energy:.2f} "
            f"speech={self.weight_speech:.2f} scenes={self.weight_scene_density:.2f}",
            f"hook weight: {self.hook_weight:.2f}",
        ]
        flags = []
        if self.wants_fast_cuts:
            flags.append("fast-cuts")
        if self.wants_burned_subtitles:
            flags.append("burn-subtitles")
        if self.wants_zoom_punch:
            flags.append("zoom-punch")
        if flags:
            lines.append("render hints: " + ", ".join(flags))
        if self.wants_visual_restyle:
            lines.append("visual restyle requested: " + ", ".join(self.restyle_cues))
        else:
            lines.append("visual restyle requested: no (pacing only -- ffmpeg handles this)")
        if self.matched:
            lines.append("matched phrases: " + "; ".join(self.matched))
        else:
            lines.append("matched phrases: none (neutral profile)")
        return lines

    def target_duration(self, duration: DurationRange) -> float:
        span = duration.max_s - duration.min_s
        return duration.min_s + span * self.duration_bias


# phrase -> (attribute adjustments, label)
_RULES: list[tuple[str, dict, str]] = [
    (
        r"fast cut|quick cut|rapid cut|snappy|high energy|hype|frenetic|punchy edit",
        {"duration_bias": -0.18, "weight_scene_density": +0.5, "wants_fast_cuts": True},
        "fast cuts",
    ),
    (
        r"jump cut",
        {"weight_scene_density": +0.3, "wants_fast_cuts": True},
        "jump cuts",
    ),
    (
        r"zoom.?punch|punch.?in|zoom on",
        {"wants_zoom_punch": True, "weight_audio_energy": +0.25},
        "zoom punches",
    ),
    (
        r"subtitle|caption burn|burn.?in|every line|word.?by.?word|karaoke",
        {"wants_burned_subtitles": True, "weight_speech": +0.4},
        "burned subtitles",
    ),
    (
        r"hook|first 3 seconds|first three seconds|opens? with|cold open|scroll.?stop",
        {"hook_weight": +0.6},
        "strong hook required",
    ),
    (
        r"story|payoff|narrative|build.?up|slow burn|arc|context",
        {"duration_bias": +0.25, "sentence_boundary_weight": +0.4, "weight_speech": +0.3},
        "story/payoff pacing",
    ),
    (
        r"one.?liner|punchline|quotable|soundbite|banger|zinger",
        {"duration_bias": -0.12, "weight_speech": +0.5},
        "quotable one-liners",
    ),
    (
        r"reaction|laugh|funny|comedic|joke",
        {"weight_audio_energy": +0.35},
        "reaction/laughter moments",
    ),
    (
        r"emotional|heartfelt|vulnerable|sincere|calm",
        {"duration_bias": +0.15, "weight_audio_energy": -0.25, "weight_speech": +0.2},
        "emotional pacing",
    ),
    (
        r"talking head|interview|podcast|monologue",
        {"weight_speech": +0.4, "weight_scene_density": -0.35},
        "talking-head source",
    ),
    (
        r"b.?roll|montage|visual|cinematic|aesthetic",
        {"weight_scene_density": +0.4, "weight_speech": -0.2},
        "visual/montage led",
    ),
]

# Cues that describe a visual TREATMENT -- a different look, medium, grade or
# render. These are the only things that justify a Higgsfield restyle pass.
#
# Deliberately excludes pacing/structure language ("fast cuts", "jump cuts",
# "zoom punch", "subtitle burns"): those are edit rhythm, which the ffmpeg
# pipeline already handles exactly and which a restyle would only put at risk.
_RESTYLE_CUES: list[tuple[str, str]] = [
    (r"anime|manga|studio ghibli", "anime look"),
    (r"cartoon|comic book|comic.?strip|illustrated|hand.?drawn", "illustrated/comic look"),
    (r"claymation|stop.?motion|puppet|papercraft", "stop-motion/claymation look"),
    (r"3d render|cgi|unreal engine|pixar|blender render", "3D render look"),
    (r"vhs|retro|vintage film|super ?8|8mm|film grain|grainy", "retro/film-grain treatment"),
    (r"vaporwave|synthwave|neon|cyberpunk|glitch|datamosh", "neon/glitch treatment"),
    (r"black and white|monochrome|greyscale|grayscale|sepia", "monochrome treatment"),
    (r"colou?r grade|colou?r grading|teal and orange|cinematic grade|lut\b", "colour grade"),
    (r"oil painting|watercolou?r|sketch|pencil|charcoal", "painterly treatment"),
    (r"restyle|re.?style|style transfer|visual treatment|filter over", "explicit restyle request"),
    (r"dreamy|surreal|ethereal|hazy|psychedelic", "surreal/dreamlike treatment"),
]

_CLAMPS = {
    "duration_bias": (0.05, 0.95),
    "weight_audio_energy": (0.15, 2.5),
    "weight_speech": (0.15, 2.5),
    "weight_scene_density": (0.15, 2.5),
    "hook_weight": (0.2, 2.5),
    "sentence_boundary_weight": (0.2, 2.5),
}


def build_style_profile(brief: Brief) -> StyleProfile:
    """Derive a profile from the style reference plus creative guidance."""
    profile = StyleProfile()

    text_parts = [brief.style.combined_text()]
    if brief.creative.tone:
        text_parts.append(brief.creative.tone)
    if brief.creative.moment_type:
        text_parts.append(brief.creative.moment_type)
    text = " \n".join(p for p in text_parts if p).lower()

    if not text.strip():
        return profile

    for pattern, adjustments, label in _RULES:
        if not re.search(pattern, text):
            continue
        profile.matched.append(label)
        for attr, delta in adjustments.items():
            if isinstance(delta, bool):
                setattr(profile, attr, delta)
            else:
                setattr(profile, attr, getattr(profile, attr) + delta)

    for attr, (lo, hi) in _CLAMPS.items():
        setattr(profile, attr, max(lo, min(hi, getattr(profile, attr))))

    # Visual-restyle detection is intentionally separate from the pacing rules
    # above: a brief can ask for very aggressive pacing without ever asking for
    # a different *look*, and only the latter warrants a restyle pass.
    for pattern, label in _RESTYLE_CUES:
        match = re.search(pattern, text)
        if match:
            profile.wants_visual_restyle = True
            if label not in profile.restyle_cues:
                profile.restyle_cues.append(label)

    return profile


# Words that describe *how* the author is referring to a topic rather than
# naming it. "the divorce story" is about divorce, not about the word "story".
_AVOID_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "for", "with",
    "any", "all", "some", "that", "this", "those", "these", "his", "her",
    "their", "our", "my", "about", "when", "where", "anything", "stuff",
}
_AVOID_META_WORDS = {
    "story", "stories", "moment", "moments", "bit", "bits", "part", "parts",
    "section", "sections", "mention", "mentions", "mentioning", "reference",
    "references", "talk", "talking", "tangent", "tangents", "thing", "things",
    "clip", "clips", "segment", "segments", "topic", "topics", "content",
    "sensitive", "offbrand", "off", "brand", "avoid",
}


@dataclass
class AvoidTerm:
    """One 'do not clip this' instruction from the brief."""

    raw: str
    keywords: list[str]

    def __str__(self) -> str:
        return self.raw


def parse_avoid_terms(avoid_notes: Optional[str]) -> list[AvoidTerm]:
    """Turn the 'Anything to avoid clipping' note into matchable terms.

    Each comma/semicolon-separated phrase becomes an `AvoidTerm` carrying its
    content words. Matching on content words rather than the literal phrase is
    what lets "the divorce story" exclude a clip that says "I went through a
    divorce" -- the author is naming a topic, not quoting the footage.
    """
    if not avoid_notes:
        return []

    terms: list[AvoidTerm] = []
    for part in re.split(r"[,;\n]| and ", avoid_notes):
        phrase = part.strip().strip(".-* ").lower()
        if len(phrase) <= 2:
            continue
        words = re.findall(r"[a-z0-9']+", phrase)
        keywords = [
            w
            for w in words
            if len(w) > 3 and w not in _AVOID_STOPWORDS and w not in _AVOID_META_WORDS
        ]
        # If the phrase was nothing but meta words, fall back to the phrase
        # itself so the instruction is not silently dropped.
        terms.append(AvoidTerm(raw=phrase, keywords=keywords or [phrase]))
    return terms
