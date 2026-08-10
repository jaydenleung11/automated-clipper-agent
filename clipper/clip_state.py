"""Per-clip edit state for the chat refinement layer.

A chat conversation mutates a clip over many turns ("shorter", "start on the
laugh", "bigger captions"). Each turn re-renders from the *source* using the
accumulated state rather than re-encoding the previous render, so quality never
degrades across a long conversation and any single field can be changed
independently.

State lives in `output/clip_state.json` beside the clips it describes. It is
plain JSON on purpose: when a clip looks wrong you can read exactly what was
asked for, and the edit history says which chat turn asked for it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import Candidate, Segment

STATE_NAME = "clip_state.json"
_FORMAT_VERSION = 1

# Audio selection sentinels. Anything else is a filename in the campaign folder.
AUDIO_BRIEF = "brief"  # whatever the brief mandates (the default)
AUDIO_SOURCE = "source"  # force the source footage's own audio


@dataclass
class EditRecord:
    """One mutation, for the clip README and for answering 'why is it like this'."""

    at: str
    tool: str
    summary: str
    # REQUIRED element names this edit left violated, if any.
    violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "at": self.at,
            "tool": self.tool,
            "summary": self.summary,
            "violations": self.violations,
        }

    @staticmethod
    def from_dict(d: dict) -> "EditRecord":
        return EditRecord(
            at=d.get("at", ""),
            tool=d.get("tool", ""),
            summary=d.get("summary", ""),
            violations=list(d.get("violations", [])),
        )


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass
class ImageOverlay:
    """One image burned into the frame -- a logo, a badge, an end card.

    GEOMETRY IS NORMALISED (0..1 of the output frame), never pixels. The
    editor places the box over an HTML video element whose on-screen size is
    whatever the browser felt like, and the render targets 1080x1920; pixels
    would mean those two disagree the moment the panel is resized or the brief
    changes aspect ratio. Fractions are the only representation both ends can
    honour.

    HEIGHT IS DERIVED, not stored. A logo stretched to a box of the wrong
    aspect is a defaced trademark, and it is the single most likely way this
    feature produces something a campaign rejects -- so the width is the only
    size the user sets and the image's own ratio fixes the rest. `-1` in the
    scale filter is what actually enforces it at render time.

    `start_s` / `end_s` are offsets from the START OF THE CLIP, not the source
    timeline, because that is what the user is looking at when they place it.
    """

    image: str                      # filename inside the campaign folder
    x: float = 0.04                 # left edge, fraction of frame width
    y: float = 0.04                 # top edge, fraction of frame height
    width: float = 0.22             # fraction of frame width
    opacity: float = 1.0
    start_s: Optional[float] = None
    end_s: Optional[float] = None

    def normalised(self) -> "ImageOverlay":
        """Clamp into frame. Placement is user input and arrives from a
        browser drag, so it is not trusted to be in range."""
        width = max(0.01, min(1.0, float(self.width)))
        return replace(
            self,
            x=_clamp01(self.x),
            y=_clamp01(self.y),
            width=width,
            opacity=_clamp01(self.opacity),
        )

    def to_dict(self) -> dict:
        return {
            "image": self.image,
            "x": round(self.x, 4),
            "y": round(self.y, 4),
            "width": round(self.width, 4),
            "opacity": round(self.opacity, 3),
            "start_s": None if self.start_s is None else round(self.start_s, 3),
            "end_s": None if self.end_s is None else round(self.end_s, 3),
        }

    @staticmethod
    def from_dict(d: dict) -> "ImageOverlay":
        def num(key, default):
            try:
                return float(d.get(key, default))
            except (TypeError, ValueError):
                return default

        start = d.get("start_s")
        end = d.get("end_s")
        return ImageOverlay(
            image=str(d.get("image", "")),
            x=num("x", 0.04),
            y=num("y", 0.04),
            width=num("width", 0.22),
            opacity=num("opacity", 1.0),
            start_s=None if start is None else float(start),
            end_s=None if end is None else float(end),
        ).normalised()


@dataclass
class ClipEdit:
    """The full, re-renderable description of one clip's current version."""

    clip_id: str
    source: Path
    start: float
    end: float
    reframe_mode: str = "crop"
    # None = decide from the style profile and the brief, as the batch run does.
    burn_captions: Optional[bool] = None
    caption_preset: str = "default"
    # Field-level overrides applied on top of the preset (e.g. {"font_size": 96}).
    caption_overrides: dict = field(default_factory=dict)
    # Replaces transcript-derived captions with this text, chunked across the clip.
    caption_text: Optional[str] = None
    # Shifts every speech cue by this many seconds (+ = later).
    caption_offset_s: float = 0.0
    audio_track: str = AUDIO_BRIEF
    # Images burned into the frame, painted in list order (last on top).
    overlays: list[ImageOverlay] = field(default_factory=list)
    revision: int = 0
    history: list[EditRecord] = field(default_factory=list)

    # What the renderer reported about the last render of this clip. Compliance
    # re-probes the file for everything measurable; these two are the facts a
    # video file cannot reveal (which source an audio track came from, whether
    # burned pixels are the brief's mandated text). Persisting them lets a
    # later read-only check say "not burned" instead of "unknown" -- same
    # provenance as the in-memory claim, just durable.
    last_required_text_burned: Optional[bool] = None
    last_audio_source: Optional[str] = None

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def segment(self) -> Segment:
        return Segment(self.start, self.end)

    def to_dict(self) -> dict:
        return {
            "clip_id": self.clip_id,
            "source": str(self.source),
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "reframe_mode": self.reframe_mode,
            "burn_captions": self.burn_captions,
            "caption_preset": self.caption_preset,
            "caption_overrides": self.caption_overrides,
            "caption_text": self.caption_text,
            "caption_offset_s": round(self.caption_offset_s, 3),
            "audio_track": self.audio_track,
            "overlays": [o.to_dict() for o in self.overlays],
            "revision": self.revision,
            "history": [h.to_dict() for h in self.history],
            "last_required_text_burned": self.last_required_text_burned,
            "last_audio_source": self.last_audio_source,
        }

    @staticmethod
    def from_dict(d: dict) -> "ClipEdit":
        return ClipEdit(
            clip_id=d["clip_id"],
            source=Path(d["source"]),
            start=float(d["start"]),
            end=float(d["end"]),
            reframe_mode=d.get("reframe_mode", "crop"),
            burn_captions=d.get("burn_captions"),
            caption_preset=d.get("caption_preset", "default"),
            caption_overrides=dict(d.get("caption_overrides", {})),
            caption_text=d.get("caption_text"),
            caption_offset_s=float(d.get("caption_offset_s", 0.0)),
            audio_track=d.get("audio_track", AUDIO_BRIEF),
            overlays=[ImageOverlay.from_dict(o) for o in d.get("overlays", [])],
            revision=int(d.get("revision", 0)),
            history=[EditRecord.from_dict(h) for h in d.get("history", [])],
            last_required_text_burned=d.get("last_required_text_burned"),
            last_audio_source=d.get("last_audio_source"),
        )

    @staticmethod
    def from_candidate(candidate: Candidate) -> "ClipEdit":
        """Seed state from the batch run's pick -- the version already on disk."""
        return ClipEdit(
            clip_id=candidate.slug(),
            source=Path(candidate.source),
            start=candidate.segment.start,
            end=candidate.segment.end,
        )

    def record(self, tool: str, summary: str, violations: Optional[list[str]] = None) -> None:
        self.revision += 1
        self.history.append(
            EditRecord(
                at=datetime.now().astimezone().isoformat(timespec="seconds"),
                tool=tool,
                summary=summary,
                violations=list(violations or []),
            )
        )

    def describe(self) -> str:
        """One-line summary of the current settings, for chat replies."""
        bits = [f"{self.start:.2f}-{self.end:.2f}s ({self.duration:.2f}s)"]
        bits.append(f"reframe={self.reframe_mode}")
        if self.burn_captions is False:
            bits.append("captions=off")
        else:
            cap = f"captions={self.caption_preset}"
            if self.caption_text:
                cap += "+custom-text"
            if abs(self.caption_offset_s) > 1e-6:
                cap += f"{self.caption_offset_s:+.2f}s"
            bits.append(cap)
        bits.append(f"audio={self.audio_track}")
        return ", ".join(bits)


