"""Optional Higgsfield polish step -- handoff manifest and result verification.

Why this is a manifest handoff rather than a direct call
-------------------------------------------------------
Higgsfield is exposed as an MCP server. MCP tools live in the *agent's*
session, not in this Python process, so `clipper.py` cannot call
`shorts_studio_create` itself. The split is:

    clipper.py polish-plan   -> writes polish_manifest.json (what to restyle)
    [agent]                  -> checks `balance`, calls Higgsfield, writes
                                polish_results.json + downloaded files
    clipper.py polish-apply  -> VERIFIES those results against the brief

The verification step is the point. The brief's REQUIRED elements (exact
duration, aspect ratio, audio) must be byte-accurate, and a restyle pass is
not trusted to preserve them. `polish-apply` re-probes every returned file and
demotes any that drifted, keeping the ffmpeg cut as the submission candidate.

Nothing here ever submits or posts. It only prepares and checks files.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Optional, Sequence

from .media import MediaInfo, probe
from .models import Brief, Candidate
from .style import StyleProfile

MANIFEST_NAME = "polish_manifest.json"
RESULTS_NAME = "polish_results.json"
USAGE_LOG_NAME = "higgsfield_usage.md"

# Aspect ratio tolerance: a 9:16 restyle coming back as 1080x1920 vs 1084x1920
# is a real drift worth flagging, but float noise is not.
_ASPECT_TOLERANCE = 0.02
# Duration tolerance in seconds. The brief fixes duration; a restyle that
# shifts it by more than this can push the clip outside the allowed window.
_DURATION_TOLERANCE = 0.30


# --------------------------------------------------------------------------
# Eligibility
# --------------------------------------------------------------------------


@dataclass
class Eligibility:
    eligible: bool
    reason: str
    restyle_cues: list[str] = field(default_factory=list)

    def restyle_prompt(self, brief: Brief) -> str:
        """A short style instruction assembled from the brief's own wording."""
        bits = list(self.restyle_cues)
        if brief.creative.tone:
            bits.append(brief.creative.tone)
        return ", ".join(bits)


def assess_eligibility(brief: Brief, profile: StyleProfile) -> Eligibility:
    """Decide whether a Higgsfield restyle is warranted for this campaign.

    Restyle is offered only when the brief asks for a visual *treatment*.
    Pacing instructions ("fast cuts", "subtitle burns") are handled exactly by
    the ffmpeg pipeline and gain nothing from a restyle.
    """
    if not brief.style.is_filled:
        return Eligibility(
            False,
            "Style reference section is blank -- nothing indicates a visual treatment.",
        )
    if not profile.wants_visual_restyle:
        return Eligibility(
            False,
            "Style notes describe pacing/edit rhythm only, not a visual treatment. "
            "The ffmpeg pipeline already covers this exactly.",
        )
    return Eligibility(
        True,
        "Style notes call for a specific visual treatment.",
        list(profile.restyle_cues),
    )


# --------------------------------------------------------------------------
# Trial / balance gate
# --------------------------------------------------------------------------


