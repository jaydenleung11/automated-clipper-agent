"""Parser and validator for campaign `brief.md` files.

Parsing philosophy
------------------
The brief is the contract. Anything under "REQUIRED elements" is
non-negotiable, so this module never guesses at a missing required value --
it records an `Issue` and lets the caller refuse to run.

One subtlety worth knowing: the shipped template uses parenthesised hints,
e.g. `- **Required format/aspect ratio:** (e.g. 9:16, 1:1)`. A value that is
*entirely* wrapped in parentheses is treated as an unfilled placeholder, not
as data. That is what stops a half-filled template from silently producing
clips cut to the literal string "e.g. 9:16, 1:1".
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional

from .errors import BriefError, IssueList
from .models import (
    AspectRatio,
    Brief,
    ChecklistItem,
    CreativeGuidance,
    DurationRange,
    RequiredElements,
    StyleReference,
    VERTICAL_9_16,
)

# --------------------------------------------------------------------------
# Low-level markdown structure
# --------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
_FIELD_RE = re.compile(r"^\s*[-*]\s+\*\*(?P<label>[^*]+?):?\*\*:?\s*(?P<value>.*)$")
_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[(?P<mark>[ xX])\]\s*(?P<text>.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(?P<text>.*)$")
_BULLET_RE = re.compile(r"^\s*[-*]\s+")
_HR_RE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# Values that mean "the author deliberately said there is nothing here".
_EXPLICIT_NONE = {
    "none",
    "n/a",
    "na",
    "not applicable",
    "nothing",
    "no",
    "-",
    "--",
}


def _normalize_key(label: str) -> str:
    """'Required format/aspect ratio' -> 'required_format_aspect_ratio'."""
    key = label.strip().lower()
    key = re.sub(r"[^a-z0-9]+", "_", key)
    return key.strip("_")


def _wrapped_in_parens(value: str) -> bool:
    """True when a single outer '(' ... ')' pair encloses the whole string.

    Balance-scanned rather than counted, so nested hints like
    `(filename(s) in this folder)` are still recognised as one wrapper.
    """
    v = value.strip()
    if len(v) < 2 or not v.startswith("(") or not v.endswith(")"):
        return False
    depth = 0
    for i, ch in enumerate(v):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i == len(v) - 1  # outer pair closes only at the very end
            if depth < 0:
                return False
    return False


def _is_placeholder(value: str) -> bool:
    """True when the template hint was left in place instead of a real value."""
    v = value.strip()
    if not v:
        return True
    # Entirely parenthesised -> still the template's own hint text.
    if _wrapped_in_parens(v):
        return True
    if v.lower() in {"todo", "tbd", "fill in", "xxx"}:
        return True
    return False


def _is_explicit_none(value: str) -> bool:
    v = value.strip().lower().rstrip(".")
    if v in _EXPLICIT_NONE:
        return True
    # "none specified - use source audio" and similar.
    return v.startswith("none specified") or v.startswith("none ")


# Phrases meaning "use whatever audio is already in the supplied footage" --
# the author is still stating a requirement (no added music/SFX/voiceover),
# just not naming an external track to go fetch. Distinct from
# _is_explicit_none: these briefs DO fill in the Audio field, often at length
# ("only the audio from the official ... content assets"), so treating that
# text as a literal filename to search for turned a same-file audio
# requirement into a hard rejection.
_SOURCE_AUDIO_PHRASES = (
    "source audio",
    "source footage",
    "source video",
    "original audio",
    "original game audio",
    "in-game audio",
    "in game audio",
    "own audio",
    "content asset",
    "no added music",
    "no added audio",
    "no music",
)


def _is_source_audio_phrase(value: str) -> bool:
    v = value.strip().lower()
    return any(phrase in v for phrase in _SOURCE_AUDIO_PHRASES)


def _strip_trailing_hint(value: str) -> str:
    """Drop a trailing parenthesised hint the author wrote around real data.

    `9:16 (vertical)` -> `9:16`, but `(e.g. 9:16, 1:1)` is handled earlier by
    `_is_placeholder` and never reaches here.
    """
    return re.sub(r"\s*\([^()]*\)\s*$", "", value).strip()


class Section:
    """One `##` block of the brief."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.key = _normalize_key(title)
        self.fields: dict[str, str] = {}
        self.field_labels: dict[str, str] = {}
        self.checkboxes: list[ChecklistItem] = []
        self.quotes: list[str] = []
        self.lines: list[str] = []

    def get(self, *substrings: str) -> Optional[str]:
        """Fetch a field whose normalized key contains every substring.

        Substring matching (rather than exact keys) means small wording edits
        to the template -- 'Required hashtags' vs 'Required hashtags/tags' --
        do not break parsing.
        """
        for key, value in self.fields.items():
            if all(s in key for s in substrings):
                return value
        return None

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Section {self.title!r} fields={list(self.fields)}>"


