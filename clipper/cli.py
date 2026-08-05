"""Command-line interface.

    python clipper.py check <campaign_folder>    validate brief.md only
    python clipper.py run   <campaign_folder>    analyse + generate candidates
    python clipper.py run-all                    every campaign under campaigns/

Nothing in this tool posts, submits, or fills in a web form. Output lands in
<campaign>/output/ for manual review.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path
from typing import Optional, Sequence

from .brief import parse_brief
from .candidates import generate_for_brief
from .clip_readme import write_clip_readme
from .compliance import check_compliance
from .errors import BriefError, ClipperError, IssueList, MediaError
from .media import MediaInfo, ffmpeg_path, ffprobe_path, require_ffmpeg
from .quality import inspect_clip
from .render import render_candidates
from .models import Brief, SignalSet
from .polish import (
    MANIFEST_NAME,
    RESULTS_NAME,
    USAGE_LOG_NAME,
    append_usage_log,
    assess_eligibility,
    load_trial_status,
    verify_polish_results,
    write_polish_manifest,
)
from .report import read_candidates_json, write_candidates_json, write_run_report
from .requirements_config import load_global_requirements
from .signals import analyze_source
from .source_captions import detect_burned_captions
from .transcript_terms import check_transcript_terms, transcript_texts
from .signals_cache import save_signals
from .style import build_style_profile

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CAMPAIGNS_DIR = PROJECT_ROOT / "campaigns"
HIGGSFIELD_CONFIG = PROJECT_ROOT / "config" / "higgsfield.yaml"


# --------------------------------------------------------------------------
# Console helpers (ASCII only -- Windows consoles are not reliably UTF-8)
# --------------------------------------------------------------------------


def _hr(char: str = "-") -> str:
    return char * 72


def info(msg: str) -> None:
    print(msg)


def warn(msg: str) -> None:
    print(f"[!] {msg}")


def error(msg: str) -> None:
    print(f"[x] {msg}", file=sys.stderr)


def _print_issues(issues: IssueList) -> None:
    if not issues:
        return
    print("Brief issues:")
    print(issues.format())


# --------------------------------------------------------------------------
# Campaign discovery
# --------------------------------------------------------------------------


def discover_campaigns(campaigns_dir: Path) -> list[Path]:
    """Every subfolder containing a brief.md, excluding _-prefixed templates."""
    if not campaigns_dir.is_dir():
        return []
    found = []
    for child in sorted(campaigns_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        if (child / "brief.md").is_file():
            found.append(child)
    return found


# --------------------------------------------------------------------------
# check
# --------------------------------------------------------------------------


def cmd_check(args: argparse.Namespace) -> int:
    campaign_dir = Path(args.campaign).resolve()
    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError as exc:
        error(str(exc))
        return 2

    assert brief is not None
    info(_hr("="))
    info(f"Campaign: {brief.campaign_name}")
    info(_hr("="))
    info(f"  Sources          : {', '.join(p.name for p in brief.source_files) or '(none)'}")
    info(f"  Target platforms : {', '.join(brief.target_platforms) or '(none)'}")
    info(f"  Aspect ratio     : {brief.required.aspect_ratio}")
    info(f"  Duration         : {brief.required.duration}")
    info(
        f"  Audio            : "
        + ("source audio" if brief.required.use_source_audio
           else (brief.required.audio_file.name if brief.required.audio_file else "REQUIRED, unresolved"))
    )
    info(f"  Hashtags         : {' '.join(brief.required.hashtags) or '(none)'}")
    info(f"  On-screen text   : {brief.required.on_screen_text or '(none)'}")
    info(f"  Candidates wanted: {brief.candidate_count}")
    info("")

    profile = build_style_profile(brief)
    info("Style profile:")
    for line in profile.describe():
        info(f"  {line}")
    info("")

    _print_issues(issues)
    info("")

    if issues.has_errors:
        error(f"{len(issues.errors)} blocking error(s). Fix brief.md before running.")
        return 1
    info("Brief is valid.")
    return 0


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------


def _analyze_all(
    brief: Brief, args: argparse.Namespace
) -> tuple[list[SignalSet], list[MediaInfo], list[str]]:
    signal_sets: list[SignalSet] = []
    media_infos: list[MediaInfo] = []
    failures: list[str] = []

    workdir = brief.output_dir / ".analysis"

    for source in brief.source_files:
        info(f"  Analysing {source.name} ...")
        try:
            signals, media_info = analyze_source(
                source,
                enable_transcript=not args.no_transcript,
                whisper_model=args.whisper_model,
                language=args.language,
                workdir=workdir,
            )
        except MediaError as exc:
            failures.append(f"{source.name}: {exc}")
            error(f"    failed: {exc}")
            continue

        signal_sets.append(signals)
        media_infos.append(media_info)
        info(f"    {media_info.summary()}")
        available = ", ".join(
            f"{k}={'yes' if v else 'no'}" for k, v in sorted(signals.available.items())
        )
        info(f"    signals: {available}")
        for note in signals.notes:
            info(f"    note: {note}")

        # Advisory: published short-form usually already has subtitles burned
        # in, and we are about to burn our own on top. Warn before the render,
        # never block it -- a brief may REQUIRE on-screen text, and we cannot
        # reuse someone else's pixels. Any failure here is swallowed: this must
        # not be able to end a run.
        try:
            band = detect_burned_captions(source)
            if band.warning():
                warn(f"    {band.warning()}")
        except Exception as exc:  # noqa: BLE001
            info(f"    note: burned-caption check skipped ({exc})")

        # Advisory: ASR gets proper nouns wrong, and in clipping work the proper
        # nouns are the point. A misheard brand goes into the burned captions
        # AND the suggested post caption. Same swallow-everything rule.
        try:
            terms = check_transcript_terms(brief, transcript_texts(signals))
            if terms.warning():
                warn(f"    {terms.warning()}")
        except Exception as exc:  # noqa: BLE001
            info(f"    note: transcript term check skipped ({exc})")

    return signal_sets, media_infos, failures


def process_campaign(campaign_dir: Path, args: argparse.Namespace) -> int:
    """Returns a process-style exit code for this one campaign."""
    info("")
    info(_hr("="))
    info(f"CAMPAIGN: {campaign_dir.name}")
    info(_hr("="))

    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError as exc:
        error(str(exc))
        return 2

    assert brief is not None
    _print_issues(issues)

    if issues.has_errors:
        error(
            f"{len(issues.errors)} blocking error(s) in brief.md -- refusing to guess. "
            f"Nothing generated for '{campaign_dir.name}'."
        )
        return 1

    # ffmpeg is mandatory from here on.
    try:
        require_ffmpeg()
    except MediaError as exc:
        error(str(exc))
        return 3

    profile = build_style_profile(brief)
    info("")
    info("Style profile:")
    for line in profile.describe():
        info(f"  {line}")
    info("")

    info("Analysing sources:")
    signal_sets, media_infos, failures = _analyze_all(brief, args)

    if not signal_sets:
        error("No source file could be analysed. Nothing to generate.")
        for failure in failures:
            error(f"  {failure}")
        return 4

    # Cache the analysis so the chat refinement layer can re-cut a clip and
    # rebuild its captions without re-running transcription.
    try:
        save_signals(brief.output_dir, signal_sets)
    except OSError as exc:
        warn(f"could not cache analysis signals: {exc}")

    info("")
    info("Generating candidates ...")
    candidates, gen_notes = generate_for_brief(brief, signal_sets, profile)
    for note in gen_notes:
        warn(note)

    if not candidates:
        error("No candidate satisfied the brief's constraints.")

    for cand in candidates:
        info(
            f"  {cand.slug()}  {cand.segment}  score={cand.score:.3f}  "
            f"[{Path(cand.source).name}]"
        )

    # --- Render, verify, document ----------------------------------------
    output_dir = brief.output_dir
    global_reqs, req_warnings = load_global_requirements()
    for w in req_warnings:
        warn(w)

    rendered: dict[int, Path] = {}
    violating = 0

    if candidates and not args.no_render:
        clips_dir = output_dir / "clips"
        signals_by_source = {str(s.source): s for s in signal_sets}
        info("")
        info(f"Rendering {len(candidates)} clip(s) to {brief.required.aspect_ratio} ...")

        results, render_errors = render_candidates(
            candidates,
            brief,
            profile,
            signals_by_source,
            clips_dir,
            reframe_mode=args.reframe,
        )
        for err in render_errors:
            error(f"  render failed -- {err}")

        by_rank = {c.rank: c for c in candidates}
        for result in results:
            cand = by_rank[result.candidate_rank]
            rendered[result.candidate_rank] = result.output
            info(
                f"  {result.output.name}: {result.info.width}x{result.info.height}, "
                f"{result.duration:.2f}s, audio={result.audio_source}"
                + (f", {result.caption_count} captions" if result.captions_burned else "")
            )
            for w in result.warnings:
                warn(f"    {w}")

            report = check_compliance(
                brief,
                result.output,
                info=result.info,
                audio_source=result.audio_source,
                required_text_burned=result.required_text_burned,
            )
            info(f"    compliance: {report.summary()}")
            for failure in report.failures:
                error(f"    VIOLATES {failure.element}: {failure.detail}")
            if report.failures:
                violating += 1

            quality_report = None
            if not args.no_quality_check:
                try:
                    quality_report = inspect_clip(result.output, result.info)
                    for check in quality_report.flags:
                        warn(f"    quality: {check.name} -- {check.detail}")
                    for check in quality_report.skipped:
                        info(f"    quality: {check.name} not run ({check.detail})")
                except Exception as exc:  # noqa: BLE001
                    warn(f"    quality checks failed: {exc}")

            write_clip_readme(
                clips_dir / f"{cand.slug()}_README.md",
                brief,
                cand,
                result,
                report,
                quality_report,
                global_reqs,
            )

    # --- Reports ---------------------------------------------------------

    json_path = output_dir / "candidates.json"
    report_path = output_dir / "candidates.md"
    write_candidates_json(json_path, brief, candidates, profile)
    write_run_report(
        report_path,
        brief,
        candidates,
        signal_sets,
        media_infos,
        profile,
        issues,
        global_reqs,
        gen_notes,
        rendered,
    )

    info("")
    info(f"Wrote {json_path}")
    info(f"Wrote {report_path}")
    if rendered:
        info(f"Wrote {len(rendered)} clip(s) + per-clip READMEs to {output_dir / 'clips'}")
    info("")
    if violating:
        error(
            f"{violating} of {len(rendered)} rendered clip(s) VIOLATE a REQUIRED "
            f"brief element -- see the per-clip README before submitting."
        )
    info("Nothing was posted or submitted. Review the clips, then submit manually.")

    if not candidates:
        return 5
    return 6 if violating else 0


# --------------------------------------------------------------------------
# polish-plan / polish-apply (optional Higgsfield step)
# --------------------------------------------------------------------------


def cmd_polish_plan(args: argparse.Namespace) -> int:
    """Write polish_manifest.json describing what an agent may send off."""
    import json

    campaign_dir = Path(args.campaign).resolve()
    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError as exc:
        error(str(exc))
        return 2
    assert brief is not None
    if issues.has_errors:
        _print_issues(issues)
        error("brief.md has blocking errors; fix them before planning a polish pass.")
        return 1

    candidates_path = brief.output_dir / "candidates.json"
    if not candidates_path.is_file():
        error(
            f"No candidates.json in {brief.output_dir}\n"
            f"  -> Run `python clipper.py run {campaign_dir}` first."
        )
        return 2

    candidates = read_candidates_json(candidates_path)
    if not candidates:
        error("candidates.json contains no candidates; nothing to polish.")
        return 2

    profile = build_style_profile(brief)
    eligibility = assess_eligibility(brief, profile)
    trial, trial_notes = load_trial_status(HIGGSFIELD_CONFIG)

    info(_hr("="))
    info(f"POLISH PLAN: {brief.campaign_name}")
    info(_hr("="))
    info(f"  Restyle eligible : {'yes' if eligibility.eligible else 'no'}")
    info(f"  Reason           : {eligibility.reason}")
    if eligibility.eligible:
        info(f"  Restyle prompt   : {eligibility.restyle_prompt(brief)}")

    # Trial gate ---------------------------------------------------------
    info("")
    info("Higgsfield plan gate (local record -- `balance` tool is authoritative):")
    info(f"  plan           : {trial.plan}")
    info(f"  trial ends     : {trial.trial_end or 'unknown'}")
    remaining = trial.days_remaining()
    info(f"  days remaining : {remaining if remaining is not None else 'unknown'}")
    gate_warnings = trial.warnings() + list(trial_notes)
    for w in gate_warnings:
        warn(w)

    if args.block_expired and remaining is not None and remaining < 0:
        error(
            "Local record says the free trial has EXPIRED. Refusing to emit a "
            "manifest so a forgotten trial does not become a paid run.\n"
            "  -> Confirm with the Higgsfield `balance` tool, then either update "
            "config/higgsfield.yaml or re-run with --no-block-expired."
        )
        return 6

    # Base cuts ----------------------------------------------------------
    # These are the rendered, brief-compliant clips -- the versions a restyle
    # must preserve. Never the raw candidate segments.
    clips_dir = brief.output_dir / "clips"
    base_cuts: dict[int, Path] = {}
    for cand in candidates:
        clip = clips_dir / f"{cand.slug()}.mp4"
        if clip.is_file():
            base_cuts[cand.rank] = clip

    if not base_cuts:
        error(
            f"No rendered clips found in {clips_dir}\n"
            f"  -> Run `python clipper.py run {campaign_dir}` (without --no-render) "
            f"first, so there is a brief-compliant base cut to restyle."
        )
        return 2

    missing = [c.slug() for c in candidates if c.rank not in base_cuts]
    for slug in missing:
        warn(f"no base cut on disk for {slug}; excluded from the manifest")

    manifest_path = brief.output_dir / MANIFEST_NAME
    manifest = write_polish_manifest(
        manifest_path, brief, candidates, profile, eligibility, trial, base_cuts, trial_notes
    )

    info("")
    info(f"Wrote {manifest_path} ({len(manifest['clips'])} clip(s))")
    info("")
    info("This manifest is a request, not a submission. Next step:")
    info("  1. The agent calls the Higgsfield `balance` tool FIRST.")
    info("  2. If the trial is active, it calls shorts_studio_create /")
    info("     virality_predictor and writes polish_results.json.")
    info(f"  3. Run `python clipper.py polish-apply {campaign_dir}` to verify.")
    if not eligibility.eligible:
        info("")
        info("Note: restyle is NOT eligible for this campaign. Only virality")
        info("scoring would apply. The ffmpeg cuts stand as-is.")
    return 0


def cmd_polish_apply(args: argparse.Namespace) -> int:
    """Verify Higgsfield results against the brief. Never trusts them blindly."""
    import json

    campaign_dir = Path(args.campaign).resolve()
    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError as exc:
        error(str(exc))
        return 2
    assert brief is not None

    manifest_path = brief.output_dir / MANIFEST_NAME
    results_path = brief.output_dir / RESULTS_NAME
    if not manifest_path.is_file():
        error(f"No {MANIFEST_NAME} in {brief.output_dir}. Run polish-plan first.")
        return 2
    if not results_path.is_file():
        error(
            f"No {RESULTS_NAME} in {brief.output_dir}.\n"
            f"  -> The agent writes this after calling the Higgsfield tools.\n"
            f"  -> See docs/higgsfield-protocol.md for the expected shape."
        )
        return 2

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        results = json.loads(results_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        error(f"Could not parse polish JSON: {exc}")
        return 2

    try:
        require_ffmpeg()
    except MediaError as exc:
        error(str(exc))
        return 3

    if not results.get("plan_at_run_time"):
        warn(
            "polish_results.json does not record `plan_at_run_time`. The balance "
            "check may have been skipped -- treat billing status as unconfirmed."
        )

    info(_hr("="))
    info(f"POLISH VERIFY: {brief.campaign_name}")
    info(_hr("="))

    verdicts, notes = verify_polish_results(brief, manifest, results)
    for verdict in verdicts:
        info(verdict.format())
    info("")
    for note in notes:
        info(f"  {note}")

    log_path = brief.output_dir / USAGE_LOG_NAME
    append_usage_log(log_path, brief, manifest, results, verdicts)
    info("")
    info(f"Appended usage record to {log_path}")

    rejected = [v for v in verdicts if not v.accepted]
    if rejected:
        warn(
            f"{len(rejected)} restyled clip(s) failed brief verification. "
            f"Use the ffmpeg base cut for those -- it is the version that "
            f"provably meets the REQUIRED elements."
        )
    info("")
    info("Nothing was submitted. Review both versions and submit manually.")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    campaign_dir = Path(args.campaign).resolve()
    if not campaign_dir.is_dir():
        error(f"Not a folder: {campaign_dir}")
        return 2
    return process_campaign(campaign_dir, args)


def cmd_run_all(args: argparse.Namespace) -> int:
    campaigns_dir = Path(args.campaigns_dir).resolve()
    campaigns = discover_campaigns(campaigns_dir)

    if not campaigns:
        error(
            f"No campaign folders with a brief.md found under {campaigns_dir}\n"
            f"  -> Create campaigns/<name>/ and copy in campaigns/_template/brief.md"
        )
        return 2

    info(f"Found {len(campaigns)} campaign(s) under {campaigns_dir}")
    results: dict[str, int] = {}
    for campaign_dir in campaigns:
        try:
            results[campaign_dir.name] = process_campaign(campaign_dir, args)
        except ClipperError as exc:
            error(f"{campaign_dir.name}: {exc}")
            results[campaign_dir.name] = 1
        except Exception as exc:  # noqa: BLE001 - one bad campaign must not stop the batch
            error(f"{campaign_dir.name}: unexpected {type(exc).__name__}: {exc}")
            if args.traceback:
                traceback.print_exc()
            results[campaign_dir.name] = 1

    info("")
    info(_hr("="))
    info("SUMMARY")
    info(_hr("="))
    for name, code in results.items():
        status = "ok" if code == 0 else f"FAILED (exit {code})"
        info(f"  {name}: {status}")

    return 0 if all(c == 0 for c in results.values()) else 1


# --------------------------------------------------------------------------
# Argument parsing
# --------------------------------------------------------------------------


def _add_analysis_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-transcript",
        action="store_true",
        help="skip local transcription (much faster, weaker candidate selection)",
    )
    parser.add_argument(
        "--whisper-model",
        default="base",
        help="faster-whisper model size: tiny/base/small/medium/large-v3 (default: base)",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="force transcription language (e.g. en); default is auto-detect",
    )
    parser.add_argument(
        "--no-render",
        action="store_true",
        help="only find candidates; skip rendering, quality checks and per-clip READMEs",
    )
    parser.add_argument(
        "--reframe",
        choices=["crop", "pad"],
        default="crop",
        help="crop fills the frame and loses the edges; pad fits the whole frame "
        "over a blurred background (default: crop)",
    )
    parser.add_argument(
        "--no-quality-check",
        action="store_true",
        help="skip blur/loudness/black-frame inspection of rendered clips",
    )
    parser.add_argument(
        "--traceback",
        action="store_true",
        help="print full tracebacks on unexpected errors",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clipper.py",
        description="Generate short-form clip candidates from campaign folders you supply.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "This tool never scrapes, downloads, posts, or submits anything.\n"
            "It reads only the files you place in a campaign folder."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="validate a campaign's brief.md without processing")
    p_check.add_argument("campaign", help="path to the campaign folder")
    p_check.set_defaults(func=cmd_check)

    p_run = sub.add_parser("run", help="process one campaign folder")
    p_run.add_argument("campaign", help="path to the campaign folder")
    _add_analysis_args(p_run)
    p_run.set_defaults(func=cmd_run)

    p_plan = sub.add_parser(
        "polish-plan",
        help="write polish_manifest.json for the optional Higgsfield step",
    )
    p_plan.add_argument("campaign", help="path to the campaign folder")
    p_plan.add_argument(
        "--no-block-expired",
        dest="block_expired",
        action="store_false",
        help="emit a manifest even if the local record says the trial expired",
    )
    p_plan.set_defaults(func=cmd_polish_plan, block_expired=True)

    p_apply = sub.add_parser(
        "polish-apply",
        help="verify Higgsfield results against the brief and log usage",
    )
    p_apply.add_argument("campaign", help="path to the campaign folder")
    p_apply.set_defaults(func=cmd_polish_apply)

    p_all = sub.add_parser("run-all", help="process every campaign under campaigns/")
    p_all.add_argument(
        "--campaigns-dir",
        default=str(DEFAULT_CAMPAIGNS_DIR),
        help=f"campaigns root (default: {DEFAULT_CAMPAIGNS_DIR})",
    )
    _add_analysis_args(p_all)
    p_all.set_defaults(func=cmd_run_all)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in {"run", "run-all"} and not (ffmpeg_path() and ffprobe_path()):
        warn("ffmpeg/ffprobe not detected on PATH -- this run will fail. See requirements.txt.")

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        error("Interrupted.")
        return 130
    except ClipperError as exc:
        error(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001
        error(f"Unexpected {type(exc).__name__}: {exc}")
        if getattr(args, "traceback", False):
            traceback.print_exc()
        else:
            error("Re-run with --traceback for the full stack trace.")
        return 1
