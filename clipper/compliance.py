"""Deterministic REQUIRED-element compliance checking.

This is the guardrail. It re-probes the rendered file and compares it against
the brief — it never trusts a caller's claim about what a clip contains, and
it never asks a model whether the clip complies.

Three outcomes per element, and the distinction matters:

    PASS    verified from the file itself
    FAIL    verified from the file, and it violates the brief
    MANUAL  cannot be determined from a video file at all

MANUAL is not a soft pass. Hashtags live in the post, not the clip; burned
text is pixels we do not OCR; engagement happens after publishing. Anything
MANUAL stays unticked and stays yours to confirm.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from .media import MediaInfo, probe
from .models import Brief

_ASPECT_TOLERANCE = 0.02
_DURATION_TOLERANCE = 0.25


class Status(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    MANUAL = "MANUAL"


@dataclass
class ElementResult:
    element: str
    status: Status
    detail: str
    # What the user must do when this cannot be auto-satisfied.
    action: str = ""

    def format(self) -> str:
        line = f"  [{self.status.value}] {self.element}: {self.detail}"
        if self.action:
            line += f"\n        -> {self.action}"
        return line


@dataclass
class ComplianceReport:
    clip: Path
    results: list[ElementResult] = field(default_factory=list)

    @property
    def failures(self) -> list[ElementResult]:
        return [r for r in self.results if r.status is Status.FAIL]

    @property
    def manual(self) -> list[ElementResult]:
        return [r for r in self.results if r.status is Status.MANUAL]

    @property
    def passes(self) -> list[ElementResult]:
        return [r for r in self.results if r.status is Status.PASS]

    @property
    def compliant(self) -> bool:
        """No verified violations. Says nothing about the MANUAL items."""
        return not self.failures

    def summary(self) -> str:
        return (
            f"{len(self.passes)} verified, {len(self.failures)} violated, "
            f"{len(self.manual)} manual"
        )

    def format(self) -> str:
        return "\n".join(r.format() for r in self.results)

    def to_dict(self) -> dict:
        return {
            "clip": str(self.clip),
            "compliant": self.compliant,
            "summary": self.summary(),
            "results": [
                {
                    "element": r.element,
                    "status": r.status.value,
                    "detail": r.detail,
                    "action": r.action,
                }
                for r in self.results
            ],
        }


def check_compliance(
    brief: Brief,
    clip_path: Path,
    *,
    info: Optional[MediaInfo] = None,
    audio_source: Optional[str] = None,
    required_text_burned: Optional[bool] = None,
) -> ComplianceReport:
    """Check one rendered clip against the brief's REQUIRED elements.

    `audio_source` and `required_text_burned` are renderer claims. They are
    recorded, but anything they assert that the file can confirm is confirmed
    against the file; anything it cannot is reported MANUAL rather than
    accepted on trust.
    """
    req = brief.required
    report = ComplianceReport(clip=clip_path)

    if not clip_path.is_file():
        report.results.append(
            ElementResult(
                "clip file",
                Status.FAIL,
                f"file does not exist: {clip_path}",
                "Re-render this candidate.",
            )
        )
        return report

    try:
        info = info or probe(clip_path)
    except Exception as exc:  # noqa: BLE001
        report.results.append(
            ElementResult(
                "clip file",
                Status.FAIL,
                f"could not be probed: {exc}",
                "The render likely failed. Re-render this candidate.",
            )
        )
        return report

    # --- duration ---------------------------------------------------------
    if req.duration.contains(info.duration):
        report.results.append(
            ElementResult(
                "Duration",
                Status.PASS,
                f"{info.duration:.2f}s is within the required {req.duration}",
            )
        )
    else:
        report.results.append(
            ElementResult(
                "Duration",
                Status.FAIL,
                f"{info.duration:.2f}s is OUTSIDE the required {req.duration}",
                "Re-cut to a length inside the brief's window before submitting.",
            )
        )

    # --- aspect ratio -----------------------------------------------------
    if not info.has_video:
        report.results.append(
            ElementResult(
                "Aspect ratio",
                Status.FAIL,
                "clip has no video stream",
                "Re-render this candidate.",
            )
        )
    else:
        actual = info.aspect
        target = req.aspect_ratio.value
        if abs(actual - target) <= _ASPECT_TOLERANCE:
            report.results.append(
                ElementResult(
                    "Aspect ratio",
                    Status.PASS,
                    f"{info.width}x{info.height} matches the required {req.aspect_ratio}",
                )
            )
        else:
            report.results.append(
                ElementResult(
                    "Aspect ratio",
                    Status.FAIL,
                    f"{info.width}x{info.height} ({actual:.3f}) does not match the "
                    f"required {req.aspect_ratio} ({target:.3f})",
                    "Re-render with the correct aspect ratio.",
                )
            )

    # --- audio ------------------------------------------------------------
    if not info.has_audio:
        report.results.append(
            ElementResult(
                "Audio",
                Status.FAIL,
                "clip has no audio track",
                "Re-render; a silent clip fails the quality requirement.",
            )
        )
    elif req.use_source_audio:
        report.results.append(
            ElementResult(
                "Audio",
                Status.PASS,
                f"source audio present ({info.audio_codec}); brief specifies no exact track",
            )
        )
    elif req.audio_file is not None:
        # An audio track exists. Whether it is *the* mandated track can only be
        # confirmed as far as the renderer's own record -- the decoded samples
        # are not fingerprinted, so a final listen stays on you.
        claimed = audio_source or "unknown"
        if claimed == req.audio_file.name:
            report.results.append(
                ElementResult(
                    "Required audio track",
                    Status.MANUAL,
                    f"renderer attached the required track '{req.audio_file.name}'",
                    "Play the clip and confirm that track is what you hear, in sync.",
                )
            )
        else:
            report.results.append(
                ElementResult(
                    "Required audio track",
                    Status.FAIL,
                    f"brief requires '{req.audio_file.name}' but the renderer used "
                    f"'{claimed}'",
                    "Re-render with the required audio track.",
                )
            )
    else:
        report.results.append(
            ElementResult(
                "Required audio track",
                Status.FAIL,
                "brief mandates an exact track but it was never resolved to a file",
                "Put the exact required audio file in the campaign folder and re-run.",
            )
        )

    # --- on-screen text ---------------------------------------------------
    #
    # Tri-state on purpose. `required_text_burned` is the renderer's own record:
    #   True  -> it burned the text, but we do not OCR the pixels, so legibility
    #            and spelling stay a human check: MANUAL.
    #   False -> it verifiably did not burn the text the brief mandates. That is
    #            a known absence, not an unknown, so it is a FAIL. This is what
    #            catches "turn the captions off" on a brief that requires text.
    #   None  -> nobody told us either way: MANUAL.
    if req.on_screen_text:
        if required_text_burned is False:
            report.results.append(
                ElementResult(
                    "Required on-screen text",
                    Status.FAIL,
                    f"brief REQUIRES on-screen text {req.on_screen_text!r} and the "
                    f"renderer did not burn it in",
                    "Re-enable captions for this clip, or add the text manually "
                    "before posting.",
                )
            )
        elif required_text_burned:
            report.results.append(
                ElementResult(
                    "Required on-screen text",
                    Status.MANUAL,
                    f"renderer burned the required text: {req.on_screen_text!r}",
                    "Watch the clip and confirm the text is legible, correctly "
                    "spelled, and inside the safe area (not hidden behind platform UI).",
                )
            )
        else:
            report.results.append(
                ElementResult(
                    "Required on-screen text",
                    Status.MANUAL,
                    f"brief requires on-screen text {req.on_screen_text!r}; whether "
                    f"this clip carries it was not recorded",
                    "Watch the clip. If the text is not there, add it before posting.",
                )
            )

    # --- hashtags and mentions -------------------------------------------
    if req.hashtags or req.mentions:
        tags = " ".join(req.hashtags + req.mentions)
        report.results.append(
            ElementResult(
                "Required hashtags/mentions",
                Status.MANUAL,
                f"required: {tags}",
                "These live in the post caption, not the video file. "
                "Paste them when you post.",
            )
        )

    # --- other verbatim requirements -------------------------------------
    for item in req.other:
        report.results.append(
            ElementResult(
                "Other REQUIRED item",
                Status.MANUAL,
                item,
                "Not machine-checkable. Confirm by watching the clip.",
            )
        )

    return report