@dataclass
class TrialStatus:
    """Local record of the Higgsfield plan. Advisory only.

    The authoritative check is the MCP `balance` tool, which the agent MUST
    call before any Higgsfield tool. This local record exists so an expiring
    trial can be flagged even if `balance` does not report an end date.
    """

    plan: str = "unknown"
    trial_start: Optional[date] = None
    trial_days: int = 14
    warn_within_days: int = 3

    @property
    def trial_end(self) -> Optional[date]:
        if self.trial_start is None:
            return None
        return date.fromordinal(self.trial_start.toordinal() + self.trial_days)

    def days_remaining(self, today: Optional[date] = None) -> Optional[int]:
        end = self.trial_end
        if end is None:
            return None
        return end.toordinal() - (today or date.today()).toordinal()

    def warnings(self, today: Optional[date] = None) -> list[str]:
        out: list[str] = []
        plan = self.plan.lower()
        if plan in {"free", "free_plan", "none"}:
            # Distinct from both "trial" and "paid". A free plan cannot run up a
            # bill -- calls simply fail once the small credit allowance is gone.
            # Reporting this as "may be BILLED" would send the user looking for
            # a charge that cannot happen; reporting it as a trial would imply
            # time remaining that does not exist. It is its own state.
            out.append(
                "Local record says plan is 'free' -- no trial window, and only a "
                "small credit allowance. Calls will FAIL once credits run out "
                "rather than being billed. Check `balance` for the credit count "
                "before planning work that depends on this step."
            )
        elif plan not in {"trial", "free_trial", "unknown"}:
            out.append(
                f"Local record says plan is '{self.plan}', not a free trial. "
                f"Calls may be BILLED. Confirm with the `balance` tool before proceeding."
            )
        remaining = self.days_remaining(today)
        if plan in {"free", "free_plan", "none"}:
            # No trial window to expire; the credit warning above is the signal.
            return out
        if remaining is None:
            out.append(
                "Trial start date is not recorded in config/higgsfield.yaml, so "
                "expiry cannot be checked locally. Rely on the `balance` tool."
            )
        elif remaining < 0:
            out.append(
                f"Free trial ended {abs(remaining)} day(s) ago. Further calls are "
                f"likely BILLED. Do not proceed without confirming via `balance`."
            )
        elif remaining <= self.warn_within_days:
            out.append(
                f"Free trial ends in {remaining} day(s). Confirm via `balance` "
                f"before running, and decide whether to keep paying after."
            )
        return out


def load_trial_status(config_path: Path) -> tuple[TrialStatus, list[str]]:
    """Read config/higgsfield.yaml. Missing file is fine -- returns defaults."""
    notes: list[str] = []
    status = TrialStatus()
    if not config_path.is_file():
        notes.append(f"{config_path.name} not found; trial expiry cannot be checked locally")
        return status, notes
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except ImportError:
        notes.append("PyYAML not installed; cannot read higgsfield.yaml")
        return status, notes
    except Exception as exc:  # noqa: BLE001
        notes.append(f"could not read {config_path.name}: {exc}")
        return status, notes

    status.plan = str(data.get("plan", "unknown"))
    status.trial_days = int(data.get("trial_days", 14))
    status.warn_within_days = int(data.get("warn_within_days", 3))
    raw_start = data.get("trial_start")
    if raw_start:
        try:
            status.trial_start = (
                raw_start if isinstance(raw_start, date)
                else datetime.strptime(str(raw_start), "%Y-%m-%d").date()
            )
        except ValueError:
            notes.append(f"trial_start '{raw_start}' is not YYYY-MM-DD; ignoring")
    return status, notes


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def write_polish_manifest(
    path: Path,
    brief: Brief,
    candidates: Sequence[Candidate],
    profile: StyleProfile,
    eligibility: Eligibility,
    trial: TrialStatus,
    base_cuts: dict[int, Path],
    trial_notes: Sequence[str] = (),
) -> dict:
    """Describe what an agent may send to Higgsfield, and under what gate."""
    req = brief.required
    clips = []
    for cand in candidates:
        base = base_cuts.get(cand.rank)
        if base is None or not base.is_file():
            continue
        clips.append(
            {
                "rank": cand.rank,
                "slug": cand.slug(),
                "base_cut": str(base),
                "base_cut_sha256": sha256_file(base),
                "expected_duration_s": round(cand.duration, 3),
                "restyle": {"status": "pending"},
                "virality": {"status": "pending"},
            }
        )

    manifest = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "campaign": brief.campaign_name,
        "campaign_dir": str(brief.campaign_dir),
        "eligible_for_restyle": eligibility.eligible,
        "eligibility_reason": eligibility.reason,
        "restyle_prompt": eligibility.restyle_prompt(brief) if eligibility.eligible else None,
        "virality_scoring_requested": True,
        "gate": {
            "must_call_balance_first": True,
            "local_plan_record": trial.plan,
            "trial_start": trial.trial_start.isoformat() if trial.trial_start else None,
            "trial_end": trial.trial_end.isoformat() if trial.trial_end else None,
            "days_remaining": trial.days_remaining(),
            "warnings": list(trial.warnings()) + list(trial_notes),
        },
        "hard_requirements_to_preserve": {
            "aspect_ratio": str(req.aspect_ratio),
            "duration_min_s": req.duration.min_s,
            "duration_max_s": req.duration.max_s,
            "on_screen_text": req.on_screen_text,
            "audio_file": str(req.audio_file) if req.audio_file else None,
            "use_source_audio": req.use_source_audio,
        },
        "instructions_for_agent": [
            "Call the Higgsfield `balance` tool BEFORE any other Higgsfield tool.",
            "If the plan is not an active free trial, stop and warn the user "
            "instead of proceeding.",
            "Restyled output is an ALTERNATE version. Never overwrite base_cut.",
            "Write results to polish_results.json, then run "
            "`python clipper.py polish-apply <campaign>` to verify them.",
        ],
        "clips": clips,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


