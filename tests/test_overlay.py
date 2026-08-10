"""Tests for image/logo overlays (clipper/render.py + clip_state.ImageOverlay).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_overlay.py

The filter-graph builder is pure, so almost everything here runs with no
ffmpeg and no media. The one real render at the bottom is skipped when ffmpeg
is absent, and it is the only test that can prove the graph is something
ffmpeg will actually accept -- a graph that reads correctly and is rejected at
runtime is the failure mode this feature is most exposed to.

Properties that matter, in order of what they cost if wrong:

  * input indices are COMPUTED, not assumed. Off by one and the overlay is
    composited from the audio input, or from the wrong image;
  * a logo is never stretched -- width is the only size the user sets;
  * an image path cannot escape the campaign folder;
  * geometry is in fractions of the OUTPUT frame, so the browser editor and
    the 1080x1920 render agree.
"""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.clip_state import ClipEdit, ImageOverlay
from clipper.render import (
    build_overlay_complex,
    build_video_filter,
    _overlay_enable,
    _resolve_overlay_image,
)

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


W, H = 1080, 1920
BASE = build_video_filter(W, H, mode="crop")


# ==========================================================================
print("=== geometry is normalised, clamped, and aspect-preserving ===")
# ==========================================================================

o = ImageOverlay(image="logo.png", x=1.7, y=-0.4, width=3.0, opacity=2.0).normalised()
expect(o.x == 1.0 and o.y == 0.0, f"out-of-frame placement is clamped ({o.x}, {o.y})")
expect(o.width == 1.0, f"width is clamped to the frame ({o.width})")
expect(o.opacity == 1.0, f"opacity is clamped ({o.opacity})")
expect(ImageOverlay(image="l.png", width=-5).normalised().width >= 0.01,
       "a zero/negative width becomes a minimum, not a divide-by-zero downstream")

graph = build_overlay_complex(BASE, [ImageOverlay(image="l.png", x=0.5, y=0.25, width=0.2)], W, H)
expect("scale=216:-2" in graph,
       f"width is a fraction of the OUTPUT frame (0.2*1080=216) ({graph})")
expect(":-2" in graph and ":-1" not in graph,
       "height is derived as -2 (even) so a logo is never stretched and the "
       "encoder never sees an odd dimension")
expect("overlay=540:480:" in graph,
       f"x/y are fractions of the output frame too (0.5*1080, 0.25*1920) ({graph})")
expect("[vout]" in graph, "the graph ends on a labelled output the caller can map")


# ==========================================================================
print("\n=== input indices are computed, never assumed ===")
# ==========================================================================
# The overlay images sit AFTER any brief-mandated audio input. Hardcoding
# "overlays start at 1" composites the audio input's nonexistent video stream
# the moment a brief mandates a track, and the error reads as unrelated.

two = [ImageOverlay(image="a.png", width=0.1), ImageOverlay(image="b.png", width=0.1)]
no_audio = build_overlay_complex(BASE, two, W, H, first_input=1)
expect("[1:v]" in no_audio and "[2:v]" in no_audio,
       f"with no required audio, overlays are inputs 1 and 2 ({no_audio})")

with_audio = build_overlay_complex(BASE, two, W, H, first_input=2)
expect("[2:v]" in with_audio and "[3:v]" in with_audio,
       f"with a required audio track at input 1, overlays shift to 2 and 3 ({with_audio})")
expect("[1:v]" not in with_audio,
       "and the audio input is never treated as a video source")

# Stacking order: later overlays paint on top of earlier ones.
expect(no_audio.index("[ov0]") < no_audio.index("[ov1]"),
       "overlays are composited in list order, so the last one is on top")
expect("[base][ov0]" in no_audio and "[base1][ov1]" in no_audio,
       f"each overlay chains onto the previous result, not onto the raw base "
       f"({no_audio})")


# ==========================================================================
print("\n=== opacity and timing ===")
# ==========================================================================

opaque = build_overlay_complex(BASE, [ImageOverlay(image="l.png")], W, H)
expect("colorchannelmixer" not in opaque,
       "a fully opaque overlay skips the alpha filter entirely")
faded = build_overlay_complex(
    BASE, [ImageOverlay(image="l.png", opacity=0.5)], W, H)
expect("colorchannelmixer=aa=0.500" in faded, f"opacity is applied ({faded})")
expect(faded.index("format=rgba") < faded.index("colorchannelmixer"),
       "format=rgba comes FIRST -- opacity on an image with no alpha channel "
       "is otherwise a silent no-op")

expect(_overlay_enable(ImageOverlay(image="l.png")) == "",
       "no window means no enable= expression at all (always on)")