def _split_sections(text: str) -> tuple[Optional[str], list[Section]]:
    """Split the document into `##` sections, capturing fields in each."""
    text = _HTML_COMMENT_RE.sub("", text)
    doc_title: Optional[str] = None
    sections: list[Section] = []
    current = Section("__preamble__")
    pending_key: Optional[str] = None

    for raw_line in text.splitlines():
        line = raw_line.rstrip()

        if _HR_RE.match(line):
            pending_key = None
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2)
            if level == 1 and doc_title is None:
                doc_title = title
                pending_key = None
                continue
            sections.append(current)
            current = Section(title)
            pending_key = None
            continue

        current.lines.append(line)

        checkbox = _CHECKBOX_RE.match(line)
        if checkbox:
            current.checkboxes.append(
                ChecklistItem(
                    text=checkbox.group("text").strip(),
                    checked=checkbox.group("mark").lower() == "x",
                )
            )
            pending_key = None
            continue

        quote = _QUOTE_RE.match(line)
        if quote:
            current.quotes.append(quote.group("text").strip())
            pending_key = None
            continue

        field = _FIELD_RE.match(line)
        if field:
            key = _normalize_key(field.group("label"))
            current.fields[key] = field.group("value").strip()
            current.field_labels[key] = field.group("label").strip()
            pending_key = key
            continue

        # Continuation of the previous field: an indented, non-bullet line.
        if pending_key and line.strip() and not _BULLET_RE.match(line):
            if raw_line.startswith((" ", "\t")):
                current.fields[pending_key] = (
                    current.fields[pending_key] + "\n" + line.strip()
                ).strip()
                continue
        if not line.strip():
            pending_key = None

    sections.append(current)
    return doc_title, sections


def _find_section(sections: Iterable[Section], *substrings: str) -> Optional[Section]:
    for section in sections:
        if all(s in section.key for s in substrings):
            return section
    return None


# --------------------------------------------------------------------------
# Typed value parsers
# --------------------------------------------------------------------------


def parse_aspect_ratio(value: str) -> Optional[AspectRatio]:
    """Accept '9:16', '9x16', '9 / 16', 'vertical', 'square'."""
    v = _strip_trailing_hint(value).lower()
    match = re.search(r"(\d{1,2})\s*[:x/]\s*(\d{1,2})", v)
    if match:
        w, h = int(match.group(1)), int(match.group(2))
        if w > 0 and h > 0:
            return AspectRatio(w, h)
    if "vertical" in v or "portrait" in v:
        return VERTICAL_9_16
    if "square" in v:
        return AspectRatio(1, 1)
    if "horizontal" in v or "landscape" in v or "widescreen" in v:
        return AspectRatio(16, 9)
    return None


_DUR_UNIT = r"(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes)?"


def _to_seconds(number: str, unit: str) -> float:
    n = float(number)
    if unit and unit.startswith("m"):
        return n * 60
    return n