# --------------------------------------------------------------------------
# Result verification
# --------------------------------------------------------------------------


@dataclass
class PolishVerdict:
    slug: str
    accepted: bool
    problems: list[str] = field(default_factory=list)
    restyled_path: Optional[Path] = None
    virality_score: Optional[float] = None
    info: Optional[MediaInfo] = None

    def format(self) -> str:
        head = "accepted" if self.accepted else "REJECTED"
        line = f"  {self.slug}: {head}"
        for problem in self.problems:
            line += f"\n      - {problem}"
        return line


def verify_polish_results(
    brief: Brief,
    manifest: dict,
    results: dict,
    prober=probe,
) -> tuple[list[PolishVerdict], list[str]]:
    """Re-probe every returned file and check it against the brief.

    A restyled clip is only accepted as an alternate when it still matches the
    brief's aspect ratio and duration. Anything that drifted is rejected and
    the ffmpeg base cut stays the submission candidate.

    `prober` is injectable so the verification rules can be exercised without
    ffmpeg present; production callers use the default.
    """
    notes: list[str] = []
    verdicts: list[PolishVerdict] = []
    req = brief.required
    target_aspect = req.aspect_ratio.value

    by_slug = {c["slug"]: c for c in manifest.get("clips", [])}
    result_clips = {c.get("slug"): c for c in results.get("clips", [])}

    if not result_clips:
        notes.append("polish_results.json contains no clips; nothing to verify")
        return verdicts, notes

    for slug, manifest_clip in by_slug.items():
        result = result_clips.get(slug)
        if result is None:
            continue

        verdict = PolishVerdict(slug=slug, accepted=True)

        # 1. The base cut must not have been touched.
        base = Path(manifest_clip["base_cut"])
        if not base.is_file():
            verdict.accepted = False
            verdict.problems.append(f"base cut missing: {base}")
        elif sha256_file(base) != manifest_clip.get("base_cut_sha256"):
            verdict.accepted = False
            verdict.problems.append(
                "base cut was modified since the manifest was written -- the "
                "ffmpeg cut is the source of truth and must not be overwritten"
            )

        # 2. Virality score is advisory only; record whatever came back.
        score = result.get("virality_score")
        if isinstance(score, (int, float)):
            verdict.virality_score = float(score)

        # 3. Restyled file, if any, must still satisfy the hard requirements.
        restyled_raw = result.get("restyled_path")
        if not restyled_raw:
            verdict.problems.append("no restyled file returned (base cut stands)")
            verdicts.append(verdict)
            continue

        restyled = Path(restyled_raw)
        if not restyled.is_absolute():
            restyled = brief.campaign_dir / restyled
        if not restyled.is_file():
            verdict.accepted = False
            verdict.problems.append(f"restyled file not found: {restyled}")
            verdicts.append(verdict)
            continue

        verdict.restyled_path = restyled
        try:
            info = prober(restyled)
            verdict.info = info
        except Exception as exc:  # noqa: BLE001
            verdict.accepted = False
            verdict.problems.append(f"restyled file could not be probed: {exc}")
            verdicts.append(verdict)
            continue

        expected = float(manifest_clip.get("expected_duration_s", 0.0))
        drift = abs(info.duration - expected)
        if expected and drift > _DURATION_TOLERANCE:
            verdict.accepted = False
            verdict.problems.append(
                f"duration drifted {drift:.2f}s (expected {expected:.2f}s, "
                f"got {info.duration:.2f}s) -- breaks the brief's exact-duration requirement"
            )
        if not req.duration.contains(info.duration):
            verdict.accepted = False
            verdict.problems.append(
                f"duration {info.duration:.2f}s is outside the brief's {req.duration} window"
            )

        if info.has_video and info.height:
            actual_aspect = info.aspect
            if abs(actual_aspect - target_aspect) > _ASPECT_TOLERANCE:
                verdict.accepted = False
                verdict.problems.append(
                    f"aspect ratio is {info.width}x{info.height} "
                    f"({actual_aspect:.3f}) but the brief requires "
                    f"{req.aspect_ratio} ({target_aspect:.3f})"
                )

        if not info.has_audio and not req.use_source_audio:
            verdict.accepted = False
            verdict.problems.append(
                "restyled file has no audio track but the brief mandates a specific track"
            )
        elif not info.has_audio:
            verdict.accepted = False
            verdict.problems.append("restyled file has no audio track")

        if req.on_screen_text:
            verdict.problems.append(
                f"brief requires on-screen text ({req.on_screen_text!r}); a restyle "
                f"can alter or cover burned text -- verify visually before submitting"
            )

        verdicts.append(verdict)

    accepted = sum(1 for v in verdicts if v.accepted)
    notes.append(
        f"{accepted}/{len(verdicts)} restyled clip(s) passed brief verification; "
        f"rejected versions are kept on disk but not marked submission-ready"
    )
    return verdicts, notes