expect(_overlay_enable(ImageOverlay(image="l.png", start_s=1, end_s=2))
       == "between(t,1.000,2.000)", "a full window becomes between()")
expect(_overlay_enable(ImageOverlay(image="l.png", start_s=1.5)) == "gte(t,1.500)",
       "a start with no end becomes gte()")
expect(_overlay_enable(ImageOverlay(image="l.png", end_s=2.5)) == "lte(t,2.500)",
       "an end with no start becomes lte()")

timed = build_overlay_complex(
    BASE, [ImageOverlay(image="l.png", start_s=1, end_s=2)], W, H)
expect("enable='between(t,1.000,2.000)'" in timed, f"the window reaches the graph ({timed})")
expect("eof_action=repeat" in timed,
       "a still image is held for the whole clip, not shown for one frame")


# ==========================================================================
print("\n=== an overlay image cannot escape the campaign folder ===")
# ==========================================================================
# The filename arrives from clip_state.json, which the user can hand-edit, so
# it is untrusted input to an ffmpeg command line.

tmp = Path(tempfile.mkdtemp(prefix="ovl_test_"))
campaign = tmp / "camp"
campaign.mkdir()
(campaign / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 60)
(tmp / "outside.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"y" * 60)


class FakeBrief:
    campaign_dir = campaign


warnings = []
ok = _resolve_overlay_image(ImageOverlay(image="logo.png"), FakeBrief(), warnings)
expect(ok is not None and ok.name == "logo.png", "an image inside the folder resolves")
expect(not warnings, "and warns about nothing")

for escape in ["../outside.png", "..\\outside.png", str(tmp / "outside.png"),
               "sub/../../outside.png"]:
    warnings = []
    got = _resolve_overlay_image(ImageOverlay(image=escape), FakeBrief(), warnings)
    expect(got is None, f"{escape!r} is refused")
    expect(any("outside the campaign folder" in w for w in warnings),
           f"and says why ({warnings})")

warnings = []
expect(_resolve_overlay_image(ImageOverlay(image="gone.png"), FakeBrief(), warnings) is None,
       "a missing image is skipped")
expect(any("not in the campaign folder" in w for w in warnings),
       "with a warning -- the render still produces a clip rather than dying")


# ==========================================================================
print("\n=== overlays round-trip through clip_state.json ===")
# ==========================================================================

edit = ClipEdit(
    clip_id="candidate_01", source=Path("s.mp4"), start=0.0, end=10.0,
    overlays=[ImageOverlay(image="logo.png", x=0.1, y=0.2, width=0.3,
                           opacity=0.8, start_s=1.0, end_s=4.0)],
)
restored = ClipEdit.from_dict(edit.to_dict())
expect(len(restored.overlays) == 1, "the overlay survives a round trip")
r = restored.overlays[0]
expect((r.image, r.x, r.y, r.width) == ("logo.png", 0.1, 0.2, 0.3),
       f"geometry survives exactly ({r})")
expect(r.opacity == 0.8 and r.start_s == 1.0 and r.end_s == 4.0,
       f"opacity and window survive ({r})")
expect(ClipEdit.from_dict(
    {"clip_id": "c", "source": "s.mp4", "start": 0, "end": 1}).overlays == [],
    "a state file written before overlays existed still loads")
expect(ImageOverlay.from_dict({"image": "l.png", "x": "junk"}).x == 0.04,
       "a non-numeric coordinate falls back to the default instead of raising")


# ==========================================================================
print("\n=== ffmpeg actually accepts the graph ===")
# ==========================================================================
# The only test here that can catch a graph which reads perfectly and is
# rejected at runtime. Skipped, loudly, when ffmpeg is absent.

try:
    from clipper.media import require_ffmpeg
    ff, ffprobe = require_ffmpeg()
except Exception as exc:  # noqa: BLE001
    print(f"SKIP real render: ffmpeg unavailable ({exc})")
    ff = None

if ff:
    src, logo, out = tmp / "src.mp4", tmp / "logo.png", tmp / "out.mp4"
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=black:size=320x240:rate=30:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src)], check=True)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=0xFF00FF:size=100x50,format=rgba",
                    "-frames:v", "1", str(logo)], check=True)

    overlays = [ImageOverlay(image="logo.png", x=0.6, y=0.85, width=0.2,
                             start_s=0.5, end_s=1.0)]
    graph = build_overlay_complex(BASE, overlays, W, H, first_input=1)
    proc = subprocess.run(
        [ff, "-hide_banner", "-nostdin", "-y", "-i", str(src), "-i", str(logo),
         "-t", "2", "-filter_complex", graph, "-map", "[vout]",
         # LOSSLESS on purpose: at CRF the magenta rings past the transition
         # by a few frames and the boundary assertion below reads as an
         # off-by-four in the filter. It is not; it is the encoder.
         "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv444p", str(out)],
        capture_output=True, text=True,
    )
    expect(proc.returncode == 0,
           f"ffmpeg accepts the generated graph (rc={proc.returncode}) "
           f"{proc.stderr[-300:] if proc.returncode else ''}")

    if proc.returncode == 0:
        dims = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", str(out)],
            capture_output=True, text=True).stdout.strip()
        expect(dims.startswith(f"{W},{H}"),
               f"the overlaid output is still the brief's frame size ({dims})")

        try:
            import cv2
            cap = cv2.VideoCapture(str(out))
            fps = cap.get(cv2.CAP_PROP_FPS)
            index, on = 0, []
            while True:
                got, frame = cap.read()
                if not got:
                    break
                b, g, r = frame[int(0.87 * H), int(0.65 * W)]
                if int(r) > 200 and int(b) > 200 and int(g) < 60:
                    on.append(index)
                index += 1
            cap.release()
            expect(on, "the overlay is actually VISIBLE in the rendered pixels")
            if on:
                # `between()` is inclusive at both ends.
                expect(on == list(range(on[0], on[-1] + 1)),
                       f"and is on for one contiguous run ({on[0]}..{on[-1]})")
                expect(abs(on[0] / fps - 0.5) < 0.05 and abs(on[-1] / fps - 1.0) < 0.05,
                       f"within its window: on {on[0]/fps:.3f}s..{on[-1]/fps:.3f}s, "
                       f"asked for 0.500..1.000")
        except ImportError:
            print("SKIP pixel check: cv2 unavailable")


