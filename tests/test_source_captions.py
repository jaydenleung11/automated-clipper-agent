"""Tests for burned-caption detection (clipper/source_captions.py).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_source_captions.py

The decision logic is tested against FABRICATED row profiles rather than real
video, so this runs with no ffmpeg, no OpenCV and no media. That is the whole
reason `find_caption_band` takes a frames x rows array instead of a path.

What matters here:

  * a persistent edge-dense band in the lower frame is detected;
  * a busy but MOVING band is not -- persistence is the discriminator, and
    without it every detailed shot would trip the warning;
  * the detector warns and never blocks: it has no way to say "do not render".
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.source_captions import CaptionBand, find_caption_band

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


HEIGHT = 200
FRAMES = 14


def blank_frame(base=0.01):
    return [base] * HEIGHT


def with_band(rows, top, bottom, value=0.30):
    out = list(rows)
    for i in range(top, bottom):
        out[i] = value
    return out


# ==========================================================================
print("=== a caption band: dense rows that STAY PUT ===")
# ==========================================================================

# Lower third, same rows every frame. This is what a burned subtitle looks
# like to the detector.
captioned = [with_band(blank_frame(), 150, 158) for _ in range(FRAMES)]
band = find_caption_band(captioned)
print(f"  {band.detail}")
expect(band.detected, "a persistent lower-third band is detected")
expect(band.top_frac is not None and 0.70 <= band.top_frac <= 0.80,
       f"the band is located where it actually is ({band.top_frac})")
expect(band.warning() is not None, "a detection produces a warning string")
expect("burned-in captions" in (band.warning() or ""),
       "the warning says what was found")

# ==========================================================================
print("\n=== busy footage that MOVES is not a caption ===")
# ==========================================================================

# Same amount of edge, same lower region, but it drifts down a row per frame.
# This is the case that separates a subtitle from a detailed scene, and the
# reason detection is not simply 'edge density is high somewhere low'.
moving = [with_band(blank_frame(), 100 + i * 6, 108 + i * 6) for i in range(FRAMES)]
band_moving = find_caption_band(moving)
print(f"  {band_moving.detail}")
expect(not band_moving.detected,
       "an equally dense band that MOVES every frame is not reported")
expect(band_moving.warning() is None, "no detection means no warning")

# ==========================================================================
print("\n=== plain footage ===")
# ==========================================================================

flat = [blank_frame() for _ in range(FRAMES)]
band_flat = find_caption_band(flat)
expect(not band_flat.detected, "featureless frames are not a caption band")

# Uniformly detailed frames: every row is busy, so no row stands out against
# its own frame's median. A tree line or a crowd should not trip this.
busy = [[0.30] * HEIGHT for _ in range(FRAMES)]
band_busy = find_caption_band(busy)
expect(not band_busy.detected,
       "uniformly detailed frames are not a caption band -- the test is "
       "CONTRAST against the frame's own median, not absolute density")

# ==========================================================================
print("\n=== band geometry bounds ===")
# ==========================================================================

# A hairline (one row) is a border or a horizon, not text.
hairline = [with_band(blank_frame(), 150, 151) for _ in range(FRAMES)]
expect(not find_caption_band(hairline).detected,
       "a single-row line is too thin to be a caption")

# Half the frame being dense is the picture, not a subtitle.
huge = [with_band(blank_frame(), 100, 200) for _ in range(FRAMES)]
expect(not find_caption_band(huge).detected,
       "a band covering half the frame is the picture, not a caption")

# Text high in frame is ignored: short-form subtitles sit low, and searching
# everywhere makes every busy skyline a detection.
top_band = [with_band(blank_frame(), 10, 18) for _ in range(FRAMES)]
expect(not find_caption_band(top_band).detected,
       "a band near the top of frame is outside the search region")

# ==========================================================================
print("\n=== partial persistence: captions that shift between shots ===")
# ==========================================================================

# Real footage cuts between differently framed shots, so subtitles land a few
# rows apart. One real test clip behaved exactly like this and was MISSED at a
# stricter threshold. Half the frames at one height, half a few rows lower.
shifted = ([with_band(blank_frame(), 150, 158) for _ in range(FRAMES // 2)]
           + [with_band(blank_frame(), 153, 161) for _ in range(FRAMES // 2)])
band_shifted = find_caption_band(shifted)
print(f"  {band_shifted.detail}")
expect(band_shifted.detected,
       "captions that shift a few rows between shots are still detected")

# ==========================================================================
print("\n=== degrades safely, never blocks ===")
# ==========================================================================

expect(not find_caption_band([]).detected, "no frames -> no detection, no crash")
expect(not find_caption_band([blank_frame()]).detected,
       "a single frame cannot establish persistence")
ragged = [blank_frame(), [0.1] * 50]
expect(not find_caption_band(ragged).detected,
       "inconsistent frame heights are refused, not guessed at")
tiny = [[0.5] * 10 for _ in range(FRAMES)]
expect(not find_caption_band(tiny).detected, "a tiny frame is not judged")

# The contract that keeps this advisory: the result carries no way to stop a
# render. It is a message or nothing.
expect(not hasattr(CaptionBand, "block") and not hasattr(CaptionBand, "fatal"),
       "CaptionBand exposes no blocking flag -- it warns, it cannot refuse")
expect(isinstance(band.warning(), str) and band.warning().count("consider") >= 1,
       "the warning suggests an action rather than issuing a verdict")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All burned-caption detection tests passed.")
