"""Tests for the render stage: geometry, captions, and compliance rules.

All of these run without ffmpeg — geometry and caption building are pure, and
compliance takes an injected MediaInfo so its rules can be exercised against
fabricated clip properties.
"""
import sys, tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.models import (
    AspectRatio, Brief, Candidate, DurationRange, RequiredElements, Segment,
    TranscriptSegment,
)
from clipper.media import MediaInfo, _strip_context_pointers
from clipper.render import target_dimensions, build_video_filter
from clipper.captions import (
    CaptionStyle, Cue, build_ass, cues_from_transcript, wrap_caption,
    _ass_escape, _ass_time,
)
from clipper.compliance import check_compliance, Status

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


print("=== target dimensions ===")
for ar, want in [((9, 16), (1080, 1920)), ((1, 1), (1080, 1080)),
                 ((16, 9), (1920, 1080)), ((4, 5), (1080, 1350))]:
    got = target_dimensions(AspectRatio(*ar))
    print(f"  {ar[0]}:{ar[1]} -> {got}")
    expect(got == want, f"{ar[0]}:{ar[1]} -> {want}")
expect(all(d % 2 == 0 for ar in [(9,16),(1,1),(16,9),(4,5),(3,4)]
           for d in target_dimensions(AspectRatio(*ar))),
       "all dimensions are even (required by yuv420p)")

print("\n=== video filter ===")
crop = build_video_filter(1080, 1920, mode="crop")
pad = build_video_filter(1080, 1920, mode="pad")
subs = build_video_filter(1080, 1920, mode="crop", subtitle_file="captions.ass")
print(f"  crop: {crop}")
print(f"  subs: {subs}")
expect("force_original_aspect_ratio=increase" in crop and "crop=1080:1920" in crop,
       "crop mode scales-to-fill then crops")
expect("gblur" in pad and "overlay" in pad, "pad mode blurs a background and overlays")
expect(subs.endswith(",subtitles=captions.ass"), "subtitles appended as a bare filename")
expect("setsar=1" in crop, "sample aspect ratio normalised")

print("\n=== ass timecodes ===")
for secs, want in [(0.0, "0:00:00.00"), (1.5, "0:00:01.50"), (61.25, "0:01:01.25"),
                   (3661.0, "1:01:01.00"), (-5.0, "0:00:00.00")]:
    got = _ass_time(secs)
    expect(got == want, f"_ass_time({secs}) == {want} (got {got})")
expect(_ass_time(1.999) == "0:00:02.00", "centisecond rounding carries into seconds")

print("\n=== caption wrapping ===")
w = wrap_caption("This is a fairly long caption line that must wrap", 20, 2)
print(f"  {w!r}")
expect(r"\N" in w, "long text wraps onto a second line")
expect(len(w.split(r"\N")) <= 2, "never exceeds max_lines")
expect(wrap_caption("", 20, 2) == "", "empty text yields empty caption")
expect(r"\N" not in wrap_caption("short line", 40, 2), "short text stays on one line")

# REGRESSION: burned captions used to run off BOTH edges of the frame.
# wrap_caption capped the line COUNT but then joined every leftover line into
# the last one with no length cap ("cram the rest into the last"), so any cue
# longer than max_chars_per_line * max_lines produced an unbounded final line.
# The assertions above never caught it because the line count stayed correct --
# only the length was wrong. Found by rendering real speech and looking at the
# pixels: a 72-character spoken sentence rendered as a line cut off at both
# edges. Short custom captions and the sine-wave fixture never reach the
# cram branch, which is why this survived every prior test run.
def _worst_line(text, width=26, lines=2):
    out = wrap_caption(text, width, lines)
    return max((len(ln) for ln in out.split(r"\N")), default=0)