# ==========================================================================
print("\n=== chat tool: named positions, not coordinates ===")
# ==========================================================================
# A model turning "top left" into 0.04/0.04 is guessing at a number it cannot
# check. The tool speaks corners; fractions are computed from the real image
# aspect and the real frame size.

from clipper.tools import (  # noqa: E402
    _OVERLAY_SIZES, _POSITIONS, _overlay_opacity, _overlay_size, _position_key,
)

expect(set(_POSITIONS) == {
    "top_left", "top_center", "top_right", "center_left", "center",
    "center_right", "bottom_left", "bottom_center", "bottom_right"},
    f"nine anchors are offered ({sorted(_POSITIONS)})")

for spoken, canonical in [
    ("top left", "top_left"), ("Top-Left", "top_left"), ("TOP_LEFT", "top_left"),
    ("left top", "top_left"), ("bottom right corner", "bottom_right"),
    ("centre", "center"), ("middle", "center"), ("top", "top_center"),
    ("right", "center_right"),
]:
    expect(_position_key(spoken) == canonical,
           f"{spoken!r} normalises to {canonical!r} (got {_position_key(spoken)!r})")

# Size accepts every spelling a model plausibly emits for "make it bigger".
expect(_overlay_size("large", None) == _OVERLAY_SIZES["large"], "'large' is a size")
expect(_overlay_size("bigger", None) == _OVERLAY_SIZES["large"], "'bigger' is too")
expect(_overlay_size(25, None) == 0.25, "25 is read as a percentage of frame width")
expect(_overlay_size("25%", None) == 0.25, "so is '25%'")
expect(_overlay_size(0.25, None) == 0.25, "and 0.25 is read as the fraction it is")
expect(_overlay_size(None, 0.31) == 0.31, "omitting size KEEPS the current width")
expect(_overlay_size(None, None) == _OVERLAY_SIZES["medium"],
       "a brand-new overlay with no size gets medium")
expect(_overlay_size(500, None) == 1.0, "an absurd size is clamped, not rejected")
expect(_overlay_opacity(None, 0.4) == 0.4, "omitting opacity keeps the current value")
expect(_overlay_opacity(80, 1.0) == 0.8, "80 is read as a percentage")

try:
    _overlay_size("chunky", None)
    expect(False, "an unusable size is refused")
except Exception as exc:  # noqa: BLE001
    expect("small" in str(exc) and "percentage" in str(exc),
           f"and the refusal NAMES the alternatives ({exc})")


# ==========================================================================
print("\n=== chat tool: errors name what is actually available ===")
# ==========================================================================
# A bare "no such file" leaves a weak model guessing a second filename. The
# documented pattern here is that a good error earns a correct retry in the
# same turn.

from clipper.tools import CampaignSession  # noqa: E402


