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


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILED:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("all overlay tests passed")