# ABSOLUTE bound, measured off rendered 1080-wide frames: 29 chars sits inside
# with margin, 32 reaches the frame edge with none. Deliberately NOT derived
# from captions.OVERFLOW_TOLERANCE -- the first version of this test computed
# the bound from that constant, which made it self-referential and therefore
# vacuous: widening the tolerance widened the bound and nothing failed. A
# regression guard must not move when the thing it guards moves.
_FRAME_EDGE_CHARS = 32
_bound = _FRAME_EDGE_CHARS
_overflowing = "Everyone obsesses over the look, the first three seconds, the thumbnail."
expect(_worst_line(_overflowing) <= _bound,
       f"a long spoken sentence never exceeds {_bound} chars on any line")
expect(len(wrap_caption(_overflowing, 26, 2).split(r"\N")) <= 2,
       "...and still respects max_lines while doing it")
# A single unbreakable token is never split by greedy wrapping, so it needs the
# same clamp -- otherwise the guarantee holds for sentences and fails for URLs.
expect(_worst_line("supercalifragilisticexpialidocious" * 3) <= _bound,
       "one unbreakable token is clamped, not left to overflow")
# Must NOT over-correct: this cue rendered correctly before the fix at 29
# chars, and truncating it would be a worse bug than the one being fixed.
_fits = wrap_caption("You have to earn every single second after the look.", 26, 2)
expect("…" not in _fits,
       "a cue that only slightly exceeds the target is widened, never truncated")
# Property check across many shapes, not just the cases already seen.
import random as _random, string as _string  # noqa: E402
_random.seed(11)
_worst = 0
for _ in range(2000):
    _t = " ".join(
        "".join(_random.choices(_string.ascii_letters, k=_random.randint(1, 40)))
        for _ in range(_random.randint(1, 14))
    )
    _worst = max(_worst, _worst_line(_t))
expect(_worst <= _bound, f"fuzzed cues never exceed {_bound} chars (worst {_worst})")

print("\n=== cue timing ===")
transcript = [
    TranscriptSegment(0.0, 5.0, "before the clip"),
    TranscriptSegment(12.0, 15.0, "inside one"),
    TranscriptSegment(16.0, 19.0, "inside two"),
    TranscriptSegment(28.0, 34.0, "straddles the end"),
    TranscriptSegment(40.0, 45.0, "after the clip"),
]
style = CaptionStyle()
cues = cues_from_transcript(transcript, clip_start=10.0, clip_end=30.0, style=style)
for c in cues:
    print(f"  {c.start:.2f}-{c.end:.2f}: {c.text!r}")
expect(len(cues) == 3, f"only in-window segments become cues (got {len(cues)})")
expect(all(c.start >= 0 for c in cues), "cues are clip-relative, never negative")
expect(abs(cues[0].start - 2.0) < 1e-6, "cue shifted by -clip_start")
expect(abs(cues[-1].end - 20.0) < 1e-6, "straddling segment trimmed to the clip end")
expect(all(a.end <= b.start for a, b in zip(cues, cues[1:])), "cues never overlap")

overlapping = [TranscriptSegment(0.0, 6.0, "one"), TranscriptSegment(4.0, 8.0, "two")]
oc = cues_from_transcript(overlapping, 0.0, 10.0, style)
expect(oc[0].end <= oc[1].start, "overlapping transcript segments are separated")

print("\n=== ass document ===")
doc = build_ass(cues, style, required_text="ACME ENERGY", play_x=1080, play_y=1920)
print("  " + "\n  ".join(doc.splitlines()[:6]))
expect("[Script Info]" in doc and "[V4+ Styles]" in doc and "[Events]" in doc,
       "ASS has all three required sections")
expect("PlayResX: 1080" in doc and "PlayResY: 1920" in doc, "canvas matches output size")
expect(doc.count("Dialogue:") == len(cues) + 1, "one dialogue per cue plus required text")
expect("Style: Required," in doc, "required text gets its own style")
expect("ACME ENERGY" in doc, "required text present")

