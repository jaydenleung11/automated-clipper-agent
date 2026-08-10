"""Final clip rendering: aspect crop, burned captions, required audio.

This is the stage that must be byte-accurate against the brief. Everything a
campaign can be rejected for -- exact duration, exact aspect ratio, exact
audio track, mandated on-screen text -- is decided here, by ffmpeg, and is
verified afterwards by re-probing the output rather than assumed.

The filter graph is assembled as a list of stages so the exact command can be
recorded in the per-clip README. When a cut looks wrong, you can read what
produced it.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence

from .clip_state import ImageOverlay
from .captions import (
    CaptionStyle,
    build_ass,
    cues_from_transcript,
    style_for_profile,
    write_ass,
)
from .errors import MediaError
from .media import MediaInfo, probe, require_ffmpeg, run, run_with_progress
from .models import AspectRatio, Brief, Candidate, SignalSet
from .style import StyleProfile

# Encoding defaults. CRF 19 + veryfast is a good quality/time trade for
# short-form; the platforms re-encode anyway, so pushing past this mostly
# costs upload time rather than buying visible quality.
_CRF = 19
_PRESET = "veryfast"
_AUDIO_BITRATE = "192k"
_BASE_SHORT_EDGE = 1080


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def _even(n: int) -> int:
    """H.264 with yuv420p needs even dimensions."""
    return n if n % 2 == 0 else n + 1


def target_dimensions(aspect: AspectRatio, short_edge: int = _BASE_SHORT_EDGE) -> tuple[int, int]:
    """Output pixel size for an aspect ratio, sized from its shorter edge.

    9:16 -> 1080x1920, 1:1 -> 1080x1080, 16:9 -> 1920x1080.
    """
    if aspect.w <= aspect.h:
        width = short_edge
        height = int(round(short_edge * aspect.h / aspect.w))
    else:
        height = short_edge
        width = int(round(short_edge * aspect.w / aspect.h))
    return _even(width), _even(height)


def build_video_filter(
    width: int,
    height: int,
    *,
    mode: str = "crop",
    subtitle_file: Optional[str] = None,
) -> str:
    """Filter chain that reframes to the target size and burns captions.

    `crop` fills the frame and loses the edges (the short-form default).
    `pad` fits the whole frame over a blurred enlargement of itself, which
    keeps every pixel of the source at the cost of letterboxing.
    """
    if mode == "pad":
        chain = (
            f"split[bg][fg];"
            f"[bg]scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},gblur=sigma=24[bgb];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2"
        )
    else:
        chain = (
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}"
        )

    chain += ",setsar=1"
    if subtitle_file:
        # Bare filename; ffmpeg is invoked with cwd set to the file's folder.
        chain += f",subtitles={subtitle_file}"
    return chain


def build_overlay_complex(
    base_chain: str,
    overlays: Sequence["ImageOverlay"],
    width: int,
    height: int,
    *,
    first_input: int = 1,
) -> str:
    """A `-filter_complex` graph that paints images over the reframed video.

    Returns a graph whose final output is labelled `[vout]`. `first_input` is
    the ffmpeg input index of the FIRST overlay image, because the caller
    controls input order and a wrong index silently overlays the wrong stream
    -- or the audio.

    Three things here are deliberate:

    * `scale=W:-1` derives the height from the image's own aspect ratio. The
      user sets a width and nothing else, so a logo cannot be stretched. `-1`
      can land on an odd number, which some encoders reject, so it is `-2`
      (nearest even) rather than `-1`.
    * `format=rgba` before `colorchannelmixer` because opacity on an image
      with no alpha channel is otherwise a no-op that fails silently.
    * geometry is computed from `width`/`height` HERE, in Python, rather than
      with ffmpeg's `W`/`w` expressions. The fractions are relative to the
      OUTPUT frame, and inside the graph `W` is whatever the previous filter
      produced -- close enough to look right in testing and wrong the moment
      a pad-mode letterbox changes it.
    """
    parts = [f"[0:v]{base_chain}[base]"]
    current = "base"

    for index, raw in enumerate(overlays):
        overlay = raw.normalised()
        target_w = max(2, int(round(overlay.width * width)))
        x_px = int(round(overlay.x * width))
        y_px = int(round(overlay.y * height))
        source = f"{first_input + index}:v"
        label = f"ov{index}"

        scaled = f"[{source}]scale={target_w}:-2,format=rgba"
        if overlay.opacity < 1.0:
            scaled += f",colorchannelmixer=aa={overlay.opacity:.3f}"
        parts.append(f"{scaled}[{label}]")

        # eof_action=repeat holds a still image for the whole clip instead of
        # letting it vanish after its single frame. It is ffmpeg's default,
        # but stated explicitly: this is the difference between a logo that is
        # there and one that flashes for 1/30th of a second.
        expr = f"overlay={x_px}:{y_px}:eof_action=repeat"
        window = _overlay_enable(overlay)
        if window:
            expr += f":enable='{window}'"
        nxt = f"base{index + 1}"
        parts.append(f"[{current}][{label}]{expr}[{nxt}]")
        current = nxt

    parts.append(f"[{current}]null[vout]")
    return ";".join(parts)


def _resolve_overlay_image(
    overlay: "ImageOverlay", brief: Brief, warnings: list[str]
) -> Optional[Path]:
    """Resolve an overlay's filename against the campaign folder.

    Same rule as `brief._resolve_sources`: it must live INSIDE the campaign
    folder. The name reaches here from a JSON file the user can hand-edit, so
    `../../` and absolute paths are refused rather than trusted -- otherwise
    the render command is an arbitrary-file-read primitive pointed at whatever
    the string says.

    A missing image WARNS and is skipped rather than failing the render: the
    rest of the clip is still worth having, and a render that dies because a
    logo was renamed is a worse outcome than one that arrives without it and
    says so.
    """
    name = (overlay.image or "").strip()
    if not name:
        return None
    root = brief.campaign_dir.resolve()
    path = (root / name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        warnings.append(
            f"overlay image {name!r} resolves outside the campaign folder and "
            f"was skipped"
        )
        return None
    if not path.is_file():
        warnings.append(f"overlay image {name!r} is not in the campaign folder; skipped")
        return None
    return path


def _overlay_enable(overlay: "ImageOverlay") -> str:
    """The `enable=` expression for a timed overlay, or '' for always-on."""
    start, end = overlay.start_s, overlay.end_s
    if start is None and end is None:
        return ""
    if start is not None and end is not None:
        return f"between(t,{start:.3f},{end:.3f})"
    if start is not None:
        return f"gte(t,{start:.3f})"
    return f"lte(t,{end:.3f})"


# --------------------------------------------------------------------------
# Render
# --------------------------------------------------------------------------


@dataclass
class RenderResult:
    candidate_rank: int
    output: Path
    info: MediaInfo
    command: list[str] = field(default_factory=list)
    captions_burned: bool = False
    caption_count: int = 0
    required_text_burned: bool = False
    audio_source: str = "source"
    reframe_mode: str = "crop"
    # Filenames of the images actually burned in. NOT proof the brief's logo
    # requirement is met -- we know what we drew, not that it is the right
    # mark or that it is legible. Same limit as `required_text_burned`.
    overlays_burned: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def duration(self) -> float:
        return self.info.duration


def render_clip(
    candidate: Candidate,
    brief: Brief,
    profile: StyleProfile,
    signals: Optional[SignalSet],
    dest: Path,
    *,
    reframe_mode: str = "crop",
    burn_captions: Optional[bool] = None,
    caption_style: Optional[CaptionStyle] = None,
    overlays: Optional[Sequence[ImageOverlay]] = None,
    on_progress: Optional[Callable[[int], None]] = None,
) -> RenderResult:
    """Render one candidate into a brief-compliant clip.

    Raises MediaError on any ffmpeg failure -- a partially rendered clip is
    never returned as if it succeeded.
    """
    ff, _ = require_ffmpeg()
    req = brief.required
    warnings: list[str] = []

    width, height = target_dimensions(req.aspect_ratio)
    duration = candidate.duration

    # --- captions ---------------------------------------------------------
    if burn_captions is None:
        burn_captions = profile.wants_burned_subtitles or bool(req.on_screen_text)
    style = caption_style or style_for_profile(profile.matched)

    workdir = Path(tempfile.mkdtemp(prefix="clipper_render_"))
    subtitle_name: Optional[str] = None
    cue_count = 0
    required_burned = False

    try:
        if burn_captions:
            cues = []
            if signals and signals.transcript:
                cues = cues_from_transcript(
                    signals.transcript, candidate.segment.start, candidate.segment.end, style
                )
                cue_count = len(cues)
            elif profile.wants_burned_subtitles:
                warnings.append(
                    "style reference asks for burned subtitles but no transcript is "
                    "available -- only the brief's required text can be burned"
                )

            if cues or req.on_screen_text:
                ass = build_ass(
                    cues,
                    style,
                    required_text=req.on_screen_text,
                    play_x=width,
                    play_y=height,
                )
                subtitle_name = "captions.ass"
                write_ass(workdir / subtitle_name, ass)
                required_burned = bool(req.on_screen_text)
            else:
                burn_captions = False

        vf = build_video_filter(width, height, mode=reframe_mode, subtitle_file=subtitle_name)

        # --- audio --------------------------------------------------------
        cmd: list[str] = [
            ff, "-hide_banner", "-nostdin", "-y",
            "-ss", f"{candidate.segment.start:.3f}",
            "-i", str(candidate.source),
        ]
        audio_source = "source"
        next_input = 1

        if req.audio_file is not None:
            # The brief mandates an exact track: replace the source audio
            # outright rather than mixing, so what ships is byte-for-byte the
            # required track.
            cmd += ["-i", str(req.audio_file)]
            audio_source = req.audio_file.name
            audio_input = next_input
            next_input += 1

        # Overlay images are inputs too, and their indices depend on whether a
        # required audio track claimed index 1 first. Computed rather than
        # assumed: hardcoding "overlays start at 1" silently overlays the
        # audio input's (nonexistent) video stream the moment a brief mandates
        # a track, and the failure reads as an unrelated ffmpeg error.
        placed_overlays: list[ImageOverlay] = []
        overlay_first_input = next_input
        for overlay in overlays or []:
            path = _resolve_overlay_image(overlay, brief, warnings)
            if path is None:
                continue
            cmd += ["-i", str(path)]
            placed_overlays.append(overlay)
            next_input += 1

        cmd += ["-t", f"{duration:.3f}"]

        if placed_overlays:
            cmd += [
                "-filter_complex",
                build_overlay_complex(
                    vf, placed_overlays, width, height,
                    first_input=overlay_first_input,
                ),
                "-map", "[vout]",
            ]
        else:
            cmd += ["-filter:v", vf, "-map", "0:v:0"]

        if req.audio_file is not None:
            cmd += ["-map", f"{audio_input}:a:0", "-shortest"]
        else:
            cmd += ["-map", "0:a:0?"]

        cmd += [
            "-c:v", "libx264", "-preset", _PRESET, "-crf", str(_CRF),
            "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
            "-c:a", "aac", "-b:a", _AUDIO_BITRATE, "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart",
            str(dest.resolve()),
        ]

        dest.parent.mkdir(parents=True, exist_ok=True)
        # `duration` is the CLIP length, which is what ffmpeg is asked to write
        # (`-t`), so its own out_time maps straight onto a percentage. The
        # source file's length is irrelevant here -- a 10s cut from an 800MB
        # trailer is 10s of encoding, not 800MB of it.
        run_with_progress(
            cmd,
            total_seconds=duration,
            on_progress=on_progress,
            cwd=workdir if subtitle_name else None,
            timeout=1800,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    info = probe(dest)

    result = RenderResult(
        candidate_rank=candidate.rank,
        output=dest,
        info=info,
        command=cmd,
        captions_burned=bool(subtitle_name) and cue_count > 0,
        caption_count=cue_count,
        required_text_burned=required_burned,
        audio_source=audio_source,
        reframe_mode=reframe_mode,
        overlays_burned=[o.image for o in placed_overlays],
        warnings=warnings,
    )

    # --- post-render verification ----------------------------------------
    # ffmpeg is the source of truth, but it is not infallible: verify the
    # output actually matches what the brief demands.
    if abs(info.duration - duration) > 0.25:
        result.warnings.append(
            f"rendered duration {info.duration:.2f}s differs from the requested "
            f"{duration:.2f}s by {abs(info.duration - duration):.2f}s"
        )
    if not req.duration.contains(info.duration):
        result.warnings.append(
            f"rendered duration {info.duration:.2f}s is OUTSIDE the brief's "
            f"{req.duration} window -- this clip would be rejected"
        )
    if (info.width, info.height) != (width, height):
        result.warnings.append(
            f"rendered frame is {info.width}x{info.height}, expected {width}x{height}"
        )
    if not info.has_audio:
        result.warnings.append("rendered clip has NO audio track")

    return result


def render_candidates(
    candidates: Sequence[Candidate],
    brief: Brief,
    profile: StyleProfile,
    signals_by_source: dict[str, SignalSet],
    output_dir: Path,
    *,
    reframe_mode: str = "crop",
) -> tuple[list[RenderResult], list[str]]:
    """Render every candidate. One failure does not abort the rest."""
    results: list[RenderResult] = []
    errors: list[str] = []

    for cand in candidates:
        dest = output_dir / f"{cand.slug()}.mp4"
        signals = signals_by_source.get(str(cand.source))
        try:
            results.append(
                render_clip(
                    cand, brief, profile, signals, dest, reframe_mode=reframe_mode
                )
            )
        except MediaError as exc:
            errors.append(f"{cand.slug()}: {exc}")

    return results, errors