class StubSession:
    """Just enough of a session for the two path/name helpers.

    A real CampaignSession needs a rendered campaign; these helpers only need
    `campaign_dir`. Borrowing the REAL methods (rather than reimplementing
    them) is the point -- a copy here would pass while the product changed.
    """

    _image_choices = CampaignSession._image_choices
    _overlay_path = CampaignSession._overlay_path

    def __init__(self, campaign_dir):
        self.campaign_dir = campaign_dir


fake = StubSession(campaign)
choices = fake._image_choices()
expect("logo.png" in choices, f"the real image is named ({choices})")

empty_dir = tmp / "no-images"
empty_dir.mkdir()
empty = StubSession(empty_dir)._image_choices()
expect("no images" in empty.lower() and "never fetches" in empty,
       f"an empty folder says so AND restates the boundary ({empty})")

for bad in ["../outside.png", "nope.png"]:
    try:
        fake._overlay_path(bad)
        expect(False, f"{bad!r} is refused")
    except Exception as exc:  # noqa: BLE001
        expect("logo.png" in str(exc),
               f"the refusal for {bad!r} names the images that DO exist ({exc})")


# ==========================================================================
print("\n=== a 'bottom' anchor needs the image's REAL aspect ratio ===")
# ==========================================================================
# `_image_aspect` failing silently is not a cosmetic problem: without it the
# derived height is wrong, and every "bottom right" lands mid-frame looking
# deliberate. It DID fail silently -- `run` was not imported into tools.py and
# a blanket `except Exception` turned the NameError into 0.0. These assertions
# are what would have caught that.

from clipper.tools import _image_aspect  # noqa: E402

if ff:
    wide = tmp / "wide.png"      # 400x160 -> 2.5
    tall = tmp / "tall.png"      # 100x400 -> 0.25
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=white:size=400x160", "-frames:v", "1", str(wide)],
                   check=True)
    subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=white:size=100x400", "-frames:v", "1", str(tall)],
                   check=True)
    expect(abs(_image_aspect(wide) - 2.5) < 0.01,
           f"a wide image probes as 2.5 (got {_image_aspect(wide)})")
    expect(abs(_image_aspect(tall) - 0.25) < 0.01,
           f"a tall image probes as 0.25 (got {_image_aspect(tall)})")
    expect(_image_aspect(tmp / "does-not-exist.png") == 0.0,
           "an unreadable file degrades to 0.0 rather than raising")

    # And the anchor that depends on it. A 2.5 image at 38% width on a
    # 1080x1920 frame is 0.0855 of the frame's height, so a bottom anchor sits
    # at 1 - 0.04 - 0.0855 = 0.8745 -- NOT at 0.58, which is what the x
    # formula alone would give.
    class AnchorStub:
        _overlay_anchor = CampaignSession._overlay_anchor

        class brief:
            class required:
                from clipper.models import AspectRatio as _AR
                aspect_ratio = _AR(9, 16)

    x, y = AnchorStub()._overlay_anchor("bottom right", wide, 0.38)
    expect(abs(x - 0.58) < 0.01, f"bottom-RIGHT puts x near the right edge ({x:.3f})")
    expect(y > 0.80,
           f"bottom-right actually sits at the BOTTOM, using the image's real "
           f"height ({y:.3f}); 0.58 would mean the aspect probe silently failed")
    xt, yt = AnchorStub()._overlay_anchor("bottom right", tall, 0.38)
    expect(yt < y,
           f"a TALLER image at the same width sits higher, because its derived "
           f"height is greater ({yt:.3f} vs {y:.3f})")
    xc, yc = AnchorStub()._overlay_anchor("top left", wide, 0.38)
    expect(abs(xc - 0.04) < 0.001 and abs(yc - 0.04) < 0.001,
           f"top-left is the safe margin, away from platform UI ({xc}, {yc})")


# ==========================================================================
print("\n=== NOT_BUILT no longer claims overlays are impossible ===")
# ==========================================================================
# The registry is a promise of ABSENCE. Now that a chat tool exists, an entry
# saying otherwise would make the model decline something it can do -- the
# exact failure the registry was built to prevent.

from clipper.tools import NOT_BUILT, TOOL_SCHEMAS  # noqa: E402

names = {s["name"] for s in TOOL_SCHEMAS}
expect("place_image_overlay" in names and "remove_image_overlay" in names,
       f"both overlay tools are declared to the model ({sorted(names)})")
for ask, why in NOT_BUILT.items():
    expect(not ("logo" in ask.lower() and "overlay" in ask.lower()),
           f"no NOT_BUILT entry still claims logo overlay is missing ({ask!r})")
expect(not any("overlay is not" in why or "overlay (not built)" in why
               for why in NOT_BUILT.values()),
       "and no other entry's prose says overlays are not built either")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILED:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("all overlay tests passed")
