"""Per-clip README: what this clip satisfies, what it doesn't, what to paste.

One file per rendered clip, written next to it. The ordering is deliberate --
violations first, because that is the thing that gets a submission rejected,
then the copy-paste block, then the manual checklist.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from .clip_state import EditRecord
from .compliance import ComplianceReport, Status
from . import post_caption
from .models import Brief, Candidate
from .quality import QualityReport
from .render import RenderResult
from .requirements_config import GlobalRequirement, manual_checklist


def _caption_block(brief: Brief, candidate: Candidate) -> list[str]:
    """The text to paste into the platform's caption field when posting.

    Delegates to `post_caption.assemble`, which is the same code path the
    dashboard's caption panel uses. It used to build the block inline -- first
    transcript sentence, CTA, tags -- and that meant the README and the UI
    could disagree about what you were supposed to paste, with only the UI
    checking that the required tags survived.

    Deliberately calls `assemble` (offline, deterministic) rather than
    `build_caption` (which calls a provider): writing a README is part of the
    render pipeline, and a render must not start depending on a network round
    trip. The LLM-written hook is offered in the dashboard, where the user is
    already waiting on a request.
    """
    spec = post_caption.spec_from_brief(brief)
    draft = post_caption.assemble(
        post_caption._fallback_hook(candidate.transcript_text or ""), spec
    )
    return list(post_caption.caption_lines(draft))


def write_clip_readme(
    path: Path,
    brief: Brief,
    candidate: Candidate,
    render: Optional[RenderResult],
    compliance: ComplianceReport,
    quality: Optional[QualityReport],
    global_reqs: Sequence[GlobalRequirement],
    edit_history: Optional[Sequence["EditRecord"]] = None,
) -> None:
    """Write the per-clip README.

    `edit_history` carries the chat refinement layer's `EditRecord`s. When a
    chat edit is what put the clip out of spec, that has to be legible here and
    not only in the conversation -- the README is what survives the session.
    """
    req = brief.required
    lines: list[str] = []
    history = list(edit_history or [])

    lines.append(f"# {candidate.slug()} -- {brief.campaign_name}")
    lines.append("")
    lines.append(
        f"Generated {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')}. "
        f"Nothing here has been posted or submitted."
    )
    lines.append("")

    # --- what this clip is ------------------------------------------------
    lines.append("## This clip")
    lines.append("")
    lines.append(f"- **Source:** `{Path(candidate.source).name}`")
    lines.append(
        f"- **In / out:** `{candidate.segment.start:.3f}` -> "
        f"`{candidate.segment.end:.3f}` ({candidate.duration:.2f}s)"
    )
    if history:
        lines.append(f"- **Revision:** {len(history)} chat edit(s) applied")
    if render:
        lines.append(f"- **File:** `{render.output.name}`")
        lines.append(
            f"- **Rendered:** {render.info.width}x{render.info.height}, "
            f"{render.info.duration:.2f}s, audio={render.audio_source}"
        )
        lines.append(f"- **Reframe:** {render.reframe_mode}")
        if render.captions_burned:
            lines.append(f"- **Captions:** {render.caption_count} burned-in cues")
        elif req.on_screen_text and render.required_text_burned:
            lines.append("- **Captions:** required on-screen text only")
        else:
            lines.append("- **Captions:** none burned in")
    if candidate.reasons:
        lines.append(f"- **Why this moment:** {'; '.join(candidate.reasons)}")
    lines.append("")

    if candidate.transcript_text:
        snippet = candidate.transcript_text.strip()
        if len(snippet) > 500:
            snippet = snippet[:500].rstrip() + "..."
        lines.append("**Transcript:**")
        lines.append("")
        lines.append(f"> {snippet}")
        lines.append("")

    # --- violations first -------------------------------------------------
    failures = compliance.failures
    if failures:
        lines.append("## REQUIRED elements this clip VIOLATES")
        lines.append("")
        lines.append(
            "Submitting as-is risks rejection. Fix these before posting."
        )
        if history and history[-1].violations:
            last = history[-1]
            lines.append("")
            lines.append(
                f"**This was introduced by a chat edit.** The most recent change "
                f"(`{last.tool}` -- {last.summary}) left this version failing "
                f"{', '.join(last.violations)}. The edit was applied as asked; "
                f"whether to ship it is your call."
            )
        lines.append("")
        for r in failures:
            lines.append(f"- **{r.element}** -- {r.detail}")
            if r.action:
                lines.append(f"  - {r.action}")
        lines.append("")

    # --- satisfied --------------------------------------------------------
    lines.append("## REQUIRED elements verified from the file")
    lines.append("")
    if compliance.passes:
        for r in compliance.passes:
            lines.append(f"- [x] **{r.element}** -- {r.detail}")
    else:
        lines.append("- (none could be verified automatically)")
    lines.append("")

    # --- manual -----------------------------------------------------------
    if compliance.manual:
        lines.append("## REQUIRED elements the tool CANNOT verify")
        lines.append("")
        lines.append(
            "These are not machine-checkable from a video file. They are not "
            "satisfied until you confirm them."
        )
        lines.append("")
        for r in compliance.manual:
            lines.append(f"- [ ] **{r.element}** -- {r.detail}")
            if r.action:
                lines.append(f"  - {r.action}")
        lines.append("")

    # --- copy-paste -------------------------------------------------------
    lines.append("## Suggested caption to copy-paste")
    lines.append("")
    block = _caption_block(brief, candidate)
    if block:
        lines.append("```")
        lines.extend(block)
        lines.append("```")
        lines.append("")
        lines.append(
            "Suggested only -- rewrite the hook in your own voice. The hashtags, "
            "mentions and any disclosure are the part that is REQUIRED and must "
            "appear verbatim; the dashboard re-checks them against whatever you "
            "actually paste."
        )
    else:
        lines.append("_No hashtags or CTA specified in the brief._")
    lines.append("")

    # --- quality ----------------------------------------------------------
    if quality:
        lines.append("## Quality checks")
        lines.append("")
        for check in quality.checks:
            lines.append(f"- **{check.status}** {check.name}: {check.detail}")
        if quality.skipped:
            lines.append("")
            lines.append(
                "Skipped checks were not run and are **not** passes -- "
                "review those manually."
            )
        lines.append("")

    if render and render.warnings:
        lines.append("## Render warnings")
        lines.append("")
        for w in render.warnings:
            lines.append(f"- {w}")
        lines.append("")

    # --- global manual checklist -----------------------------------------
    lines.append("## Pre-submission checklist (manual)")
    lines.append("")
    lines.append(
        "From the Global Campaign Requirements. These depend on your account "
        "and on what happens after you post -- the tool cannot verify any of "
        "them and does not mark them satisfied."
    )
    lines.append("")
    for r in manual_checklist(list(global_reqs)):
        lines.append(f"- [ ] **{r.title}** -- {r.detail}")
        if r.manual_note:
            lines.append(f"      {r.manual_note}")
        if r.reference_url:
            lines.append(f"      Reference: {r.reference_url}")
    lines.append("")

    # --- chat edit history ------------------------------------------------
    if history:
        lines.append("## Chat edits applied")
        lines.append("")
        lines.append(
            "Every edit re-rendered this clip from the original source, so there "
            "is no generation loss across these revisions. Superseded renders are "
            "kept in `.versions/`."
        )
        lines.append("")
        for i, record in enumerate(history, start=1):
            flag = (
                f" -- **left the clip VIOLATING {', '.join(record.violations)}**"
                if record.violations
                else ""
            )
            lines.append(f"{i}. `{record.tool}` ({record.at}) -- {record.summary}{flag}")
        lines.append("")

    # --- provenance -------------------------------------------------------
    if render and render.command:
        lines.append("<details>")
        lines.append("<summary>ffmpeg command used</summary>")
        lines.append("")
        lines.append("```")
        lines.append(" ".join(render.command))
        lines.append("```")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("Review, then submit manually. This tool never posts.")
    lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