class ClipStateStore:
    """Loads and saves every clip's edit state for one campaign."""

    def __init__(self, path: Path, edits: Optional[dict[str, ClipEdit]] = None):
        self.path = path
        self.edits: dict[str, ClipEdit] = edits or {}
        self.load_note: Optional[str] = None

    @classmethod
    def load(cls, output_dir: Path) -> "ClipStateStore":
        path = output_dir / STATE_NAME
        store = cls(path)
        if not path.is_file():
            return store

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            store.load_note = f"{STATE_NAME} could not be read ({exc}); starting fresh."
            return store

        if payload.get("format_version") != _FORMAT_VERSION:
            store.load_note = (
                f"{STATE_NAME} was written by a different version "
                f"({payload.get('format_version')!r}); starting fresh."
            )
            return store

        for clip_id, item in (payload.get("clips") or {}).items():
            try:
                store.edits[clip_id] = ClipEdit.from_dict(item)
            except (KeyError, TypeError, ValueError) as exc:
                store.load_note = f"{STATE_NAME} entry {clip_id!r} is malformed ({exc}); skipped."
        return store

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": _FORMAT_VERSION,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "clips": {k: v.to_dict() for k, v in sorted(self.edits.items())},
        }
        # Write-then-replace: a crash mid-write must not destroy known state.
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        return self.path

    def get(self, clip_id: str) -> Optional[ClipEdit]:
        return self.edits.get(clip_id)

    def put(self, edit: ClipEdit) -> None:
        self.edits[edit.clip_id] = edit

    def copy_of(self, clip_id: str) -> Optional[ClipEdit]:
        """A detached copy, so a failed render cannot leave state half-applied."""
        edit = self.edits.get(clip_id)
        if edit is None:
            return None
        return replace(
            edit,
            caption_overrides=dict(edit.caption_overrides),
            history=list(edit.history),
        )