braces = build_ass([], style, required_text="weird {braces} and \\slash")
expect(r"\{" in braces and r"\}" in braces, "ASS control characters escaped")

# A caption long enough to wrap must keep its \N as a real line break. Escaping
# it along with the rest renders a literal backslash on screen.
long_cue = [Cue(0.0, 3.0, wrap_caption("Recut and recaptioned by chat right here", 20, 2))]
wrapped_doc = build_ass(long_cue, style)
dialogue = [l for l in wrapped_doc.splitlines() if l.startswith("Dialogue:")][0]
print(f"  {dialogue}")
expect(r"\\N" not in dialogue, "wrapped line break is not double-escaped into a literal backslash")
expect(r"\N" in dialogue, "wrapped line break survives as an ASS hard break")
expect(_ass_escape(r"a\Nb") == r"a\Nb", "an existing hard break passes through untouched")
expect(_ass_escape("back\\slash") == r"back\\slash", "a real backslash is still escaped")

print("\n=== compliance rules ===")
tmp = Path(tempfile.mkdtemp(prefix="comp_"))
clip = tmp / "candidate_01.mp4"
clip.write_bytes(b"\x00" * 512)

def make_brief(audio_file=None, osd=None, tags=None, other=None,
               dmin=15.0, dmax=45.0, aspect=(9, 16)):
    return Brief(
        campaign_name="c", campaign_dir=tmp,
        required=RequiredElements(
            aspect_ratio=AspectRatio(*aspect),
            duration=DurationRange(dmin, dmax),
            audio_file=audio_file,
            use_source_audio=audio_file is None,
            on_screen_text=osd,
            hashtags=tags or [],
            other=other or [],
        ),
    )

def info_for(w=1080, h=1920, dur=20.0, audio=True):
    return MediaInfo(path=clip, duration=dur, width=w, height=h, fps=30.0,
                     has_video=True, has_audio=audio,
                     video_codec="h264", audio_codec="aac" if audio else None)

r = check_compliance(make_brief(), clip, info=info_for())
print(f"  clean: {r.summary()}")
expect(r.compliant, "compliant clip has no failures")
expect(any(x.element == "Duration" and x.status is Status.PASS for x in r.results),
       "duration verified as PASS")

r = check_compliance(make_brief(), clip, info=info_for(dur=60.0))
expect(not r.compliant, "over-length clip fails")
expect(any("OUTSIDE" in x.detail for x in r.failures), "failure explains the window")

r = check_compliance(make_brief(), clip, info=info_for(w=1920, h=1080))
expect(not r.compliant, "wrong aspect ratio fails")

r = check_compliance(make_brief(), clip, info=info_for(audio=False))
expect(not r.compliant, "missing audio fails")

# required audio: renderer used the right file vs the wrong one
audio = tmp / "track.mp3"; audio.write_bytes(b"\x00" * 16)
r = check_compliance(make_brief(audio_file=audio), clip, info=info_for(),
                     audio_source="track.mp3")
got = [x for x in r.results if x.element == "Required audio track"][0]
print(f"  required audio (match): {got.status.value}")
expect(got.status is Status.MANUAL, "matching required track is MANUAL, not auto-PASS")
expect(r.compliant, "matching required track is not a violation")

r = check_compliance(make_brief(audio_file=audio), clip, info=info_for(),
                     audio_source="source")
expect(not r.compliant, "wrong audio track is a verified FAIL")

# hashtags and on-screen text can never be auto-verified
r = check_compliance(make_brief(osd="ACME", tags=["#ad"], other=["show the can"]),
                     clip, info=info_for(), required_text_burned=True)
manual_elements = {x.element for x in r.manual}
print(f"  manual: {sorted(manual_elements)}")
expect("Required hashtags/mentions" in manual_elements, "hashtags are MANUAL")
expect("Required on-screen text" in manual_elements, "on-screen text is MANUAL")
expect("Other REQUIRED item" in manual_elements, "verbatim other items are MANUAL")
expect(all(x.status is not Status.PASS for x in r.manual), "no MANUAL item is a PASS")
expect(r.compliant, "MANUAL items are not violations, but stay unticked")

