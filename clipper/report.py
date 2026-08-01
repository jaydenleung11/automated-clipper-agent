"""Human-readable run report for a campaign's candidate set.

This is the phase-1 output: what the tool found and why. The per-clip README
with copy-paste captions arrives with the render stage.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from .errors import IssueList
from .media import MediaInfo
from .models import Brief, Candidate, Segment, SignalSet
from .requirements_config import GlobalRequirement, manual_checklist
from .style import StyleProfile


def write_candidates_json(
    path: Path, brief: Brief, candidates: Sequence[Candidate], profile: StyleProfile
) -> None:
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "campaign": brief.campaign_name,
        "campaign_dir": str(brief.campaign_dir),
        "target_platforms": brief.target_platforms,
        "required": {
            "aspect_ratio": str(brief.required.aspect_ratio),
            "duration": {
                "min_s": brief.required.duration.min_s,
                "max_s": brief.required.duration.max_s,
            },
            "audio_file": str(brief.required.audio_file) if brief.required.audio_file else None,
            "use_source_audio": brief.required.use_source_audio,
            "on_screen_text": brief.required.on_screen_text,
            "hashtags": brief.required.hashtags,
            "mentions": brief.required.mentions,
            "other": brief.required.other,
        },
        "style_profile": {
            "duration_bias": profile.duration_bias,
            "weight_audio_energy": profile.weight_audio_energy,
            "weight_speech": profile.weight_speech,
            "weight_scene_density": profile.weight_scene_density,
            "hook_weight": profile.hook_weight,
            "wants_burned_subtitles": profile.wants_burned_subtitles,
            "wants_zoom_punch": profile.wants_zoom_punch,
            "wants_fast_cuts": profile.wants_fast_cuts,
            "matched_phrases": profile.matched,
        },
        "candidates": [c.to_dict() for c in candidates],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def read_candidates_json(path: Path) -> list[Candidate]:
    """Rebuild candidates from a previous run.

    The inverse of `write_candidates_json`, and the only reader of that file --
    the polish step and the chat refinement layer both come through here so the
    round trip stays in one place.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[Candidate] = []
    for item in data.get("candidates", []):
        out.append(
            Candidate(
                rank=int(item["rank"]),
                source=Path(item["source"]),
                segment=Segment(float(item["start"]), float(item["end"])),
                score=float(item.get("score", 0.0)),
                signal_scores={k: float(v) for k, v in (item.get("signal_scores") or {}).items()},
                reasons=list(item.get("reasons", [])),
                transcript_text=item.get("transcript_text", ""),
                adjustments=list(item.get("adjustments", [])),
            )
        )
    return out


def _fmt_signal_availability(signal_sets: Sequence[SignalSet]) -> list[str]:
    lines: list[str] = []
    for s in signal_sets:
        avail = ", ".join(
            f"{k}={'yes' if v else 'NO'}" for k, v in sorted(s.available.items())
        )
        lines.append(f"- `{Path(s.source).name}` -- {avail}")
        for note in s.notes:
            lines.append(f"  - {note}")
    return lines