def parse_duration(value: str) -> Optional[DurationRange]:
    """Accept '15-60s', 'min 15s max 60s', 'under 60 seconds', '30s', '1:00'."""
    v = _strip_trailing_hint(value).lower().replace("–", "-").replace("—", "-")
    if not v:
        return None

    # mm:ss - mm:ss
    clock = re.findall(r"(\d{1,2}):(\d{2})", v)
    if len(clock) >= 2:
        lo = int(clock[0][0]) * 60 + int(clock[0][1])
        hi = int(clock[1][0]) * 60 + int(clock[1][1])
        if 0 < lo <= hi:
            return DurationRange(float(lo), float(hi))

    # explicit min ... max ...
    lo_m = re.search(rf"min(?:imum)?\D{{0,4}}(\d+(?:\.\d+)?)\s*({_DUR_UNIT})", v)
    hi_m = re.search(rf"max(?:imum)?\D{{0,4}}(\d+(?:\.\d+)?)\s*({_DUR_UNIT})", v)
    if lo_m and hi_m:
        lo = _to_seconds(lo_m.group(1), lo_m.group(2))
        hi = _to_seconds(hi_m.group(1), hi_m.group(2))
        if 0 < lo <= hi:
            return DurationRange(lo, hi)

    # range: 15-60s / 15 to 60 seconds
    rng = re.search(
        rf"(\d+(?:\.\d+)?)\s*({_DUR_UNIT})\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s*({_DUR_UNIT})", v
    )
    if rng:
        unit_lo = rng.group(2) or rng.group(4)
        lo = _to_seconds(rng.group(1), unit_lo)
        hi = _to_seconds(rng.group(3), rng.group(4) or unit_lo)
        if 0 < lo <= hi:
            return DurationRange(lo, hi)

    # one-sided: "under 60s" / "max 60s" / "no longer than 60 seconds"
    upper = re.search(
        rf"(?:under|below|less than|no longer than|up to|max(?:imum)?|<=?)\D{{0,4}}"
        rf"(\d+(?:\.\d+)?)\s*({_DUR_UNIT})",
        v,
    )
    if upper:
        hi = _to_seconds(upper.group(1), upper.group(2))
        if hi > 0:
            return DurationRange(min(5.0, hi), hi)

    lower = re.search(
        rf"(?:over|above|at least|more than|min(?:imum)?|>=?)\D{{0,4}}"
        rf"(\d+(?:\.\d+)?)\s*({_DUR_UNIT})",
        v,
    )
    if lower:
        lo = _to_seconds(lower.group(1), lower.group(2))
        if lo > 0:
            return DurationRange(lo, lo * 2)

    # bare single number -> treat as a target, +/- 20%
    single = re.fullmatch(rf"\s*(\d+(?:\.\d+)?)\s*({_DUR_UNIT})\s*", v)
    if single:
        target = _to_seconds(single.group(1), single.group(2))
        if target > 0:
            return DurationRange(target * 0.8, target * 1.2)

    return None


def parse_hashtags(value: str) -> tuple[list[str], list[str]]:
    """Return (hashtags, mentions), order-preserving and de-duplicated."""
    hashtags: list[str] = []
    mentions: list[str] = []
    for tag in re.findall(r"#([A-Za-z0-9_]+)", value):
        t = "#" + tag
        if t.lower() not in {h.lower() for h in hashtags}:
            hashtags.append(t)
    for mention in re.findall(r"@([A-Za-z0-9_.]+)", value):
        m = "@" + mention.rstrip(".")
        if m.lower() not in {x.lower() for x in mentions}:
            mentions.append(m)
    return hashtags, mentions


def parse_candidate_count(value: str, default: int = 4) -> int:
    """'3-5' -> 5 (generate the top end, user picks). '4' -> 4."""
    v = _strip_trailing_hint(value).replace("–", "-")
    rng = re.search(r"(\d+)\s*-\s*(\d+)", v)
    if rng:
        return max(int(rng.group(1)), int(rng.group(2)))
    single = re.search(r"(\d+)", v)
    if single:
        n = int(single.group(1))
        if n > 0:
            return n
    return default