# --------------------------------------------------------------------------
# Usage log -- the per-campaign record of what Higgsfield was used for
# --------------------------------------------------------------------------


def append_usage_log(
    path: Path,
    brief: Brief,
    manifest: dict,
    results: dict,
    verdicts: Sequence[PolishVerdict],
) -> None:
    """Append a dated record so the trial's value is reviewable later."""
    gate = manifest.get("gate", {})
    lines: list[str] = []
    if not path.exists():
        lines.append(f"# Higgsfield usage log -- {brief.campaign_name}")
        lines.append("")
        lines.append(
            "Record of what the Higgsfield MCP was used for on this campaign, "
            "so the trial's value is reviewable before deciding to pay."
        )
        lines.append("")

    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    lines.append(f"## Run {stamp}")
    lines.append("")
    lines.append(f"- Plan at run time (from `balance`): {results.get('plan_at_run_time', 'NOT RECORDED')}")
    lines.append(f"- Balance/credits reported: {results.get('balance_reported', 'NOT RECORDED')}")
    lines.append(f"- Local trial record: {gate.get('local_plan_record')}, "
                 f"ends {gate.get('trial_end') or 'unknown'} "
                 f"({gate.get('days_remaining')} day(s) remaining)")
    for warning in gate.get("warnings", []):
        lines.append(f"  - WARNING: {warning}")
    lines.append(f"- Restyle eligible: {manifest.get('eligible_for_restyle')} "
                 f"({manifest.get('eligibility_reason')})")
    if manifest.get("restyle_prompt"):
        lines.append(f"- Restyle prompt sent: {manifest['restyle_prompt']}")
    lines.append("")
    lines.append("| clip | tool used | result | virality | verified against brief |")
    lines.append("|---|---|---|---|---|")
    for verdict in verdicts:
        tools = []
        if verdict.restyled_path:
            tools.append("shorts_studio_create")
        if verdict.virality_score is not None:
            tools.append("virality_predictor")
        score = f"{verdict.virality_score:.2f}" if verdict.virality_score is not None else "-"
        status = "PASS" if verdict.accepted else "FAIL"
        result_name = verdict.restyled_path.name if verdict.restyled_path else "-"
        lines.append(
            f"| {verdict.slug} | {', '.join(tools) or 'none'} | {result_name} | {score} | {status} |"
        )
    lines.append("")
    for verdict in verdicts:
        if verdict.problems:
            lines.append(f"- **{verdict.slug}**:")
            for problem in verdict.problems:
                lines.append(f"  - {problem}")
    lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