def write_run_report(
    path: Path,
    brief: Brief,
    candidates: Sequence[Candidate],
    signal_sets: Sequence[SignalSet],
    media_infos: Sequence[MediaInfo],
    profile: StyleProfile,
    issues: IssueList,
    global_reqs: list[GlobalRequirement],
    generation_notes: Sequence[str],
    rendered: Optional[dict[int, Path]] = None,
) -> None:
    rendered = rendered or {}
    req = brief.required
    lines: list[str] = []

    lines.append(f"# Clip candidates -- {brief.campaign_name}")
    lines.append("")
    lines.append(
        f"Generated {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')} "
        f"by clipper.py. Per-clip compliance and quality detail is in each "
        f"clip's own README under `clips/`."
    )
    lines.append("")

    # --- Brief summary ---------------------------------------------------
    lines.append("## Brief requirements read from brief.md")
    lines.append("")
    lines.append(f"- **Aspect ratio:** {req.aspect_ratio}")
    lines.append(f"- **Duration:** {req.duration}")
    if req.use_source_audio:
        lines.append("- **Audio:** use source audio")
    else:
        lines.append(
            f"- **Audio:** REQUIRED track `{req.audio_file.name}`"
            if req.audio_file
            else "- **Audio:** REQUIRED track -- NOT RESOLVED"
        )
    lines.append(
        f"- **On-screen text:** {req.on_screen_text}" if req.on_screen_text
        else "- **On-screen text:** none specified"
    )
    lines.append(
        f"- **Hashtags:** {' '.join(req.hashtags)}" if req.hashtags
        else "- **Hashtags:** none specified"
    )
    if req.mentions:
        lines.append(f"- **Mentions:** {' '.join(req.mentions)}")
    if req.other:
        lines.append("- **Other REQUIRED items:**")
        for item in req.other:
            lines.append(f"  - {item}")
    lines.append(
        f"- **Target platform(s):** {', '.join(brief.target_platforms)}"
        if brief.target_platforms
        else "- **Target platform(s):** not specified"
    )
    lines.append("")

    # --- Parse issues ----------------------------------------------------
    if issues:
        lines.append("## Brief parse warnings")
        lines.append("")
        for issue in issues:
            lines.append(f"- **{issue.level.upper()}** -- {issue.field}: {issue.message}")
            if issue.hint:
                lines.append(f"  - {issue.hint}")
        lines.append("")

    # --- Sources ---------------------------------------------------------
    lines.append("## Sources analysed")
    lines.append("")
    for info in media_infos:
        lines.append(f"- {info.summary()}")
    lines.append("")
    lines.append("### Signal availability")
    lines.append("")
    lines.extend(_fmt_signal_availability(signal_sets))
    lines.append("")

    # --- Style profile ---------------------------------------------------
    lines.append("## Style profile applied")
    lines.append("")
    if brief.style.is_filled:
        lines.append("Derived from the brief's Style reference notes:")
    else:
        lines.append(
            "Style reference was blank, so a neutral profile was used. "
            "Filling that section in will meaningfully change these candidates."
        )
    lines.append("")
    for line in profile.describe():
        lines.append(f"- {line}")
    lines.append("")

    # --- Candidates ------------------------------------------------------
    lines.append(f"## Candidates ({len(candidates)})")
    lines.append("")
    if not candidates:
        lines.append("**No candidates generated.**")
        for note in generation_notes:
            lines.append(f"- {note}")
        lines.append("")
    else:
        for cand in candidates:
            lines.append(f"### {cand.slug()} -- {cand.segment}")
            lines.append("")
            lines.append(f"- **Source:** `{Path(cand.source).name}`")
            lines.append(
                f"- **In / out:** `{cand.segment.start:.3f}` -> `{cand.segment.end:.3f}` "
                f"({cand.duration:.2f}s)"
            )
            lines.append(f"- **Score:** {cand.score:.3f}")
            breakdown = ", ".join(f"{k}={v:g}" for k, v in cand.signal_scores.items())
            lines.append(f"- **Breakdown:** {breakdown}")
            if cand.reasons:
                lines.append(f"- **Why:** {'; '.join(cand.reasons)}")
            if cand.rank in rendered:
                lines.append(f"- **Rendered clip:** `clips/{rendered[cand.rank].name}`")
                lines.append(f"- **Per-clip README:** `clips/{cand.slug()}_README.md`")
            if cand.transcript_text:
                snippet = cand.transcript_text.strip()
                if len(snippet) > 400:
                    snippet = snippet[:400].rstrip() + "..."
                lines.append("- **Transcript:**")
                lines.append("")
                lines.append(f"  > {snippet}")
            lines.append("")

        if generation_notes:
            lines.append("### Generation notes")
            lines.append("")
            for note in generation_notes:
                lines.append(f"- {note}")
            lines.append("")

    # --- Manual checklist ------------------------------------------------
    lines.append("## Manual pre-submission checklist")
    lines.append("")
    lines.append(
        "These depend on your account and on what happens after you post. "
        "The tool cannot verify them and does not mark them satisfied."
    )
    lines.append("")
    for r in manual_checklist(global_reqs):
        lines.append(f"- [ ] **{r.title}** -- {r.detail}")
        if r.manual_note:
            lines.append(f"      {r.manual_note}")
        if r.reference_url:
            lines.append(f"      Reference: {r.reference_url}")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        "Nothing here has been posted or submitted. Review the cuts, then "
        "render and submit manually."
    )
    lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