def parse_platforms(value: str) -> list[str]:
    """Split 'TikTok / IG Reels, YT Shorts' into canonical platform names."""
    canonical = {
        "tiktok": "TikTok",
        "tik tok": "TikTok",
        "ig": "Instagram Reels",
        "instagram": "Instagram Reels",
        "reels": "Instagram Reels",
        "ig reels": "Instagram Reels",
        "instagram reels": "Instagram Reels",
        "yt": "YouTube Shorts",
        "youtube": "YouTube Shorts",
        "shorts": "YouTube Shorts",
        "yt shorts": "YouTube Shorts",
        "youtube shorts": "YouTube Shorts",
    }
    parts = [p.strip() for p in re.split(r"[/,;\n]| and ", value) if p.strip()]
    out: list[str] = []
    for part in parts:
        name = canonical.get(part.lower(), part)
        if name not in out:
            out.append(name)
    return out


# --------------------------------------------------------------------------
# Source file resolution
# --------------------------------------------------------------------------

_MEDIA_EXTS = {
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpg", ".mpeg", ".ts",
    ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg",
}


def _resolve_sources(raw: str, campaign_dir: Path, issues: IssueList) -> list[Path]:
    """Turn the brief's filename list into real, existing paths."""
    resolved: list[Path] = []
    entries = [e.strip().strip("`\"'") for e in re.split(r"[,\n]", raw) if e.strip()]

    for entry in entries:
        entry = _strip_trailing_hint(entry) or entry
        if any(ch in entry for ch in "*?["):
            matches = sorted(campaign_dir.glob(entry))
            if not matches:
                issues.error(
                    "Source footage",
                    f"pattern '{entry}' matched no files in the campaign folder",
                    f"Checked: {campaign_dir}",
                )
            resolved.extend(matches)
            continue

        path = (campaign_dir / entry).resolve()
        try:
            path.relative_to(campaign_dir.resolve())
        except ValueError:
            issues.error(
                "Source footage",
                f"'{entry}' resolves outside the campaign folder",
                "Source files must live inside the campaign folder you supplied.",
            )
            continue

        if not path.exists():
            issues.error(
                "Source footage",
                f"file '{entry}' is listed in the brief but not present",
                f"Expected at: {path}",
            )
            continue
        if path.stat().st_size == 0:
            issues.error("Source footage", f"file '{entry}' is empty (0 bytes)")
            continue
        resolved.append(path)

    # De-duplicate, preserve order.
    seen: set[Path] = set()
    unique = [p for p in resolved if not (p in seen or seen.add(p))]

    for path in unique:
        if path.suffix.lower() not in _MEDIA_EXTS:
            issues.warn(
                "Source footage",
                f"'{path.name}' has an unrecognised media extension",
                "It will still be probed with ffprobe, but check this is the right file.",
            )
    return unique


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def parse_brief(campaign_dir: Path) -> tuple[Optional[Brief], IssueList]:
    """Parse and validate `<campaign_dir>/brief.md`.

    Returns `(brief, issues)`. `brief` is None only when the file is missing or
    unreadable; otherwise inspect `issues.has_errors` before using it.
    """
    issues = IssueList()
    campaign_dir = Path(campaign_dir)
    brief_path = campaign_dir / "brief.md"

    if not campaign_dir.is_dir():
        raise BriefError(f"Campaign folder does not exist: {campaign_dir}")
    if not brief_path.is_file():
        raise BriefError(
            f"No brief.md found in {campaign_dir}\n"
            f"  -> Copy campaigns/_template/brief.md into the folder and fill it in."
        )

    try:
        text = brief_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise BriefError(f"brief.md is not valid UTF-8 ({exc}). Re-save it as UTF-8.") from exc

    if not text.strip():
        raise BriefError(f"brief.md is empty: {brief_path}")

    _, sections = _split_sections(text)

    basics = _find_section(sections, "basics")
    required_sec = _find_section(sections, "required")
    creative_sec = _find_section(sections, "creative")
    style_sec = _find_section(sections, "style")
    quality_sec = _find_section(sections, "quality")
    notes_sec = _find_section(sections, "notes")

    if required_sec is None:
        issues.error(
            "brief.md structure",
            "no '## REQUIRED elements' section found",
            "The tool cannot verify brief compliance without it. "
            "Start from campaigns/_template/brief.md.",
        )

    def field_of(section: Optional[Section], *subs: str) -> Optional[str]:
        if section is None:
            return None
        value = section.get(*subs)
        if value is None or _is_placeholder(value):
            return None
        return value.strip()

    # ---- Basics ----------------------------------------------------------
    campaign_name = field_of(basics, "campaign", "name")
    if not campaign_name:
        campaign_name = campaign_dir.name
        issues.warn(
            "Campaign name",
            "not filled in; falling back to the folder name",
            f"Using '{campaign_name}'.",
        )

    source_platform = field_of(basics, "source", "platform")
    target_raw = field_of(basics, "target", "platform")
    target_platforms = parse_platforms(target_raw) if target_raw else []

    # platform.txt overrides/supplements the brief.
    platform_file = campaign_dir / "platform.txt"
    if platform_file.is_file():
        extra = parse_platforms(platform_file.read_text(encoding="utf-8"))
        for p in extra:
            if p not in target_platforms:
                target_platforms.append(p)
    if not target_platforms:
        issues.warn(
            "Target platform",
            "no target platform specified in brief.md or platform.txt",
            "Platform affects safe-area and duration assumptions for captions.",
        )

    payout = field_of(basics, "payout")

    sources_raw = field_of(basics, "source", "footage")
    if not sources_raw:
        issues.error(
            "Source footage",
            "no source file(s) listed under Basics",
            "Add the filenames you downloaded into this folder, e.g. "
            "`- **Source footage file(s):** interview_raw.mp4`",
        )
        source_files: list[Path] = []
    else:
        source_files = _resolve_sources(sources_raw, campaign_dir, issues)
        if not source_files and not issues.errors:
            issues.error("Source footage", "no usable source files resolved")

    # ---- REQUIRED elements ----------------------------------------------
    aspect_raw = field_of(required_sec, "aspect") or field_of(required_sec, "format")
    aspect = parse_aspect_ratio(aspect_raw) if aspect_raw else None
    if aspect is None:
        aspect = VERTICAL_9_16
        if aspect_raw:
            issues.warn(
                "Required aspect ratio",
                f"could not parse '{aspect_raw}'; defaulting to 9:16",
                "Write it as e.g. `9:16`.",
            )
        else:
            issues.warn(
                "Required aspect ratio",
                "not specified; defaulting to 9:16 vertical",
                "Confirm this matches the campaign doc before submitting.",
            )

    duration_raw = field_of(required_sec, "duration")
    duration = parse_duration(duration_raw) if duration_raw else None
    if duration is None:
        # Hard stop: duration is a REQUIRED, rejection-triggering field and
        # there is no safe default to guess.
        if duration_raw:
            issues.error(
                "Required duration",
                f"could not parse '{duration_raw}'",
                "Write it as e.g. `15-60s`, `min 15s max 60s`, or `under 60 seconds`.",
            )
        else:
            issues.error(
                "Required duration",
                "min/max duration is not filled in",
                "This is a REQUIRED brief element; the tool will not guess it.",
            )
        duration = DurationRange(15.0, 60.0)  # placeholder so parsing can continue

    audio_raw = field_of(required_sec, "audio")
    audio_file: Optional[Path] = None
    use_source_audio = True
    if audio_raw and not _is_explicit_none(audio_raw):
        if _is_source_audio_phrase(audio_raw):
            # The brief is requiring "no added audio", not naming an external
            # file to fetch -- the audio to use is whatever is already in the
            # supplied footage, same as an unfilled/"none" audio field.
            use_source_audio = True
        else:
            use_source_audio = False
            candidate_name = _strip_trailing_hint(audio_raw.splitlines()[0]).strip("`\"'")
            audio_path = campaign_dir / candidate_name
            if audio_path.is_file():
                audio_file = audio_path.resolve()
            else:
                matches = sorted(campaign_dir.glob(f"{candidate_name}*"))
                if len(matches) == 1 and matches[0].is_file():
                    audio_file = matches[0].resolve()
                    issues.warn(
                        "Required audio",
                        f"'{candidate_name}' matched '{audio_file.name}'",
                        "Confirm this is the exact track the brief mandates.",
                    )
                else:
                    issues.error(
                        "Required audio",
                        f"brief requires audio '{candidate_name}' but no such file is "
                        f"in the campaign folder",
                        "Download the exact required track into this folder yourself, "
                        "then re-run. The tool will not fetch audio.",
                    )

    on_screen_text = field_of(required_sec, "text") or field_of(required_sec, "caption")

    tags_raw = field_of(required_sec, "hashtag") or field_of(required_sec, "tag") or ""
    hashtags, mentions = parse_hashtags(tags_raw)
    if tags_raw and not hashtags and not mentions and not _is_explicit_none(tags_raw):
        issues.warn(
            "Required hashtags",
            f"no #tags found in '{tags_raw}'",
            "Write them with a leading '#', e.g. `#brandname #ad`.",
        )

    other_raw = field_of(required_sec, "other")
    other_required: list[str] = []
    if other_raw and not _is_explicit_none(other_raw):
        other_required = [
            line.strip(" -*") for line in other_raw.splitlines() if line.strip(" -*")
        ]

    # Lives in the post caption, so `compliance.py` can never see it -- it is
    # enforced by `post_caption.verify_caption` instead. An absent value means
    # the brief named none, which is NOT the same as "none is needed".
    disclosure = field_of(required_sec, "disclosure") or field_of(required_sec, "ftc")
    if disclosure and _is_explicit_none(disclosure):
        disclosure = None

    required = RequiredElements(
        aspect_ratio=aspect,
        duration=duration,
        audio_file=audio_file,
        use_source_audio=use_source_audio,
        on_screen_text=on_screen_text,
        hashtags=hashtags,
        mentions=mentions,
        disclosure=disclosure,
        other=other_required,
    )

    # ---- Creative --------------------------------------------------------
    creative = CreativeGuidance(
        tone=field_of(creative_sec, "tone"),
        moment_type=field_of(creative_sec, "moment") or field_of(creative_sec, "clip"),
        cta=field_of(creative_sec, "cta"),
        caption_guidelines=(
            field_of(creative_sec, "caption") or field_of(creative_sec, "description")
        ),
    )

    # ---- Style reference -------------------------------------------------
    style = StyleReference(
        reference_posts=field_of(style_sec, "reference", "post"),
        why_it_worked=field_of(style_sec, "why"),
        editing_patterns=field_of(style_sec, "editing", "pattern")
        or field_of(style_sec, "borrow"),
    )
    if not style.is_filled:
        issues.warn(
            "Style reference",
            "left blank; candidates will use neutral pacing",
            "Filling this in is what makes the generator lean toward the "
            "edit style that is working in this niche.",
        )

    # ---- Quality checklist ----------------------------------------------
    quality_checklist = list(quality_sec.checkboxes) if quality_sec else []
    if not quality_checklist:
        issues.warn(
            "Quality & safety checklist",
            "no checklist items found",
            "These stay manual, but the per-clip README pulls from them.",
        )

    # ---- Notes for the tool ---------------------------------------------
    count_raw = field_of(notes_sec, "candidate") or field_of(notes_sec, "number")
    candidate_count = parse_candidate_count(count_raw) if count_raw else 4
    if candidate_count > 12:
        issues.warn(
            "Candidate count",
            f"{candidate_count} candidates requested; capping at 12",
            "Rendering time scales linearly with this.",
        )
        candidate_count = 12

    avoid_notes = field_of(notes_sec, "avoid")

    raw_fields: dict[str, str] = {}
    for section in sections:
        for key, value in section.fields.items():
            if not _is_placeholder(value):
                raw_fields[f"{section.key}.{key}"] = value

    brief = Brief(
        campaign_name=campaign_name,
        campaign_dir=campaign_dir,
        required=required,
        source_files=source_files,
        source_platform=source_platform,
        target_platforms=target_platforms,
        payout=payout,
        creative=creative,
        style=style,
        candidate_count=candidate_count,
        avoid_notes=avoid_notes,
        quality_checklist=quality_checklist,
        raw_fields=raw_fields,
    )
    return brief, issues