r = check_compliance(make_brief(), tmp / "missing.mp4", info=None)
expect(not r.compliant, "missing file fails without needing ffmpeg")

print("\n=== quality inspection narrates its own checks ===")
# inspect_clip runs several ffmpeg-backed checks; each is named before it runs
# so a caller can show which is in flight. The names are a CONTRACT with
# app.js's label map -- an unlabelled one renders as a blank line, so the set
# is pinned here rather than left to drift.
from clipper.quality import inspect_clip  # noqa: E402

from clipper.media import ffmpeg_path as _qual_ffmpeg  # noqa: E402
from clipper.media import run as _qual_run  # noqa: E402

_QUALITY_STEPS = {"sharpness", "audio", "black_frames"}

# A tiny real clip WITH an audio track: the audio check needs one, and a
# silent file would exercise a different branch than a rendered clip does.
_ff_for_quality = _qual_ffmpeg()
_quality_clip = tmp / "quality_probe.mp4"
if _ff_for_quality:
    _qual_run([
        _ff_for_quality, "-hide_banner", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-t", "2", "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-shortest", str(_quality_clip),
    ], timeout=120)

_JS = (Path(__file__).resolve().parent.parent / "clipper" / "webui" / "static"
       / "app.js").read_text(encoding="utf-8")
for _name in _QUALITY_STEPS:
    expect(f"{_name}:" in _JS,
           f"app.js has a label for the {_name!r} check -- an unlabelled step "
           f"renders as a blank line in the activity log")

if not _ff_for_quality:
    print("SKIP: ffmpeg not on PATH")
else:
    _steps = []
    try:
        inspect_clip(_quality_clip, None, on_step=_steps.append)
    except Exception as _exc:  # noqa: BLE001 - reported, never skipped
        expect(False, f"inspect_clip ran ({type(_exc).__name__}: {_exc})")
    expect(set(_steps) == _QUALITY_STEPS,
           f"every check announces itself, and announces nothing that is not "
           f"a real check (got {_steps})")
    expect(len(_steps) == len(set(_steps)),
           "each check announces itself exactly once")

    # A listener that raises must not cost the user their quality report --
    # the report is advisory, but losing it to a broken progress display would
    # be a bug in the display, not the report.
    def _angry_step(_name):
        raise RuntimeError("listener exploded")
    _rep = inspect_clip(_quality_clip, None, on_step=_angry_step)
    expect(_rep is not None and _rep.checks,
           "a listener raising on every step still returns a full report")

print("\n=== ffmpeg progress reporting ===")
# run_with_progress takes the Popen path; run() does not. The two things that
# would silently break: percent going wrong, and a FAILING encode losing its
# stderr (the Popen path drains two pipes concurrently, and getting that wrong
# deadlocks or truncates).
from clipper.media import ffmpeg_path, run_with_progress  # noqa: E402
from clipper.errors import MediaError  # noqa: E402

_ff = ffmpeg_path()
if not _ff:
    print("SKIP: ffmpeg not on PATH")
