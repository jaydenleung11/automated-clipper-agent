"""Quality gate for rendered clips.

Global requirement 6 is "clean visuals + audio, no rushed/blurry/lazy
uploads". That is partly machine-checkable, so this module measures it and
reports numbers rather than a bare pass/fail — thresholds are content
dependent, and a score you can see is one you can calibrate.

Every check degrades gracefully: a missing optional dependency downgrades that
check to "not run" and is reported as such. Nothing here silently passes a
clip it could not actually inspect.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .media import MediaInfo, extract_audio_pcm, ffmpeg_path, probe, run
from .signals import detect_audio_clipping

# Variance-of-Laplacian below this reads as soft/blurry for typical 1080-wide
# short-form. Deliberately conservative: real footage with shallow depth of
# field scores low without being "bad", so this flags for review, never
# auto-rejects.
BLUR_VARIANCE_THRESHOLD = 60.0
# Fraction of samples at digital full scale that indicates clipping.
CLIPPING_FRACTION_THRESHOLD = 0.005
# Integrated loudness sanity band (LUFS). Platforms normalise to roughly -14.
LOUDNESS_MIN = -30.0
LOUDNESS_MAX = -8.0
# How much of a clip may be black before it looks like a mistake.
BLACK_FRACTION_THRESHOLD = 0.10

_FRAME_SAMPLES = 12


@dataclass
class Check:
    name: str
    passed: Optional[bool]  # None = could not run
    detail: str
    value: Optional[float] = None

    @property
    def status(self) -> str:
        if self.passed is None:
            return "SKIPPED"
        return "PASS" if self.passed else "FLAG"

    def format(self) -> str:
        return f"  [{self.status}] {self.name}: {self.detail}"


@dataclass
class QualityReport:
    path: Path
    checks: list[Check] = field(default_factory=list)

    @property
    def flags(self) -> list[Check]:
        return [c for c in self.checks if c.passed is False]

    @property
    def skipped(self) -> list[Check]:
        return [c for c in self.checks if c.passed is None]

    @property
    def clean(self) -> bool:
        """True only when every check ran and every check passed.

        A skipped check is not a pass — it means we could not look.
        """
        return bool(self.checks) and not self.flags and not self.skipped

    def format(self) -> str:
        return "\n".join(c.format() for c in self.checks)

    def to_dict(self) -> dict:
        return {
            "clip": str(self.path),
            "clean": self.clean,
            "checks": [
                {
                    "name": c.name,
                    "status": c.status,
                    "detail": c.detail,
                    "value": c.value,
                }
                for c in self.checks
            ],
        }


# --------------------------------------------------------------------------
# Individual checks
# --------------------------------------------------------------------------


# The slice of frame height this check measures. It exists because we burn our
# OWN text into these clips, and text has hard high-contrast edges that dominate
# a variance-of-Laplacian reading -- so measuring the whole frame measured our
# captions, not the footage.
#
# Measured on two real clips: the caption band (60-90% of height) scored 543 and
# 3080, while everything above it scored 2.5-34. Full-frame came out at 391 and
# 465, comfortably "sharp", when cutting the text out dropped the same clips to
# 29 and 11. Both were 360x640 sources upscaled 3x, and both are genuinely soft;
# the gate passed them purely on the strength of the subtitles we had just drawn.
#
# 10-55% avoids both bands we draw in: required text sits high, captions sit low.
_FOOTAGE_TOP_FRAC = 0.10
_FOOTAGE_BOTTOM_FRAC = 0.55


def check_blur(path: Path, info: MediaInfo, samples: int = _FRAME_SAMPLES) -> Check:
    """Variance of the Laplacian across evenly spaced frames.

    Low variance means few sharp edges, which is what blur looks like
    numerically. Uses OpenCV, which ships with the `scenedetect` dependency.

    Measures a horizontal slice of FOOTAGE rather than the whole frame -- see
    _FOOTAGE_TOP_FRAC. Measuring text this tool burned in itself says nothing
    about the source, and reliably said "sharp" about clips that were not.
    """
    if not info.has_video:
        return Check("visual sharpness", None, "source has no video stream")
    try:
        import cv2  # type: ignore
        import numpy as np
    except ImportError:
        return Check(
            "visual sharpness",
            None,
            "OpenCV/numpy not installed -- cannot measure blur "
            "(pip install -r requirements.txt)",
        )

    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        return Check("visual sharpness", None, f"OpenCV could not open {path.name}")

    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            total = max(1, int(info.duration * (info.fps or 30)))
        # Skip the first and last 5%: fades and transitions are legitimately soft.
        lo, hi = int(total * 0.05), int(total * 0.95)
        indices = [
            int(lo + (hi - lo) * i / max(1, samples - 1)) for i in range(samples)
        ]

        variances: list[float] = []
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            h = grey.shape[0]
            top = int(h * _FOOTAGE_TOP_FRAC)
            bottom = int(h * _FOOTAGE_BOTTOM_FRAC)
            footage = grey[top:bottom] if bottom - top >= 8 else grey
            variances.append(float(cv2.Laplacian(footage, cv2.CV_64F).var()))
    finally:
        cap.release()

    if not variances:
        return Check("visual sharpness", None, "could not decode any sample frames")

    median = float(sorted(variances)[len(variances) // 2])
    passed = median >= BLUR_VARIANCE_THRESHOLD
    detail = (
        f"median Laplacian variance {median:.1f} across {len(variances)} frames, "
        f"measured on footage only ({int(_FOOTAGE_TOP_FRAC * 100)}-"
        f"{int(_FOOTAGE_BOTTOM_FRAC * 100)}% of height, excluding burned-in text) "
        f"(threshold {BLUR_VARIANCE_THRESHOLD:.0f})"
    )
    if not passed:
        detail += (
            " -- looks soft or blurry; check before submitting. A common cause "
            "is a low-resolution source upscaled to the output size: a 360x640 "
            "phone clip stretched to 1080x1920 is genuinely soft no matter how "
            "clean the original looked at its own size."
        )
    return Check("visual sharpness", passed, detail, value=median)


def check_audio(path: Path, info: MediaInfo) -> list[Check]:
    """Clipping/distortion and integrated loudness."""
    if not info.has_audio:
        return [Check("audio present", False, "rendered clip has NO audio track")]

    checks: list[Check] = []
    with tempfile.TemporaryDirectory(prefix="clipper_qc_") as tmp:
        wav = Path(tmp) / "qc.wav"
        try:
            extract_audio_pcm(path, wav, sample_rate=48000)
        except Exception as exc:  # noqa: BLE001
            return [Check("audio analysis", None, f"could not decode audio: {exc}")]

        fraction = detect_audio_clipping(wav)
        passed = fraction <= CLIPPING_FRACTION_THRESHOLD
        detail = f"{fraction * 100:.3f}% of samples at full scale"
        if not passed:
            detail += " -- audio is clipped/distorted"
        checks.append(Check("audio clipping", passed, detail, value=fraction))

    loudness = measure_loudness(path)
    if loudness is None:
        checks.append(Check("audio loudness", None, "ffmpeg ebur128 unavailable"))
    elif math.isinf(loudness):
        checks.append(Check("audio loudness", False, "audio is silent"))
    else:
        passed = LOUDNESS_MIN <= loudness <= LOUDNESS_MAX
        detail = f"integrated {loudness:.1f} LUFS (expected {LOUDNESS_MIN:.0f}..{LOUDNESS_MAX:.0f})"
        if loudness < LOUDNESS_MIN:
            detail += " -- very quiet"
        elif loudness > LOUDNESS_MAX:
            detail += " -- very loud, may distort after platform normalisation"
        checks.append(Check("audio loudness", passed, detail, value=loudness))

    return checks


def measure_loudness(path: Path) -> Optional[float]:
    """Integrated loudness in LUFS via ffmpeg's loudnorm analysis pass."""
    ff = ffmpeg_path()
    if not ff:
        return None
    try:
        proc = run(
            [
                ff, "-hide_banner", "-nostdin",
                "-i", str(path),
                "-af", "loudnorm=print_format=json",
                "-f", "null", "-",
            ],
            timeout=600,
        )
    except Exception:  # noqa: BLE001
        return None

    stderr = proc.stderr or ""
    match = re.search(r"\{[^{}]*input_i[^{}]*\}", stderr, re.DOTALL)
    if not match:
        return None
    try:
        value = float(json.loads(match.group(0))["input_i"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None
    return -math.inf if value <= -70 else value


def check_black_frames(path: Path, info: MediaInfo) -> Check:
    """Fraction of the clip that is a black frame."""
    ff = ffmpeg_path()
    if not ff:
        return Check("black frames", None, "ffmpeg unavailable")
    if not info.has_video or info.duration <= 0:
        return Check("black frames", None, "no video stream to inspect")

    try:
        proc = run(
            [
                ff, "-hide_banner", "-nostdin",
                "-i", str(path),
                "-vf", "blackdetect=d=0.2:pic_th=0.98",
                "-f", "null", "-",
            ],
            timeout=600,
        )
    except Exception as exc:  # noqa: BLE001
        return Check("black frames", None, f"blackdetect failed: {exc}")

    total = sum(
        float(m) for m in re.findall(r"black_duration:(\d+(?:\.\d+)?)", proc.stderr or "")
    )
    fraction = total / info.duration if info.duration else 0.0
    passed = fraction <= BLACK_FRACTION_THRESHOLD
    detail = f"{total:.2f}s black ({fraction * 100:.1f}% of clip)"
    if not passed:
        detail += " -- clip may start or end on black"
    return Check("black frames", passed, detail, value=fraction)


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def inspect_clip(
    path: Path,
    info: Optional[MediaInfo] = None,
    on_step: Optional[Callable[[str], None]] = None,
) -> QualityReport:
    """Run every quality check against a rendered clip.

    `on_step` is called with the name of each check just before it runs. Each
    one decodes part of the clip through ffmpeg, so from outside this is
    several seconds of silence; naming them is what lets a caller show which
    is in flight. Observational only -- a listener that raises is ignored,
    because a broken progress display must not cost the user their quality
    report.
    """
    info = info or probe(path)
    report = QualityReport(path=path)

    def step(name: str) -> None:
        if on_step is None:
            return
        try:
            on_step(name)
        except Exception:  # noqa: BLE001 - never let a listener break the report
            pass

    step("sharpness")
    report.checks.append(check_blur(path, info))
    step("audio")
    report.checks.extend(check_audio(path, info))
    step("black_frames")
    report.checks.append(check_black_frames(path, info))
    return report
