"""Callable tool functions for the chat refinement layer.

These are the functions the chat model is allowed to invoke. Each one wraps the
existing ffmpeg pipeline rather than reimplementing it, so a clip refined over
twenty chat turns goes through exactly the same renderer as a clip from a batch
run.

Three rules hold for every mutating tool in this module:

1. **Re-render from source, never from the last render.** State accumulates in
   `clip_state.json`; the clip is rebuilt from the original footage each time.
   Twenty turns of "a bit shorter" cost no generation loss.

2. **The guardrail runs in Python, after the fact.** Every mutation ends in
   `check_compliance()` against the *original* brief -- not the possibly
   overridden one used for rendering, and never a model's self-report. A tool
   that puts the clip out of spec still succeeds, and returns the violation.

3. **Flag, never silently comply or silently block.** A request that breaks a
   REQUIRED element is carried out, then reported in the tool result *and*
   written into the clip's README. Whether to ship it is the user's call.

Nothing here posts, submits, or uploads anything.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field, replace as dc_replace
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .brief import parse_brief
from .captions import PRESETS, CaptionStyle, style_for_profile
from .clip_readme import write_clip_readme
from .clip_state import AUDIO_BRIEF, AUDIO_SOURCE, ClipEdit, ClipStateStore, ImageOverlay
from .compliance import ComplianceReport, check_compliance
from .errors import BriefError, ClipperError, MediaError
from .media import MediaInfo, probe, require_ffmpeg, run
from .models import Brief, Candidate, SignalSet, TranscriptSegment
from .quality import QualityReport, inspect_clip
from .render import RenderResult, render_clip, target_dimensions
from .report import read_candidates_json
from .requirements_config import load_global_requirements
from .signals_cache import load_signals
from .style import build_style_profile

# How many superseded renders to keep per clip. Enough to undo a bad idea,
# few enough that a long conversation does not fill the disk with 20 videos.
_MAX_VERSIONS = 3
_MIN_CLIP_S = 1.0
# Boundary snapping tolerance, matched to the candidate generator's own.
_SNAP_TOLERANCE_S = 1.0

_PACING_FACTORS = {
    "much_faster": 0.65,
    "faster": 0.82,
    "tighter": 0.82,
    "slower": 1.22,
    "looser": 1.22,
    "much_slower": 1.45,
}

# Capabilities users genuinely ask for that this tool does not have.
#
# This exists because "no tool fits" is the single failure mode that produces
# the worst behaviour: the model reaches for the nearest mutating tool and
# performs a real edit nobody asked for. Naming the gap explicitly -- in the
# system prompt AND in the errors below -- converts that into an honest "not
# built", which is the same flag-don't-fake rule the compliance guardrail
# follows.
#
# Keep this HONEST. An entry here is a promise that the thing is absent; if one
# ever gets built, delete its entry in the same change that builds it, or the
# model will start declining something it could do.
NOT_BUILT = {
    "internal jump cuts / removing dead air mid-clip": (
        "adjust_pacing only moves the out-point. Cutting a chunk out of the "
        "MIDDLE needs multi-segment assembly, which is not built."
    ),
    "speeding up or slowing down playback": (
        "not built, and deliberately so: it would pitch-shift the audio, which "
        "a brief may REQUIRE untouched."
    ),
    "zoom, pan, ken-burns or transitions": (
        "not built. set_framing chooses crop vs fit for the whole clip; there "
        "is no keyframed movement and no transition between shots."
    ),
    "colour grading, filters, brightness or contrast": "not built.",
    "muting the clip or removing its audio": (
        "not built. update_audio switches which track is used; it cannot "
        "output silence."
    ),
    "changing the output aspect ratio": (
        "not available on purpose -- the aspect ratio is a REQUIRED brief "
        "element and is not the model's to override. set_framing changes how "
        "the source is fitted INTO that ratio, never the ratio itself."
    ),
    "stitching clips together or adding an outro": (
        "not built. Each candidate is one continuous window of one source file."
    ),
    "posting, uploading, scheduling or submitting": (
        "never built and never will be -- the human posts everything manually. "
        "This is a hard project boundary, not a missing feature."
    ),
    "downloading footage, music or anything from the internet": (
        "never built and never will be. Every file must already be in the "
        "campaign folder, put there by the user."
    ),
}


def _not_built_lines() -> list[str]:
    """The NOT_BUILT registry as prompt-ready lines."""
    return [f"- {ask}: {why}" for ask, why in NOT_BUILT.items()]


# Framing modes, as the renderer spells them ("crop"/"pad") plus the words a
# human or a model actually reaches for. Accepting the synonyms here is not
# leniency for its own sake: the request that motivated this tool was "part of
# the text in the ending screen is cut off on the sides", which contains
# neither literal token.
_FRAMING_ALIASES = {
    "crop": "crop",
    "fill": "crop",
    "zoom": "crop",
    "cover": "crop",
    "pad": "pad",
    "fit": "pad",
    "letterbox": "pad",
    "contain": "pad",
    "whole_frame": "pad",
    "full_frame": "pad",
    "no_crop": "pad",
}


_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

# Safe inset from the frame edge. Platform UI (the caption stack, the follow
# button, the progress bar) eats the outermost few percent, so a logo pinned
# flush to the edge is a logo half-covered by TikTok's own chrome.
_OVERLAY_MARGIN = 0.04

# Named positions -> (horizontal, vertical). The spellings are what a person
# actually types; the model is given the canonical list in the schema, but a
# user talking to it says "top left corner", so the normaliser below collapses
# separators and this table carries the aliases.
_POSITIONS = {
    "top_left": ("left", "top"),
    "top_center": ("center", "top"),
    "top_right": ("right", "top"),
    "center_left": ("left", "center"),
    "center": ("center", "center"),
    "center_right": ("right", "center"),
    "bottom_left": ("left", "bottom"),
    "bottom_center": ("center", "bottom"),
    "bottom_right": ("right", "bottom"),
}
_POSITION_ALIASES = {
    "left_top": "top_left", "right_top": "top_right",
    "left_bottom": "bottom_left", "right_bottom": "bottom_right",
    "top": "top_center", "bottom": "bottom_center",
    "left": "center_left", "right": "center_right",
    "middle": "center", "centre": "center", "top_centre": "top_center",
    "bottom_centre": "bottom_center", "centre_left": "center_left",
    "centre_right": "center_right", "top_left_corner": "top_left",
    "top_right_corner": "top_right", "bottom_left_corner": "bottom_left",
    "bottom_right_corner": "bottom_right",
}
_POSITION_LABELS = {k: k.replace("_", " ") for k in _POSITIONS}

# Overlay widths as a fraction of frame width. A "large" logo is deliberately
# well under half the frame: this is a watermark, not a second video.
_OVERLAY_SIZES = {"small": 0.14, "medium": 0.24, "large": 0.38}
_DEFAULT_OVERLAY_WIDTH = _OVERLAY_SIZES["medium"]


def _position_key(position: Any) -> str:
    key = re.sub(r"[^a-z]+", "_", str(position or "").strip().lower()).strip("_")
    return _POSITION_ALIASES.get(key, key)


def _opt_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolError(f"{value!r} is not a number of seconds.") from None


def _overlay_size(size: Any, current: Optional[float]) -> float:
    """Accept 'small'/'medium'/'large', a percentage, or a fraction.

    Models emit all three for "make it bigger" -- `0.3`, `30`, and `"large"`
    are all plausible outputs, and rejecting two of them to be strict would
    burn a turn for nothing. A number above 1 is read as a percentage, since
    nobody means a logo 30x the frame width.
    """
    if size is None or size == "":
        return current if current is not None else _DEFAULT_OVERLAY_WIDTH
    if isinstance(size, str):
        key = re.sub(r"[^a-z]+", "", size.strip().lower())
        if key in _OVERLAY_SIZES:
            return _OVERLAY_SIZES[key]
        if key in ("big", "larger", "bigger"):
            return _OVERLAY_SIZES["large"]
        if key in ("tiny", "smaller"):
            return _OVERLAY_SIZES["small"]
        try:
            size = float(size.strip().rstrip("%"))
        except ValueError:
            raise ToolError(
                f"Unknown size {size!r}. Use 'small', 'medium', 'large', or a "
                f"width as a percentage of the frame (e.g. 25)."
            ) from None
    try:
        value = float(size)
    except (TypeError, ValueError):
        raise ToolError(
            f"Unknown size {size!r}. Use 'small', 'medium', 'large', or a "
            f"width as a percentage of the frame (e.g. 25)."
        ) from None
    if value > 1:
        value = value / 100.0
    return max(0.02, min(1.0, value))


def _overlay_opacity(opacity: Any, current: float) -> float:
    if opacity is None or opacity == "":
        return current
    try:
        value = float(opacity)
    except (TypeError, ValueError):
        raise ToolError(f"Opacity {opacity!r} is not a number between 0 and 1.")
    if value > 1:
        value = value / 100.0
    return max(0.0, min(1.0, value))


def _image_aspect(path: Path) -> float:
    """width/height of an image, via ffprobe. 0.0 when it cannot be read.

    ffprobe rather than Pillow: this project already shells out to the ffmpeg
    tools and `requirements.txt` is a curated list -- an image library does not
    earn a place in it for one division.
    """
    _, ffprobe = require_ffmpeg()
    try:
        out = run([
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height", "-of", "csv=p=0", str(path),
        ]).stdout.strip()
        width, height = (int(v) for v in out.split(",")[:2])
        return width / height if height else 0.0
    except (OSError, ValueError, MediaError):
        # An unreadable or non-image file must not kill the turn -- the caller
        # falls back to a square assumption and the overlay still lands.
        #
        # Narrow ON PURPOSE. This was `except Exception`, and it swallowed a
        # NameError (`run` was not imported here) into a silent 0.0, which
        # turned every "bottom right" into a mid-frame placement that looked
        # deliberate. A blanket except around a lookup is a bug detector
        # switched off.
        return 0.0


class ToolError(ClipperError):
    """A tool was called with arguments it cannot act on."""


# --------------------------------------------------------------------------
# Result type
# --------------------------------------------------------------------------


@dataclass
class ToolResult:
    """What a tool hands back to the chat layer (and, as JSON, to the model)."""

    ok: bool
    tool: str
    message: str
    clip_id: str = ""
    data: dict = field(default_factory=dict)
    # Populated by every mutating tool. None for read-only tools that did not run it.
    compliance: Optional[dict] = None
    # REQUIRED elements this version verifiably violates. Empty is the good case.
    violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def breaks_brief(self) -> bool:
        return bool(self.violations)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "tool": self.tool,
            "message": self.message,
            "clip_id": self.clip_id,
            "data": self.data,
            "compliance": self.compliance,
            "violations": self.violations,
            "breaks_brief": self.breaks_brief,
            "warnings": self.warnings,
        }


def _tool(fn: Callable[..., ToolResult]) -> Callable[..., ToolResult]:
    """Turn exceptions into failed ToolResults.

    The chat model has to *see* a failure to recover from it; an exception
    propagating out of the tool loop just kills the turn.
    """

    @wraps(fn)
    def wrapper(*args, **kwargs) -> ToolResult:
        # Only trust an explicitly named clip_id; inferring it from positional
        # args would mislabel failures on tools that take other first arguments.
        clip_id = str(kwargs.get("clip_id", ""))
        try:
            return fn(*args, **kwargs)
        except ClipperError as exc:
            return ToolResult(ok=False, tool=fn.__name__, message=str(exc), clip_id=clip_id)
        except Exception as exc:  # noqa: BLE001 - surfaced, not swallowed
            return ToolResult(
                ok=False,
                tool=fn.__name__,
                message=f"Unexpected {type(exc).__name__}: {exc}",
                clip_id=clip_id,
            )

    return wrapper


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _normalize_clip_id(clip_id: Any) -> str:
    """Accept 'candidate_01', 'candidate_1', 'clip 2', '3' -- all mean a rank."""
    text = str(clip_id).strip().lower()
    match = re.search(r"(\d+)\s*$", text)
    if not match:
        raise ToolError(
            f"Could not read a clip number from {clip_id!r}. Ids look like "
            f"'candidate_01'.\n"
            f"  -> Call list_alternate_moments to see the real ids in this "
            f"campaign rather than guessing one."
        )
    return f"candidate_{int(match.group(1)):02d}"


def _transcript_in_window(
    signals: Optional[SignalSet], start: float, end: float
) -> str:
    if signals is None:
        return ""
    parts = [
        s.text.strip()
        for s in signals.transcript
        if s.end > start and s.start < end and s.text.strip()
    ]
    return " ".join(parts)


def _synthetic_transcript(text: str, start: float, end: float) -> list[TranscriptSegment]:
    """Spread override caption text across the clip.

    We have no word timings for text the user typed, so time is allocated by
    sentence length. One caption pinned on screen for the whole clip would be
    unreadable; this at least paces with the sentences.
    """
    chunks = [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n+", text) if c.strip()]
    if not chunks:
        return []
    span = max(0.2, end - start)
    total = sum(len(c) for c in chunks) or 1
    out: list[TranscriptSegment] = []
    cursor = start
    for chunk in chunks:
        share = span * (len(chunk) / total)
        out.append(TranscriptSegment(cursor, min(end, cursor + share), chunk))
        cursor += share
    return out


def _boundaries(signals: Optional[SignalSet]) -> list[float]:
    """Structural points worth snapping a cut to."""
    if signals is None:
        return []
    points: set[float] = set(signals.scene_cuts)
    for seg in signals.transcript:
        points.add(seg.start)
        points.add(seg.end)
    return sorted(points)


def _snap(value: float, points: Sequence[float], tolerance: float = _SNAP_TOLERANCE_S) -> float:
    """Nudge a cut onto a nearby shot change or speech boundary."""
    if not points:
        return value
    nearest = min(points, key=lambda p: abs(p - value))
    return nearest if abs(nearest - value) <= tolerance else value


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------


class CampaignSession:
    """One campaign, loaded once and reused across the chat turns for it.

    Loading is deliberately eager and strict: a session whose brief has errors
    refuses to exist, because every tool below depends on knowing what the
    REQUIRED elements are. Guessing them is the one thing this project must
    never do.
    """

    def __init__(self, campaign_dir: Path):
        self.campaign_dir = Path(campaign_dir).resolve()
        if not self.campaign_dir.is_dir():
            raise ToolError(f"Not a campaign folder: {self.campaign_dir}")

        try:
            brief, issues = parse_brief(self.campaign_dir)
        except BriefError as exc:
            raise ToolError(f"Could not read brief.md: {exc}") from exc
        assert brief is not None

        if issues.has_errors:
            detail = "\n".join(i.format() for i in issues.errors)
            raise ToolError(
                f"brief.md has {len(issues.errors)} blocking error(s); refusing to "
                f"guess a REQUIRED value:\n{detail}"
            )

        self.brief: Brief = brief
        self.issues = issues
        self.profile = build_style_profile(brief)
        self.output_dir = brief.output_dir
        self.clips_dir = self.output_dir / "clips"

        self.notes: list[str] = []

        # Optional progress listener, set by the chat layer so the slow parts
        # of a render can narrate themselves. Purely observational: nothing
        # here reads it back, and it carries no verdicts -- see `_emit`.
        self.on_event: Optional[Callable[[dict], None]] = None

        candidates_path = self.output_dir / "candidates.json"
        if not candidates_path.is_file():
            raise ToolError(
                f"No candidates.json in {self.output_dir}\n"
                f"  -> Run `python clipper.py run {self.campaign_dir}` first."
            )
        self.candidates: dict[str, Candidate] = {
            c.slug(): c for c in read_candidates_json(candidates_path)
        }
        if not self.candidates:
            raise ToolError("candidates.json contains no candidates; nothing to refine.")

        self.signals, signals_note = load_signals(self.output_dir)
        if signals_note:
            self.notes.append(signals_note)

        self.global_reqs, req_warnings = load_global_requirements()
        self.notes.extend(req_warnings)

        self.state = ClipStateStore.load(self.output_dir)
        if self.state.load_note:
            self.notes.append(self.state.load_note)

    # -- lookups ---------------------------------------------------------

    def candidate(self, clip_id: str) -> Candidate:
        cand = self.candidates.get(clip_id)
        if cand is None:
            known = ", ".join(sorted(self.candidates)) or "(none)"
            raise ToolError(f"No clip {clip_id!r} in this campaign. Known clips: {known}")
        return cand

    def edit_for(self, clip_id: str) -> ClipEdit:
        """Current edit state, seeded from the batch run's pick on first touch."""
        existing = self.state.copy_of(clip_id)
        if existing is not None:
            return existing
        return ClipEdit.from_candidate(self.candidate(clip_id))

    def clip_path(self, clip_id: str) -> Path:
        return self.clips_dir / f"{clip_id}.mp4"

    def source_duration(self, source: Path) -> float:
        signals = self.signals.get(str(source))
        if signals is not None and signals.duration > 0:
            return signals.duration
        return probe(source).duration

    # -- render inputs ---------------------------------------------------

    def _caption_style(self, edit: ClipEdit, warnings: list[str]) -> CaptionStyle:
        preset = PRESETS.get(edit.caption_preset)
        if preset is None:
            if edit.caption_preset not in ("", "default"):
                warnings.append(
                    f"unknown caption preset {edit.caption_preset!r}; using the "
                    f"style profile's default. Available: {', '.join(sorted(PRESETS))}"
                )
            preset = style_for_profile(self.profile.matched)

        style = dc_replace(preset)
        for key, value in edit.caption_overrides.items():
            if not hasattr(style, key):
                warnings.append(f"ignoring unknown caption setting {key!r}")
                continue
            setattr(style, key, value)
        return style

    def _render_signals(
        self, edit: ClipEdit, warnings: list[str]
    ) -> Optional[SignalSet]:
        """The SignalSet the renderer should use, with caption overrides applied."""
        base = self.signals.get(str(edit.source))

        if edit.caption_text:
            return SignalSet(
                source=edit.source,
                duration=self.source_duration(edit.source),
                transcript=_synthetic_transcript(edit.caption_text, edit.start, edit.end),
            )

        if base is None:
            return None

        if abs(edit.caption_offset_s) > 1e-6:
            shifted = [
                TranscriptSegment(s.start + edit.caption_offset_s,
                                  s.end + edit.caption_offset_s, s.text)
                for s in base.transcript
            ]
            return dc_replace(base, transcript=shifted)
        return base

    def _emit(self, step: str, **data: Any) -> None:
        """Narrate a sub-step of slow work. Best effort, never load-bearing.

        A render is the longest thing this tool does -- an ffmpeg pass over
        the source plus an ffprobe, a compliance check and a quality
        inspection -- and from outside it is one silent pause. These say which
        part is running.

        Same two rules the chat layer's own `_emit` follows. A listener can
        never fail a render: anything it raises is swallowed, because a
        disconnected browser must not abort an encode that is already writing
        a file. And no step carries a VERDICT -- "checking compliance" is a
        statement about what is running, never about how it turned out. The
        verdict has exactly one renderer and this is not it.
        """
        if self.on_event is None:
            return
        try:
            self.on_event({"event": "step", "step": step, **data})
        except Exception:  # noqa: BLE001 - a broken listener is not a failed render
            pass

    def _render_brief(self, edit: ClipEdit) -> Brief:
        """The brief handed to the renderer, with any audio override applied.

        Only the renderer sees this. Compliance always checks the real brief,
        which is how an overridden audio track becomes a visible violation
        rather than a silent one.
        """
        if edit.audio_track == AUDIO_BRIEF:
            return self.brief

        req = self.brief.required
        if edit.audio_track == AUDIO_SOURCE:
            return dc_replace(
                self.brief,
                required=dc_replace(req, audio_file=None, use_source_audio=True),
            )

        track = (self.campaign_dir / edit.audio_track).resolve()
        if not track.is_file():
            raise ToolError(
                f"No audio file {edit.audio_track!r} in {self.campaign_dir}.\n"
                f"  -> Put the file in the campaign folder yourself. This tool "
                f"never downloads audio."
            )
        return dc_replace(
            self.brief,
            required=dc_replace(req, audio_file=track, use_source_audio=False),
        )

    def _candidate_from_edit(self, edit: ClipEdit) -> Candidate:
        """A Candidate carrying the *edited* window, for the renderer and README."""
        base = self.candidates.get(edit.clip_id)
        signals = self.signals.get(str(edit.source))
        return Candidate(
            rank=base.rank if base else int(edit.clip_id.rsplit("_", 1)[-1]),
            source=edit.source,
            segment=edit.segment,
            score=base.score if base else 0.0,
            signal_scores=dict(base.signal_scores) if base else {},
            reasons=list(base.reasons) if base else [],
            # Recomputed for the new window -- the original text describes the
            # original in/out points and would be wrong after a recut.
            transcript_text=_transcript_in_window(signals, edit.start, edit.end),
        )

    # -- version archive -------------------------------------------------

    def _archive_existing(self, dest: Path, revision: int) -> Optional[Path]:
        """Move the current render aside so an edit is always undoable."""
        if not dest.is_file():
            return None
        versions = self.clips_dir / ".versions"
        versions.mkdir(parents=True, exist_ok=True)
        archived = versions / f"{dest.stem}_rev{revision:02d}{dest.suffix}"
        shutil.move(str(dest), str(archived))

        keep = sorted(
            versions.glob(f"{dest.stem}_rev*{dest.suffix}"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[_MAX_VERSIONS:]
        for old in keep:
            old.unlink(missing_ok=True)
        return archived

    # -- the mutating path -----------------------------------------------

    def apply(self, edit: ClipEdit, tool: str, summary: str,
              extra_warnings: Optional[list[str]] = None) -> ToolResult:
        """Render an edit, run the guardrail, persist, and document it.

        This is the only way a clip file changes. Every mutating tool funnels
        through here precisely so the compliance check cannot be skipped.
        """
        require_ffmpeg()
        warnings: list[str] = list(extra_warnings or [])

        if edit.duration < _MIN_CLIP_S:
            raise ToolError(
                f"A {edit.duration:.2f}s clip is not renderable "
                f"(minimum {_MIN_CLIP_S:g}s). Pick a wider window."
            )

        self._emit("preparing", clip_id=edit.clip_id)
        style = self._caption_style(edit, warnings)
        signals = self._render_signals(edit, warnings)
        render_brief = self._render_brief(edit)
        candidate = self._candidate_from_edit(edit)

        if signals is None and self.signals_missing_matters(edit):
            warnings.append(
                "no cached transcript for this source, so speech captions cannot "
                "be rebuilt for the new window. Re-run `python clipper.py run` to "
                "regenerate signals.json."
            )

        dest = self.clip_path(edit.clip_id)
        work_dir = self.clips_dir / ".work"
        work_dir.mkdir(parents=True, exist_ok=True)
        work = work_dir / f"{edit.clip_id}.mp4"

        # The long one. Named with the clip length and the source file so the
        # wait has a reason attached to it -- "rendering" alone gives the user
        # no way to tell a 10-second cut from a stuck process.
        self._emit(
            "rendering",
            clip_id=edit.clip_id,
            seconds=round(edit.duration, 2),
            source=Path(edit.source).name,
            captions=edit.burn_captions is not False,
        )
        # Only forward percent when someone is listening: with no listener this
        # stays the plain blocking `run()` it has always been, so the CLI and
        # the tests take none of the Popen path's risk.
        def _render_pct(pct: int) -> None:
            self._emit("rendering", clip_id=edit.clip_id, percent=pct,
                       seconds=round(edit.duration, 2),
                       source=Path(edit.source).name,
                       captions=edit.burn_captions is not False)

        try:
            render = render_clip(
                candidate,
                render_brief,
                self.profile,
                signals,
                work,
                reframe_mode=edit.reframe_mode,
                burn_captions=edit.burn_captions,
                caption_style=style,
                overlays=edit.overlays,
                on_progress=_render_pct if self.on_event else None,
            )
        except MediaError:
            work.unlink(missing_ok=True)
            raise

        self._emit("swapping", clip_id=edit.clip_id)
        archived = self._archive_existing(dest, edit.revision)
        work.replace(dest)

        # The render wrote to a scratch path so a failure could not clobber a
        # good clip. Rewrite both the output and the recorded command to the
        # final location, or the command printed in the README would not be
        # re-runnable.
        command = list(render.command)
        if command and command[-1] == str(work.resolve()):
            command[-1] = str(dest.resolve())
        render = dc_replace(render, output=dest, command=command)
        warnings.extend(render.warnings)

        # Remember what the renderer did, so a later read-only compliance check
        # can still distinguish "not burned" from "unknown".
        edit.last_required_text_burned = render.required_text_burned
        edit.last_audio_source = render.audio_source

        # verify() narrates its own sub-steps (the brief check, then each
        # quality inspection), so there is no coarse "verifying" line here --
        # it would just sit above four more specific ones saying less.
        report, quality = self.verify(edit.clip_id, render=render)
        violations = [r.element for r in report.failures]

        edit.record(tool, summary, violations)
        self.state.put(edit)
        self.state.save()

        self._emit("writing", clip_id=edit.clip_id)
        self._write_readme(edit, candidate, render, report, quality)

        message = summary
        if violations:
            message += (
                f"  WARNING: this version now VIOLATES a REQUIRED brief element "
                f"({', '.join(violations)}). Submitting it risks rejection."
            )

        return ToolResult(
            ok=True,
            tool=tool,
            message=message,
            clip_id=edit.clip_id,
            data={
                "revision": edit.revision,
                "settings": edit.describe(),
                "start": round(edit.start, 3),
                "end": round(edit.end, 3),
                "duration": round(render.info.duration, 3),
                "dimensions": f"{render.info.width}x{render.info.height}",
                "audio_source": render.audio_source,
                "captions_burned": render.captions_burned,
                "caption_count": render.caption_count,
                "required_text_burned": render.required_text_burned,
                "clip_file": str(dest),
                "previous_version": str(archived) if archived else None,
                "readme": str(self._readme_path(edit.clip_id)),
                "quality": quality.to_dict() if quality else None,
            },
            compliance=report.to_dict(),
            violations=violations,
            warnings=warnings,
        )

    def signals_missing_matters(self, edit: ClipEdit) -> bool:
        """True when the absent transcript would actually have changed the render."""
        if edit.burn_captions is False or edit.caption_text:
            return False
        return bool(self.profile.wants_burned_subtitles)

    def verify(
        self, clip_id: str, *, render: Optional[RenderResult] = None
    ) -> tuple[ComplianceReport, Optional[QualityReport]]:
        """The guardrail. Deterministic, re-probes the file, checks the real brief.

        Without a fresh RenderResult it falls back to what the last render
        recorded in `clip_state.json`. That covers only the two things no probe
        can answer -- which file the audio came from, and whether burned pixels
        are the brief's mandated text. Everything else is measured from the
        file, every time.
        """
        clip = self.clip_path(clip_id)
        info: Optional[MediaInfo] = render.info if render else None
        remembered = self.state.get(clip_id)

        if render is not None:
            audio_source = render.audio_source
            text_burned = render.required_text_burned
        elif remembered is not None:
            audio_source = remembered.last_audio_source
            text_burned = remembered.last_required_text_burned
        else:
            audio_source = None
            text_burned = None

        # A mutating turn verifies TWICE, on purpose: once here with the fresh
        # RenderResult, and once again when the chat engine runs its mandatory
        # post-edit guardrail check, which re-probes the file on disk rather
        # than trusting what the tool just claimed. That second pass is the
        # guardrail and is not up for optimising.
        #
        # It does mean the same steps narrate twice, which read as a glitch --
        # sharpness, audio, then "checking the brief" again. `render is None`
        # already distinguishes them (only the re-check arrives without one),
        # so the second pass collapses to a single honest line instead of
        # replaying a sequence the user just watched.
        rechecking = render is None
        if rechecking:
            self._emit("recheck", clip_id=clip_id)
        else:
            self._emit("brief_check", clip_id=clip_id)
        report = check_compliance(
            self.brief,
            clip,
            info=info,
            audio_source=audio_source,
            required_text_burned=text_burned,
        )

        quality: Optional[QualityReport] = None
        if clip.is_file():
            try:
                quality = inspect_clip(
                    clip,
                    info,
                    # Silent on the re-check: these ran seconds ago and
                    # narrating them twice says nothing new. The work still
                    # happens -- the single "re-checking" line above covers it
                    # honestly rather than hiding it.
                    on_step=None if rechecking else (
                        lambda name: self._emit(
                            "quality", clip_id=clip_id, check=name
                        )
                    ),
                )
            except Exception:  # noqa: BLE001 - quality is advisory, never blocking
                quality = None
        return report, quality

    def _readme_path(self, clip_id: str) -> Path:
        return self.clips_dir / f"{clip_id}_README.md"

    def _write_readme(
        self,
        edit: ClipEdit,
        candidate: Candidate,
        render: Optional[RenderResult],
        report: ComplianceReport,
        quality: Optional[QualityReport],
    ) -> None:
        write_clip_readme(
            self._readme_path(edit.clip_id),
            self.brief,
            candidate,
            render,
            report,
            quality,
            self.global_reqs,
            edit_history=edit.history,
        )

    # ==================================================================
    # The tools
    # ==================================================================

    @_tool
    def recut(
        self,
        clip_id: str,
        start: Optional[float] = None,
        end: Optional[float] = None,
        snap: bool = True,
    ) -> ToolResult:
        """Change a clip's in/out points and re-render from the source.

        `start`/`end` are absolute seconds in the source file; omit either to
        keep it. A window outside the brief's duration range is still cut --
        and comes back with the violation attached.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        if start is None and end is None:
            # Neither bound given: re-rendering the identical window would burn
            # a full ffmpeg pass to produce a byte-identical clip and report a
            # "recut" that changed nothing. This is what a model reaches for
            # when the request was real but no tool fits it, so the error names
            # the alternatives instead of just refusing.
            raise ToolError(
                "recut needs a new 'start' and/or 'end' in source seconds; "
                "both were omitted, which would re-render the same window.\n"
                "  -> If the ask was about the picture being cut off at the "
                "sides, that is framing, not timing: use set_framing "
                "(mode='fit').\n"
                "  -> If it was about length, use adjust_pacing.\n"
                "  -> If it was about on-screen wording, size or position, use "
                "update_captions.\n"
                "  -> If a different moment was wanted, call "
                "list_alternate_moments first to get real timestamps."
            )

        old = (edit.start, edit.end)
        new_start = edit.start if start is None else float(start)
        new_end = edit.end if end is None else float(end)

        if snap:
            points = _boundaries(self.signals.get(str(edit.source)))
            snapped_start, snapped_end = _snap(new_start, points), _snap(new_end, points)
            if (snapped_start, snapped_end) != (new_start, new_end):
                warnings.append(
                    f"snapped to nearby shot/speech boundaries: "
                    f"{new_start:.2f}->{snapped_start:.2f}, {new_end:.2f}->{snapped_end:.2f}"
                )
            new_start, new_end = snapped_start, snapped_end

        if new_end <= new_start:
            raise ToolError(
                f"end ({new_end:.2f}s) must be after start ({new_start:.2f}s)."
            )
        if new_start < 0:
            warnings.append(f"start {new_start:.2f}s clamped to 0")
            new_start = 0.0

        source_len = self.source_duration(edit.source)
        if new_end > source_len:
            warnings.append(
                f"end {new_end:.2f}s is past the end of "
                f"{Path(edit.source).name} ({source_len:.2f}s); clamped"
            )
            new_end = source_len
        if new_end - new_start < _MIN_CLIP_S:
            raise ToolError(
                f"That leaves only {new_end - new_start:.2f}s of footage "
                f"(minimum {_MIN_CLIP_S:g}s)."
            )

        window = self.brief.required.duration
        if not window.contains(new_end - new_start):
            warnings.append(
                f"{new_end - new_start:.2f}s is outside the brief's REQUIRED "
                f"{window} window -- cutting it anyway, and flagging it below"
            )

        edit.start, edit.end = new_start, new_end
        summary = (
            f"Recut {clip_id} from {old[0]:.2f}-{old[1]:.2f}s to "
            f"{new_start:.2f}-{new_end:.2f}s ({new_end - new_start:.2f}s)."
        )
        return self.apply(edit, "recut", summary, warnings)

    @_tool
    def list_alternate_moments(self, limit: Optional[int] = None) -> ToolResult:
        """Every candidate moment the analysis found, with its current state.

        Read-only. This is what the model consults when asked for "a different
        moment" -- the alternatives were already scored during the batch run.
        """
        rows = []
        for slug, cand in sorted(self.candidates.items()):
            edit = self.state.get(slug)
            clip = self.clip_path(slug)
            rows.append(
                {
                    "clip_id": slug,
                    "source": Path(cand.source).name,
                    "original_start": round(cand.segment.start, 3),
                    "original_end": round(cand.segment.end, 3),
                    "original_duration": round(cand.duration, 3),
                    "score": round(cand.score, 4),
                    "reasons": cand.reasons,
                    "transcript_excerpt": (cand.transcript_text or "")[:280],
                    "rendered": clip.is_file(),
                    "edited": edit is not None and edit.revision > 0,
                    "current_settings": edit.describe() if edit else None,
                }
            )
        rows.sort(key=lambda r: r["score"], reverse=True)
        if limit:
            rows = rows[: int(limit)]

        return ToolResult(
            ok=True,
            tool="list_alternate_moments",
            message=f"{len(rows)} candidate moment(s) in {self.brief.campaign_name}.",
            data={
                "campaign": self.brief.campaign_name,
                "required_duration": str(self.brief.required.duration),
                "required_aspect": str(self.brief.required.aspect_ratio),
                "moments": rows,
            },
            warnings=list(self.notes),
        )

    @_tool
    def update_captions(
        self,
        clip_id: str,
        text: Optional[str] = None,
        style: Optional[Any] = None,
        timing: Optional[float] = None,
        enabled: Optional[bool] = None,
    ) -> ToolResult:
        """Change burned-in captions: wording, look, timing offset, or on/off.

        `style` is a preset name (see `captions.PRESETS`) or a dict of field
        overrides such as `{"font_size": 96, "alignment": 8}`. `timing` shifts
        every speech cue by that many seconds. `text` replaces transcript
        captions with your own wording, paced across the clip.

        Turning captions off when the brief REQUIRES on-screen text is allowed,
        and is reported as a violation.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []
        changes: list[str] = []

        if enabled is not None:
            edit.burn_captions = bool(enabled)
            changes.append("captions on" if enabled else "captions off")
            if not enabled and self.brief.required.on_screen_text:
                warnings.append(
                    f"the brief REQUIRES on-screen text "
                    f"{self.brief.required.on_screen_text!r}; turning captions off "
                    f"removes it"
                )

        if text is not None:
            edit.caption_text = text or None
            edit.burn_captions = True if text else edit.burn_captions
            changes.append(
                f"caption text set to {text[:60]!r}" if text else "custom caption text cleared"
            )

        if style is not None:
            if isinstance(style, str):
                if style not in PRESETS:
                    raise ToolError(
                        f"Unknown caption preset {style!r}. "
                        f"Available: {', '.join(sorted(PRESETS))}"
                    )
                edit.caption_preset = style
                edit.caption_overrides = {}
                changes.append(f"caption preset '{style}'")
            elif isinstance(style, dict):
                unknown = [k for k in style if not hasattr(CaptionStyle(), k)]
                if unknown:
                    raise ToolError(
                        f"Unknown caption setting(s): {', '.join(unknown)}. "
                        f"Valid fields: {', '.join(sorted(vars(CaptionStyle())))}"
                    )
                edit.caption_overrides.update(style)
                changes.append(
                    "caption overrides " + ", ".join(f"{k}={v}" for k, v in style.items())
                )
            else:
                raise ToolError("style must be a preset name or a dict of overrides.")

        if timing is not None:
            edit.caption_offset_s = float(timing)
            changes.append(f"caption timing offset {float(timing):+.2f}s")

        if not changes:
            raise ToolError(
                "Nothing to change: pass at least one of text, style, timing "
                "or enabled.\n"
                "  -> 'bigger'/'smaller'/'move it up' is style, e.g. "
                "style='top' or style={'font_size': 96}.\n"
                "  -> 'late'/'early' is timing, in seconds (+ = later).\n"
                "  -> Different wording is text.\n"
                "  -> If the text is being CUT OFF at the left/right edges, no "
                "caption setting fixes that -- the source is wider than the "
                "frame, so use set_framing (mode='fit').\n"
                "  -> Adding a LOGO or IMAGE is place_image_overlay; "
                "burning text in its place."
            )

        if edit.burn_captions is None:
            edit.burn_captions = True

        summary = f"Updated captions on {clip_id}: {'; '.join(changes)}."
        return self.apply(edit, "update_captions", summary, warnings)

    @_tool
    def update_audio(self, clip_id: str, source_track: str) -> ToolResult:
        """Choose the clip's audio: 'brief', 'source', or a file in the folder.

        'brief' restores whatever the brief mandates. Anything else that
        contradicts a REQUIRED track is applied and reported as a violation --
        the tool will not download or fetch audio under any circumstances.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        track = str(source_track).strip()
        if not track:
            raise ToolError(
                "source_track is required: 'brief' (what the brief mandates), "
                "'source' (the footage's own audio), or a filename already in "
                "the campaign folder.\n"
                "  -> Muting a clip or removing its audio is not built.\n"
                "  -> Mixing two tracks or changing volume is not built."
            )

        if track not in (AUDIO_BRIEF, AUDIO_SOURCE):
            path = (self.campaign_dir / track).resolve()
            if not path.is_file():
                available = sorted(
                    p.name
                    for p in self.campaign_dir.iterdir()
                    if p.suffix.lower() in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
                )
                raise ToolError(
                    f"No audio file {track!r} in {self.campaign_dir}.\n"
                    f"  Available audio files: {', '.join(available) or '(none)'}\n"
                    f"  -> Put the file in the campaign folder yourself. This tool "
                    f"never fetches audio from the internet."
                )
            if self.campaign_dir not in path.parents:
                raise ToolError(
                    f"{track!r} resolves outside the campaign folder. "
                    f"Audio must live in {self.campaign_dir}."
                )

        required = self.brief.required.audio_file
        if required is not None and track != AUDIO_BRIEF and track != required.name:
            warnings.append(
                f"the brief REQUIRES the exact track {required.name!r}; "
                f"using {track!r} instead breaks that requirement"
            )

        edit.audio_track = track
        summary = f"Set {clip_id} audio to {track!r}."
        return self.apply(edit, "update_audio", summary, warnings)

    @_tool
    def set_framing(self, clip_id: str, mode: str) -> ToolResult:
        """Choose how a differently-shaped source is fitted into the frame.

        'crop' fills the frame and loses the left and right edges -- the
        short-form default, and the reason a landscape source's end card, logo
        or edge-anchored on-screen text can arrive cut off. 'fit' keeps every
        pixel of the source, letterboxed over a blurred enlargement of itself.

        The output aspect ratio is identical either way: it stays exactly what
        the brief REQUIRES. This decides only what happens to the parts of a
        source that does not already match that ratio.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        key = re.sub(r"[^a-z]+", "_", str(mode).strip().lower()).strip("_")
        chosen = _FRAMING_ALIASES.get(key)
        if chosen is None:
            raise ToolError(
                f"Unknown framing mode {mode!r}. Use 'crop' (fill the frame, "
                f"lose the side edges) or 'fit' (keep the whole frame, "
                f"letterboxed over a blurred background)."
            )

        if chosen == edit.reframe_mode:
            warnings.append(f"{clip_id} was already framed with {chosen!r}")

        if chosen == "pad":
            warnings.append(
                "'fit' letterboxes: the footage occupies less of the frame than "
                "before. Check it still reads on a phone, and that the required "
                "on-screen text is not sitting over the blurred bars."
            )

        edit.reframe_mode = chosen
        summary = (
            f"Set {clip_id} framing to {chosen!r} "
            f"({'whole frame kept, letterboxed' if chosen == 'pad' else 'fills the frame, side edges lost'})."
        )
        return self.apply(edit, "set_framing", summary, warnings)

    @_tool
    def place_image_overlay(
        self,
        clip_id: str,
        image: str,
        position: Any = None,
        size: Any = None,
        opacity: Any = None,
        start_s: Any = None,
        end_s: Any = None,
    ) -> ToolResult:
        """Put an image (a logo, a badge) on the clip, or move/resize one.

        Takes a NAMED POSITION, not coordinates. A model asked to turn "put the
        logo in the top left" into 0.04/0.04 is guessing at a number it has no
        way to check, and the dashboard's drag editor is strictly better at
        that job -- so this tool speaks corners and the fractions are computed
        here, from the real image's aspect ratio and the brief's real frame
        size.

        Calling it again for the SAME image updates that overlay rather than
        stacking a second copy: "make the logo bigger" and "move it to the
        other corner" are both this tool, and omitted arguments keep whatever
        the overlay already had.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        name = (image or "").strip()
        if not name:
            raise ToolError(
                "Which image? Give the filename of an image already in the "
                f"campaign folder. {self._image_choices()}"
            )
        path = self._overlay_path(name)

        existing = next((o for o in edit.overlays if o.image == name), None)
        width = _overlay_size(size, existing.width if existing else None)
        alpha = _overlay_opacity(opacity, existing.opacity if existing else 1.0)

        if position is None and existing is not None:
            x, y = existing.x, existing.y
        else:
            x, y = self._overlay_anchor(position, path, width)

        start = existing.start_s if (start_s is None and existing) else _opt_float(start_s)
        end = existing.end_s if (end_s is None and existing) else _opt_float(end_s)
        if start is not None and end is not None and end <= start:
            raise ToolError(
                f"The overlay's end ({end}s) is not after its start ({start}s). "
                f"Times are seconds from the start of the clip, which runs "
                f"0 to {edit.duration:.1f}s."
            )

        overlay = ImageOverlay(
            image=name, x=x, y=y, width=width, opacity=alpha,
            start_s=start, end_s=end,
        ).normalised()

        overlays = [o for o in edit.overlays if o.image != name] + [overlay]
        verb = "Moved/resized" if existing else "Placed"
        where = _POSITION_LABELS.get(_position_key(position), "") if position else ""
        summary = (
            f"{verb} {name} on {clip_id}"
            + (f" ({where})" if where else "")
            + f" at {overlay.width:.0%} of frame width"
            + (f", {overlay.start_s:g}-{overlay.end_s:g}s"
               if overlay.start_s is not None and overlay.end_s is not None else "")
            + "."
        )
        warnings.append(
            "The tool knows what it drew, not that it is the right mark or "
            "that it is legible at phone size. Check the preview."
        )
        edit.overlays = overlays
        return self.apply(edit, "place_image_overlay", summary, warnings)

    @_tool
    def remove_image_overlay(self, clip_id: str, image: Any = None) -> ToolResult:
        """Take an image overlay off the clip. Omit `image` to remove them all."""
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)

        if not edit.overlays:
            raise ToolError(
                f"{clip_id} has no image overlays to remove. Use "
                f"place_image_overlay to add one."
            )

        name = (image or "").strip() if isinstance(image, str) else ""
        if not name:
            removed = [o.image for o in edit.overlays]
            edit.overlays = []
        else:
            if not any(o.image == name for o in edit.overlays):
                present = ", ".join(sorted({o.image for o in edit.overlays}))
                raise ToolError(
                    f"{clip_id} has no overlay using {name!r}. It currently "
                    f"has: {present}."
                )
            removed = [name]
            edit.overlays = [o for o in edit.overlays if o.image != name]

        summary = f"Removed {', '.join(removed)} from {clip_id}."
        return self.apply(edit, "remove_image_overlay", summary, [])

    def _image_choices(self) -> str:
        """Name the images that ARE available. A bare 'no such file' leaves a
        weak model guessing a second filename; naming them gets a correct
        retry in the same turn."""
        names = sorted(
            p.relative_to(self.campaign_dir).as_posix()
            for base in (self.campaign_dir, self.campaign_dir / "assets")
            if base.is_dir()
            for p in base.iterdir()
            if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES
        )
        if not names:
            return (
                "There are no images in this campaign folder yet -- the user "
                "has to put one there; this tool never fetches images."
            )
        return f"Images in this campaign folder: {', '.join(names)}."

    def _overlay_path(self, name: str) -> Path:
        root = self.campaign_dir.resolve()
        path = (root / name).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            raise ToolError(
                f"{name!r} is outside the campaign folder. {self._image_choices()}"
            ) from None
        if not path.is_file():
            raise ToolError(f"No image named {name!r}. {self._image_choices()}")
        return path

    def _overlay_anchor(
        self, position: Any, path: Path, width: float
    ) -> tuple[float, float]:
        """Turn a named corner into x/y fractions.

        The image's real aspect ratio and the brief's real output size are both
        read here, because a 'bottom' anchor needs the overlay's HEIGHT to sit
        at the bottom rather than hang off the frame -- and height is derived
        from the image, not stored.
        """
        key = _position_key(position)
        if key not in _POSITIONS:
            raise ToolError(
                f"Unknown position {position!r}. Use one of: "
                f"{', '.join(sorted(_POSITIONS))}."
            )
        h_align, v_align = _POSITIONS[key]

        out_w, out_h = target_dimensions(self.brief.required.aspect_ratio)
        ratio = _image_aspect(path)
        height = (width * out_w / ratio) / out_h if ratio else width

        margin = _OVERLAY_MARGIN
        x = {"left": margin, "center": (1 - width) / 2,
             "right": 1 - margin - width}[h_align]
        y = {"top": margin, "center": (1 - height) / 2,
             "bottom": 1 - margin - height}[v_align]
        return max(0.0, min(1.0, x)), max(0.0, min(1.0, y))

    @_tool
    def set_overlays(self, clip_id: str, overlays: list) -> ToolResult:
        """Replace this clip's image overlays and re-render.

        Not in `TOOL_SCHEMAS`: the chat model cannot place a logo by
        describing coordinates any better than the user can drag one, so this
        is driven by the overlay editor on the clip page instead. It is a
        `CampaignSession` method rather than dashboard code so that placing a
        logo goes through the SAME apply() path as every other edit -- render
        from source, re-check compliance in Python, archive the previous
        revision, rewrite the README. A separate render path in the web layer
        would be the one edit whose compliance nobody checked.

        Takes `ImageOverlay` objects or plain dicts; dicts are normalised on
        the way in, because these arrive from a browser drag.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        parsed: list[ImageOverlay] = []
        for item in overlays or []:
            overlay = (item if isinstance(item, ImageOverlay)
                       else ImageOverlay.from_dict(item)).normalised()
            if not overlay.image.strip():
                continue
            path = (self.campaign_dir / overlay.image).resolve()
            try:
                path.relative_to(self.campaign_dir.resolve())
            except ValueError:
                raise ToolError(
                    f"Overlay image {overlay.image!r} is not inside the campaign "
                    f"folder. Put the image in {self.campaign_dir.name} and try again."
                ) from None
            if not path.is_file():
                raise ToolError(
                    f"No image named {overlay.image!r} in the campaign folder. "
                    f"Add the file yourself -- this tool does not fetch images."
                )
            parsed.append(overlay)

        if not parsed and not edit.overlays:
            raise ToolError(
                "There are no overlays to set and none to remove, so nothing "
                "would change. Add an image to the campaign folder first."
            )

        removed = len(edit.overlays) - len(parsed)
        edit.overlays = parsed
        if parsed:
            warnings.append(
                "An overlay is burned into the pixels. The tool knows what it "
                "drew, not that it is the right mark or that it is legible at "
                "phone size -- check the preview."
            )
        summary = (
            f"Set {len(parsed)} image overlay(s) on {clip_id}"
            + (f", removing {removed}" if removed > 0 else "")
            + (f": {', '.join(o.image for o in parsed)}" if parsed else "")
        )
        return self.apply(edit, "set_overlays", summary, warnings)

    @_tool
    def adjust_pacing(self, clip_id: str, cut_frequency: Any) -> ToolResult:
        """Tighten or loosen a clip by moving its out-point.

        `cut_frequency` is 'faster'/'tighter', 'slower'/'looser',
        'much_faster'/'much_slower', or a multiplier (0.8 = 20% shorter).

        Scope, stated plainly: this changes the clip's *length*, snapping to
        speech and shot boundaries. It does not insert internal jump cuts or
        remove dead air mid-clip -- that needs multi-segment assembly, which is
        not built. It will not speed up playback either, because that would
        pitch-shift a REQUIRED audio track.
        """
        clip_id = _normalize_clip_id(clip_id)
        edit = self.edit_for(clip_id)
        warnings: list[str] = []

        if isinstance(cut_frequency, (int, float)):
            factor = float(cut_frequency)
        else:
            key = str(cut_frequency).strip().lower().replace(" ", "_").replace("-", "_")
            if key not in _PACING_FACTORS:
                raise ToolError(
                    f"Unknown pacing {cut_frequency!r}. Use one of: "
                    f"{', '.join(sorted(_PACING_FACTORS))}, or a multiplier "
                    f"like 0.8 (= 20% shorter).\n"
                    f"  -> To land on a SPECIFIC new start/end instead, use "
                    f"recut with real source seconds.\n"
                    f"  -> Removing dead air from the MIDDLE, or changing "
                    f"playback speed, is not built -- say so rather than "
                    f"approximating it by shortening the clip."
                )
            factor = _PACING_FACTORS[key]

        if not 0.1 <= factor <= 5.0:
            raise ToolError(
                f"Pacing multiplier {factor} is out of range (0.1-5.0). "
                f"Use e.g. 0.8 for 20% shorter, 1.25 for 25% longer."
            )

        # A multiplier of 1 is a no-op dressed as an edit: it re-renders the
        # identical window and reports a successful "adjusted pacing" that
        # changed nothing. Caught live -- gpt-oss-120b sent exactly this for
        # "it drags at the end, tighten it up", where the intent was obviously
        # *shorter*. Same reasoning as recut with neither bound: name the right
        # value rather than burning an ffmpeg pass to produce the same file.
        if abs(factor - 1.0) < 1e-9:
            raise ToolError(
                "A pacing multiplier of 1 means 'no change', so nothing would "
                "happen.\n"
                "  -> Shorter: 'tighter'/'faster', 'much_faster', or a "
                "multiplier below 1 (0.8 = 20% shorter).\n"
                "  -> Longer: 'looser'/'slower', 'much_slower', or a "
                "multiplier above 1 (1.25 = 25% longer).\n"
                "  -> To land on a SPECIFIC start/end instead, use recut."
            )

        window = self.brief.required.duration
        old_duration = edit.duration
        target = old_duration * factor
        clamped = window.clamp(target)
        if abs(clamped - target) > 0.01:
            warnings.append(
                f"{target:.2f}s would fall outside the brief's REQUIRED {window} "
                f"window; clamped to {clamped:.2f}s"
            )
        target = clamped

        # Hold the in-point: the hook is the part that earns the view.
        new_end = edit.start + target
        source_len = self.source_duration(edit.source)
        if new_end > source_len:
            warnings.append(
                f"not enough footage after {edit.start:.2f}s to reach "
                f"{target:.2f}s; extending backwards from the in-point instead"
            )
            new_end = source_len
            edit.start = max(0.0, new_end - target)

        points = _boundaries(self.signals.get(str(edit.source)))
        snapped_end = _snap(new_end, points)
        if window.contains(snapped_end - edit.start):
            new_end = snapped_end
        elif points:
            warnings.append(
                "the nearest speech/shot boundary would push the clip outside the "
                "REQUIRED duration window, so the cut was left unsnapped"
            )

        if new_end - edit.start < _MIN_CLIP_S:
            raise ToolError(
                f"That pacing leaves only {new_end - edit.start:.2f}s "
                f"(minimum {_MIN_CLIP_S:g}s)."
            )

        # Clamping to the brief's window, or snapping, can absorb the whole
        # requested change. That is legitimate -- the clip is already at the
        # limit -- but it must not read as "done": a user who asked twice for
        # something shorter deserves to know why it is not getting shorter.
        if abs((new_end - edit.start) - old_duration) < 0.05:
            warnings.append(
                f"this left the length effectively unchanged "
                f"({old_duration:.2f}s): the clip is already at the edge of the "
                f"brief's REQUIRED {window} window, or the nearest speech/shot "
                f"boundary is where it already sits. Ask for a specific "
                f"start/end with recut if you need to move past that."
            )

        edit.end = new_end
        summary = (
            f"Adjusted {clip_id} pacing ({cut_frequency}): "
            f"{old_duration:.2f}s -> {edit.duration:.2f}s."
        )
        return self.apply(edit, "adjust_pacing", summary, warnings)

    @_tool
    def check_requirement_compliance(self, clip_id: str) -> ToolResult:
        """Re-check a clip against the brief's REQUIRED elements. Read-only.

        Runs the same deterministic check every mutating tool runs. It re-probes
        the file on disk; it does not take anyone's word for what the clip
        contains.
        """
        clip_id = _normalize_clip_id(clip_id)
        self.candidate(clip_id)  # raises with the known ids if it is not one
        clip = self.clip_path(clip_id)

        if not clip.is_file():
            raise ToolError(
                f"{clip_id} has not been rendered yet ({clip} does not exist).\n"
                f"  -> Run `python clipper.py run {self.campaign_dir}` first."
            )

        report, quality = self.verify(clip_id)
        violations = [r.element for r in report.failures]
        edit = self.state.get(clip_id)

        if violations:
            message = (
                f"{clip_id} VIOLATES {len(violations)} REQUIRED element(s): "
                f"{', '.join(violations)}. Submitting it risks rejection."
            )
        else:
            message = (
                f"{clip_id} satisfies every REQUIRED element that can be verified "
                f"from the file ({report.summary()})."
            )

        return ToolResult(
            ok=True,
            tool="check_requirement_compliance",
            message=message,
            clip_id=clip_id,
            data={
                "clip_file": str(clip),
                "revision": edit.revision if edit else 0,
                "settings": edit.describe() if edit else "unedited (as generated)",
                "manual_items": [r.element for r in report.manual],
                "quality": quality.to_dict() if quality else None,
            },
            compliance=report.to_dict(),
            violations=violations,
        )


# --------------------------------------------------------------------------
# Module-level convenience wrappers
# --------------------------------------------------------------------------
#
# The chat server holds a CampaignSession per conversation. These exist for
# one-off calls, tests, and the CLI.


def open_campaign(campaign_dir: Path) -> CampaignSession:
    """Load a campaign. Raises ToolError -- the wrappers below convert it."""
    return CampaignSession(Path(campaign_dir))


@_tool
def recut(campaign_dir: Path, clip_id: str, start: Optional[float] = None,
          end: Optional[float] = None, snap: bool = True) -> ToolResult:
    return open_campaign(campaign_dir).recut(clip_id, start, end, snap)


@_tool
def list_alternate_moments(campaign_dir: Path, limit: Optional[int] = None) -> ToolResult:
    return open_campaign(campaign_dir).list_alternate_moments(limit)


@_tool
def update_captions(campaign_dir: Path, clip_id: str, **kwargs) -> ToolResult:
    return open_campaign(campaign_dir).update_captions(clip_id, **kwargs)


@_tool
def update_audio(campaign_dir: Path, clip_id: str, source_track: str) -> ToolResult:
    return open_campaign(campaign_dir).update_audio(clip_id, source_track)


@_tool
def set_framing(campaign_dir: Path, clip_id: str, mode: str) -> ToolResult:
    return open_campaign(campaign_dir).set_framing(clip_id, mode)


@_tool
def adjust_pacing(campaign_dir: Path, clip_id: str, cut_frequency: Any) -> ToolResult:
    return open_campaign(campaign_dir).adjust_pacing(clip_id, cut_frequency)


@_tool
def check_requirement_compliance(campaign_dir: Path, clip_id: str) -> ToolResult:
    return open_campaign(campaign_dir).check_requirement_compliance(clip_id)


# --------------------------------------------------------------------------
# Anthropic tool schemas
# --------------------------------------------------------------------------
#
# Kept next to the implementations so the two cannot drift. The chat layer
# passes these straight to the Messages API as `tools`.

TOOL_SCHEMAS: list[dict] = [
    {
        "name": "recut",
        "description": (
            "Move WHERE in the source footage a clip starts and ends. Use for "
            "'start it on the laugh', 'begin at 0:42', 'start a bit earlier/"
            "later', 'cut the first few seconds', 'it starts too soon', 'trim "
            "the intro', 'end before he turns around'. Times are absolute "
            "seconds within the source file, so you must know a real timestamp "
            "-- call list_alternate_moments if you do not. NOT for: the "
            "picture being cut off at the sides (set_framing), overall length "
            "with no specific moment in mind (adjust_pacing), or removing a "
            "chunk from the middle (not built)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string", "description": "e.g. 'candidate_01'"},
                "start": {"type": "number", "description": "New in-point in source seconds. Omit to keep."},
                "end": {"type": "number", "description": "New out-point in source seconds. Omit to keep."},
                "snap": {
                    "type": "boolean",
                    "description": "Snap the cut to a nearby shot change or speech boundary. Default true.",
                },
            },
            "required": ["clip_id"],
        },
    },
    {
        "name": "list_alternate_moments",
        "description": (
            "Read the CURRENT STATE of every clip in this campaign, plus every "
            "scored alternate moment and why each was picked. Returns each "
            "clip's `current_settings` -- its in/out points, framing mode "
            "(crop vs pad), caption preset and audio track -- so this is how "
            "you answer ANY 'what is this clip set to right now', 'which "
            "framing is it using', 'how long is it', 'what did we change' "
            "question. Also use for 'show me something different', 'what else "
            "is there', 'is there a better hook', 'what are my options', and "
            "call it FIRST whenever you need a real timestamp and do not have "
            "one -- it is the only way to get true source times without "
            "guessing. Read-only: it never changes a clip, so prefer it over "
            "assuming, and never say you cannot look something up before "
            "trying it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Return only the top N by score."}
            },
        },
    },
    {
        "name": "update_captions",
        "description": (
            "Change the burned-in text: wording, size, colour, position, "
            "timing, or on/off. Use for 'bigger/smaller captions', 'move the "
            "text up or down', 'captions are half a second late/early', 'wrong "
            "words', 'it says the brand name wrong', 'the subtitles sit behind "
            "the TikTok buttons', 'no captions', 'add a headline'. Pass at "
            "least one of text/style/timing/enabled. NOT for: an IMAGE or logo "
            "overlay (that is place_image_overlay), or text being cut off at the frame edges "
            "because the source is landscape (that is set_framing)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string"},
                "text": {
                    "type": "string",
                    "description": "Replace transcript captions with this wording, paced across the clip.",
                },
                "style": {
                    "description": (
                        "Preset name (default, bold_punch, boxed, minimal, top) or an "
                        "object of overrides such as {\"font_size\": 96}."
                    ),
                    "type": ["string", "object"],
                },
                "timing": {
                    "type": "number",
                    "description": "Shift every speech cue by this many seconds (+ = later).",
                },
                "enabled": {"type": "boolean", "description": "Turn burned captions on or off."},
            },
            "required": ["clip_id"],
        },
    },
    {
        "name": "update_audio",
        "description": (
            "Choose WHICH audio track the clip uses: 'brief' (whatever the "
            "brief requires), 'source' (the footage's own audio), or the "
            "filename of an audio file the user has already put in the "
            "campaign folder. Use for 'use the original game audio', 'put the "
            "required song back', 'use my-track.mp3'. It cannot mute a clip, "
            "mix two tracks, or change volume, and it NEVER downloads or "
            "fetches audio -- if a file is not already in the folder, say so "
            "and let the user add it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string"},
                "source_track": {"type": "string", "description": "'brief', 'source', or a filename."},
            },
            "required": ["clip_id", "source_track"],
        },
    },
    {
        "name": "place_image_overlay",
        "description": (
            "Put an IMAGE on the video -- a logo, a brand mark, a badge, a "
            "watermark -- or move/resize one already there. Use for 'add the "
            "logo', 'put the brand mark in the corner', 'the logo needs to be "
            "bigger', 'move the watermark to the other side', 'the brief says "
            "the logo must be on screen'. Calling it again for the SAME image "
            "updates that overlay instead of adding a second copy, and any "
            "argument you leave out keeps its current value. The image must "
            "already be in the campaign folder -- this tool never fetches "
            "images, and the error will list what is actually there. NOT for: "
            "burned TEXT or subtitles (update_captions), a logo in the FOOTAGE "
            "being cut off at the frame edge (set_framing, mode='fit'), or "
            "changing the frame size (not available -- it is a REQUIRED brief "
            "element)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string", "description": "e.g. 'candidate_01'"},
                "image": {
                    "type": "string",
                    "description": (
                        "Filename of an image in the campaign folder, e.g. "
                        "'logo.png'. Ask the user if you do not know it."
                    ),
                },
                "position": {
                    "type": "string",
                    "enum": sorted(_POSITIONS),
                    "description": (
                        "Where in the frame. Omit to keep an existing "
                        "overlay's position; defaults to top_left for a new one."
                    ),
                },
                "size": {
                    "description": (
                        "'small', 'medium' or 'large', or a width as a "
                        "percentage of the frame (e.g. 25). Omit to keep."
                    ),
                    "type": ["string", "number"],
                },
                "opacity": {
                    "type": "number",
                    "description": "0 to 1. Omit to keep (new overlays are fully opaque).",
                },
                "start_s": {
                    "type": "number",
                    "description": (
                        "Show it from this many seconds into the CLIP. Omit for "
                        "the whole clip."
                    ),
                },
                "end_s": {
                    "type": "number",
                    "description": "Hide it after this many seconds into the CLIP.",
                },
            },
            "required": ["clip_id", "image"],
        },
    },
    {
        "name": "remove_image_overlay",
        "description": (
            "Take an image overlay off the clip. Use for 'remove the logo', "
            "'take the watermark off', 'get rid of the badge'. Omit `image` to "
            "remove every overlay on the clip. NOT for turning off burned "
            "captions or subtitles -- that is update_captions(enabled=false)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string", "description": "e.g. 'candidate_01'"},
                "image": {
                    "type": "string",
                    "description": (
                        "Filename of the overlay to remove. Omit to remove all "
                        "of them."
                    ),
                },
            },
            "required": ["clip_id"],
        },
    },
    {
        "name": "set_framing",
        "description": (
            "Fix a clip whose picture is cut off at the left and right edges. "
            "The source is reframed to the brief's required aspect ratio; this "
            "chooses how. 'crop' fills the frame and loses the side edges "
            "(default). 'fit' keeps the whole source frame, letterboxed over a "
            "blurred background. Use 'fit' for 'the end screen text is cut "
            "off', 'the logo is chopped', 'part of the picture is missing at "
            "the sides', 'it was landscape and now it's cropped too tight'. "
            "Does NOT change the output aspect ratio, which stays exactly what "
            "the brief REQUIRES, and does NOT move or resize burned captions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string", "description": "e.g. 'candidate_01'"},
                "mode": {
                    "type": "string",
                    "description": (
                        "'fit' to keep the whole frame (letterboxed), or 'crop' "
                        "to fill the frame and lose the side edges."
                    ),
                },
            },
            "required": ["clip_id", "mode"],
        },
    },
    {
        "name": "adjust_pacing",
        "description": (
            "Make a clip shorter or longer by moving its out-point, snapped to "
            "speech and shot boundaries. Use for 'tighten it up', 'let it breathe', "
            "'it drags at the end', 'too long', 'too short', 'make it punchier', "
            "'trim a couple of seconds' -- i.e. length changes where the user has "
            "not named a specific new moment. If they DID name one ('start at "
            "0:42'), use recut instead. "
            "Does NOT add internal jump cuts or change playback speed."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "clip_id": {"type": "string"},
                "cut_frequency": {
                    "description": (
                        "'faster', 'tighter', 'slower', 'looser', 'much_faster', "
                        "'much_slower', or a multiplier like 0.8."
                    ),
                    "type": ["string", "number"],
                },
            },
            "required": ["clip_id", "cut_frequency"],
        },
    },
    {
        "name": "check_requirement_compliance",
        "description": (
            "Re-check a clip against the brief's REQUIRED elements by re-probing "
            "the file. Read-only. Runs automatically after every edit, so call it "
            "only when the user explicitly asks whether a clip is compliant."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"clip_id": {"type": "string"}},
            "required": ["clip_id"],
        },
    },
]