else:
    _out = tmp / "progress_probe.mp4"
    _seen = []
    run_with_progress(
        [_ff, "-hide_banner", "-nostdin", "-y", "-f", "lavfi",
         "-i", "testsrc=size=320x240:rate=15", "-t", "3",
         "-c:v", "libx264", "-preset", "ultrafast", str(_out)],
        total_seconds=3.0, on_progress=_seen.append, timeout=120,
    )
    expect(_out.is_file() and _out.stat().st_size > 0,
           "run_with_progress still produces the file it was asked for")
    expect(_seen and all(0 <= p <= 99 for p in _seen),
           f"percent stays in 0..99 -- never 100 before the process exits, "
           f"which would read as a hang while it muxes ({_seen[:4]}...)")
    expect(_seen == sorted(_seen), f"percent never goes backwards ({_seen})")

    # No listener => the plain blocking run(), so the CLI and every test take
    # none of the Popen path's risk.
    _out2 = tmp / "progress_none.mp4"
    run_with_progress(
        [_ff, "-hide_banner", "-nostdin", "-y", "-f", "lavfi",
         "-i", "testsrc=size=160x120:rate=10", "-t", "1",
         "-c:v", "libx264", "-preset", "ultrafast", str(_out2)],
        total_seconds=1.0, on_progress=None, timeout=120,
    )
    expect(_out2.is_file(), "with no listener it delegates to run() and still works")

    # The regression that matters most: a failure must still carry its stderr.
    try:
        run_with_progress(
            [_ff, "-hide_banner", "-nostdin", "-y", "-i",
             str(tmp / "nope_does_not_exist.mp4"), "-t", "1", str(tmp / "x.mp4")],
            total_seconds=1.0, on_progress=lambda p: None, timeout=60,
        )
        expect(False, "a failing encode raises MediaError")
    except MediaError as _exc:
        _msg = str(_exc)
        expect("ffmpeg stderr" in _msg,
               "a failed encode still carries its stderr tail through the "
               "Popen path -- the whole point of draining both pipes")
        expect("nope_does_not_exist" in _msg,
               "...and the stderr actually names the cause")
        expect("@ 0x" not in _msg and "@ 000" not in _msg,
               "the pointer strip applies here too, so this failure is as "
               "deterministic as run()'s")

    # A listener that throws must not take the encode down with it.
    _out3 = tmp / "progress_angry.mp4"
    def _angry(_pct):
        raise RuntimeError("listener exploded")
    run_with_progress(
        [_ff, "-hide_banner", "-nostdin", "-y", "-f", "lavfi",
         "-i", "testsrc=size=160x120:rate=10", "-t", "2",
         "-c:v", "libx264", "-preset", "ultrafast", str(_out3)],
        total_seconds=2.0, on_progress=_angry, timeout=120,
    )
    expect(_out3.is_file(),
           "a listener raising on every tick never kills an encode that is "
           "already writing a file")

print("\n=== ffmpeg stderr is deterministic ===")
# ffmpeg tags log lines with the address of the context that emitted them.
# That address changes every process, so the SAME failure used to render as
# different bytes on every page load -- and the dashboard shows this text, so
# a full page load and a fragment swap of one broken clip disagreed
# byte-for-byte. Stripped at the source in media.run().
_a = "[mov,mp4,m4a,3gp,3g2,mj2 @ 000001c42c1ff780] moov atom not found"
_b = "[mov,mp4,m4a,3gp,3g2,mj2 @ 000002242efaf680] moov atom not found"
expect(
    _strip_context_pointers(_a) == _strip_context_pointers(_b),
    "two runs of the same failure produce identical text once the per-process "
    "context pointer is stripped",
)
expect(
    _strip_context_pointers(_a) == "[mov,mp4,m4a,3gp,3g2,mj2] moov atom not found",
    "the demuxer tag and the message survive -- only the pointer goes",
)
expect(
    _strip_context_pointers("[libx264 @ 0x7f8e2c00a200] using SAR=1/1")
    == "[libx264] using SAR=1/1",
    "the 0x-prefixed spelling (non-Windows ffmpeg builds) is stripped too",
)
for _keep in (
    "Duration: 00:00:10.01, start: 0.000000, bitrate: 2500 kb/s",
    "frame=  240 fps= 30 q=28.0 size=    1024kB time=00:00:08.00",
    "no pointer here at all",
):
    expect(
        _strip_context_pointers(_keep) == _keep,
        f"ordinary ffmpeg output is left alone ({_keep[:32]!r})",
    )

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All render/caption/compliance tests passed.")
