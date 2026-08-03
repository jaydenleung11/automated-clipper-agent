"""Build burned-in caption files (ASS) from transcript segments.

ASS rather than SRT because the brief's style reference often dictates caption
*look* (size, outline, position), and SRT carries no styling — ffmpeg would
apply its own defaults and the result would not match the reference.

Timing note: transcript timestamps are absolute within the source file, so
every cue is shifted by `-clip_start` when written into a clip's caption file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .models import TranscriptSegment

# Reference canvas. Cues are authored against this and ffmpeg scales to the
# real output size, so a style tuned at 1080x1920 looks the same at any size.
_PLAY_X = 1080
_PLAY_Y = 1920


def _ass_time(seconds: float) -> str:
    """ASS uses H:MM:SS.cc (centiseconds, single-digit hours)."""
    seconds = max(0.0, seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    centis = int(round((secs - int(secs)) * 100))
    if centis == 100:  # rounding carried into the next second
        secs += 1
        centis = 0
    return f"{int(hours)}:{int(minutes):02d}:{int(secs):02d}.{centis:02d}"


def _ass_escape(text: str) -> str:
    """Neutralise ASS control characters in caption text.

    Splits on `\\N` first because `wrap_caption` has already inserted those as
    real line breaks. Escaping them along with everything else would turn each
    into a literal backslash on screen -- a bug that only shows up once a
    caption is long enough to wrap.
    """
    out: list[str] = []
    for part in text.split(r"\N"):
        part = part.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
        # Collapse newlines into ASS hard line breaks.
        part = re.sub(r"\s*\n\s*", r"\\N", part.strip())
        out.append(re.sub(r"[ \t]+", " ", part))
    return r"\N".join(out)


# How far past `max_chars_per_line` a line may run before it actually starts
# leaving the safe area. `max_chars_per_line` is a readability target, not the
# frame edge, so a cue that misses it by a little still renders fine and should
# not be truncated. Calibrated against rendered 1080-wide frames at the default
# style: 29 characters sits comfortably inside with margin to spare, 32 reaches
# the frame edge with none. Kept at the measured-good figure rather than the
# widest that technically fits, because platform UI overlays eat the edges.
OVERFLOW_TOLERANCE = 1.15


def wrap_caption(text: str, max_chars_per_line: int = 26, max_lines: int = 2) -> str:
    """Greedy word wrap into at most `max_lines` lines.

    Short lines are what make burned captions readable on a phone; a single
    long line either shrinks to nothing or runs off the safe area.
    """
    words = text.split()
    if not words:
        return ""

    def greedy(width: int) -> list[str]:
        out: list[str] = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if len(candidate) <= width or not current:
                current = candidate
            else:
                out.append(current)
                current = word
        if current:
            out.append(current)
        return out

    hard_max = int(max_chars_per_line * OVERFLOW_TOLERANCE)

    def clamp(chunk: list[str]) -> str:
        # No line may exceed hard_max, whatever path produced it. A single
        # unbreakable token (a URL, a run-on hashtag) is never split by greedy
        # wrapping -- `not current` lets it through at any length -- so without
        # this the guarantee would hold for sentences and quietly fail for one
        # long word.
        return r"\N".join(
            ln if len(ln) <= hard_max else ln[: max(1, hard_max - 1)].rstrip() + "…"
            for ln in chunk
        )

    lines = greedy(max_chars_per_line)
    if len(lines) <= max_lines:
        return clamp(lines)

    # Too many lines. Widen before giving up: `max_chars_per_line` is a
    # readability target, not the hard edge of the frame, so a cue that misses
    # it by a few characters still renders cleanly. Widen only as far as
    # hard_max, which is where text actually starts leaving the safe area.
    for width in range(max_chars_per_line + 1, hard_max + 1):
        widened = greedy(width)
        if len(widened) <= max_lines:
            return clamp(widened)

    # Genuinely too long to fit. Truncate the last line rather than cramming
    # the remainder into it unbounded -- that is what this used to do, and it
    # ran transcript-derived cues off BOTH edges of the frame. Invisible to
    # tests using short custom captions; constant with real speech, where a
    # spoken sentence is routinely 70+ characters. Losing the tail of a cue is
    # recoverable (the full text is in the README and candidates.json); an
    # unreadable burned-in caption is not.
    lines = greedy(hard_max)
    head = lines[: max_lines - 1]
    tail = " ".join(lines[max_lines - 1 :])
    return clamp(head + [tail])


@dataclass
class CaptionStyle:
    """Visual treatment for burned captions."""

    font: str = "Arial"
    font_size: int = 72
    bold: bool = True
    # &HAABBGGRR — ASS colours are BGR with an inverted alpha byte.
    primary_colour: str = "&H00FFFFFF"  # opaque white
    outline_colour: str = "&H00000000"  # opaque black
    back_colour: str = "&H80000000"  # 50% black box (used when border_style=3)
    outline: float = 4.0
    shadow: float = 1.0
    # 2 = bottom-centre, 5 = top-centre, 8 = middle-centre (ASS numpad layout).
    alignment: int = 2
    margin_v: int = 320
    margin_h: int = 60
    border_style: int = 1  # 1 = outline+shadow, 3 = opaque box
    max_chars_per_line: int = 26
    # 3, not 2. Real spoken sentences routinely need a third line at these
    # widths: on the TTS validation pass, 2 of 4 transcript-derived cues had to
    # be truncated with an ellipsis at max_lines=2, and 0 of 4 at 3. Truncating
    # is the last resort (it drops words the speaker said); adding a line is
    # free here, since margin_v leaves room in a 1920-tall frame. Required-text
    # burn-in still wraps at 2 deliberately -- it is short by nature and sits
    # near the top, where a third line would drift into the visual centre.
    max_lines: int = 3

    def to_style_line(self, name: str = "Default") -> str:
        return (
            f"Style: {name},{self.font},{self.font_size},"
            f"{self.primary_colour},{self.primary_colour},"
            f"{self.outline_colour},{self.back_colour},"
            f"{-1 if self.bold else 0},0,0,0,100,100,0,0,"
            f"{self.border_style},{self.outline},{self.shadow},"
            f"{self.alignment},{self.margin_h},{self.margin_h},{self.margin_v},1"
        )


# Preset treatments keyed to the phrasing that shows up in style references.
PRESETS: dict[str, CaptionStyle] = {
    "default": CaptionStyle(),
    "bold_punch": CaptionStyle(
        font_size=84, outline=6.0, margin_v=360, max_chars_per_line=22
    ),
    "boxed": CaptionStyle(border_style=3, outline=0.0, shadow=0.0, font_size=64),
    "minimal": CaptionStyle(font_size=56, outline=2.5, bold=False, margin_v=240),
    "top": CaptionStyle(alignment=8, margin_v=260),
}


def style_for_profile(profile_matched: Sequence[str]) -> CaptionStyle:
    """Pick a caption preset from the style-reference phrases that matched."""
    joined = " ".join(profile_matched).lower()
    if "fast cuts" in joined or "quotable" in joined:
        return PRESETS["bold_punch"]
    if "emotional" in joined:
        return PRESETS["minimal"]
    return PRESETS["default"]


@dataclass
class Cue:
    start: float
    end: float
    text: str
    style: str = "Default"


def cues_from_transcript(
    transcript: Iterable[TranscriptSegment],
    clip_start: float,
    clip_end: float,
    style: CaptionStyle,
) -> list[Cue]:
    """Clip-relative cues for the transcript segments inside the window.

    Segments that straddle a boundary are trimmed to the window rather than
    dropped, so speech at the very start or end still gets a caption.
    """
    cues: list[Cue] = []
    for seg in transcript:
        if seg.end <= clip_start or seg.start >= clip_end:
            continue
        start = max(seg.start, clip_start) - clip_start
        end = min(seg.end, clip_end) - clip_start
        if end - start < 0.08:  # too brief to read; would flicker
            continue
        text = wrap_caption(seg.text, style.max_chars_per_line, style.max_lines)
        if not text:
            continue
        cues.append(Cue(start=start, end=end, text=text))

    # Prevent overlap: a cue must not outlive the next cue's start.
    cues.sort(key=lambda c: c.start)
    for a, b in zip(cues, cues[1:]):
        if a.end > b.start:
            a.end = max(a.start + 0.08, b.start - 0.01)
    return cues


def build_ass(
    cues: Sequence[Cue],
    style: CaptionStyle,
    *,
    required_text: Optional[str] = None,
    required_text_duration: float = 3.0,
    play_x: int = _PLAY_X,
    play_y: int = _PLAY_Y,
) -> str:
    """Render a complete ASS document.

    `required_text` is the brief's mandated on-screen text. It gets its own
    style and sits at the top so it cannot be confused with, or hidden behind,
    the speech captions.
    """
    required_style = CaptionStyle(
        font=style.font,
        font_size=int(style.font_size * 1.05),
        bold=True,
        outline=style.outline + 1.0,
        alignment=8,
        margin_v=200,
        margin_h=style.margin_h,
    )

    lines: list[str] = [
        "[Script Info]",
        "; Generated by clipper.py -- do not edit by hand",
        "ScriptType: v4.00+",
        f"PlayResX: {play_x}",
        f"PlayResY: {play_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        style.to_style_line("Default"),
        required_style.to_style_line("Required"),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    if required_text:
        text = wrap_caption(required_text, required_style.max_chars_per_line, 2)
        lines.append(
            f"Dialogue: 1,{_ass_time(0.0)},{_ass_time(required_text_duration)},"
            f"Required,,0,0,0,,{_ass_escape(text)}"
        )

    for cue in cues:
        lines.append(
            f"Dialogue: 0,{_ass_time(cue.start)},{_ass_time(cue.end)},"
            f"{cue.style},,0,0,0,,{_ass_escape(cue.text)}"
        )

    return "\n".join(lines) + "\n"


def write_ass(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # ffmpeg's libass reader is happiest with UTF-8 and no BOM.
    path.write_text(content, encoding="utf-8")
    return path
