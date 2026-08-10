"""Tests for the chat refinement layer: state, guardrail wiring, tool schemas.

These run without ffmpeg. The parts that need a real encoder (the actual
re-render) are exercised by driving a campaign folder manually; what is tested
here is everything around it -- argument handling, state round-tripping,
caption pacing, boundary snapping, and above all that a request breaking a
REQUIRED element is carried out *and* reported rather than silently allowed or
silently refused.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.captions import PRESETS
from clipper.clip_state import (
    AUDIO_BRIEF, AUDIO_SOURCE, ClipEdit, ClipStateStore, EditRecord,
)
from clipper.compliance import Status, check_compliance
from clipper.media import MediaInfo
from clipper.models import (
    AspectRatio, Brief, Candidate, DurationRange, RequiredElements, Segment,
    SignalSet, TranscriptSegment,
)
from clipper.report import read_candidates_json, write_candidates_json
from clipper.signals_cache import load_signals, save_signals
from clipper.style import StyleProfile
from clipper.tools import (
    NOT_BUILT, TOOL_SCHEMAS, ToolResult, _boundaries, _normalize_clip_id,
    _not_built_lines, _snap, _synthetic_transcript, _transcript_in_window,
)

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


tmp = Path(tempfile.mkdtemp(prefix="tools_"))

print("=== clip id normalisation ===")
for raw, want in [
    ("candidate_01", "candidate_01"), ("candidate_1", "candidate_01"),
    ("CANDIDATE_02", "candidate_02"), ("clip 3", "candidate_03"),
    ("4", "candidate_04"), (" candidate_10 ", "candidate_10"), (7, "candidate_07"),
]:
    got = _normalize_clip_id(raw)
    expect(got == want, f"{raw!r} -> {want} (got {got})")

try:
    _normalize_clip_id("the second one")
    expect(False, "un-numbered id raises")
except Exception as exc:
    expect("Could not read a clip number" in str(exc), "un-numbered id raises a clear error")

print("\n=== boundary snapping ===")
signals = SignalSet(
    source=Path("s.mp4"), duration=60.0,
    scene_cuts=[5.0, 22.0, 41.0],
    transcript=[TranscriptSegment(10.0, 14.0, "one"), TranscriptSegment(30.0, 33.0, "two")],
)
points = _boundaries(signals)
expect(points == [5.0, 10.0, 14.0, 22.0, 30.0, 33.0, 41.0], f"boundaries merged+sorted: {points}")
expect(_snap(21.6, points) == 22.0, "snaps to a nearby shot change")
expect(_snap(30.4, points) == 30.0, "snaps to a nearby speech start")
expect(_snap(26.0, points) == 26.0, "leaves a value with no boundary in tolerance alone")
expect(_snap(12.0, []) == 12.0, "no boundaries means no snapping")

print("\n=== synthetic caption pacing ===")
segs = _synthetic_transcript("First line here. Second one is quite a bit longer. Third.", 10.0, 22.0)
for s in segs:
    print(f"  {s.start:.2f}-{s.end:.2f}: {s.text!r}")
expect(len(segs) == 3, f"splits on sentence boundaries (got {len(segs)})")
expect(abs(segs[0].start - 10.0) < 1e-6, "starts at the clip in-point")
expect(segs[-1].end <= 22.0 + 1e-6, "never runs past the clip out-point")
expect(all(a.end <= b.start + 1e-6 for a, b in zip(segs, segs[1:])), "chunks do not overlap")
expect(segs[1].end - segs[1].start > segs[2].end - segs[2].start,
       "longer text gets more screen time")
expect(_synthetic_transcript("   ", 0.0, 5.0) == [], "blank text yields no cues")

print("\n=== transcript window extraction ===")
text = _transcript_in_window(signals, 12.0, 31.0)
expect(text == "one two", f"straddling segments included (got {text!r})")
expect(_transcript_in_window(signals, 50.0, 55.0) == "", "empty window yields empty text")
expect(_transcript_in_window(None, 0.0, 10.0) == "", "no signals yields empty text")

print("\n=== clip edit state ===")
cand = Candidate(rank=3, source=Path("a/s.mp4"), segment=Segment(4.0, 20.0), score=0.7,
                 reasons=["loud"], transcript_text="hello")
edit = ClipEdit.from_candidate(cand)
expect(edit.clip_id == "candidate_03", "seeded from the candidate's slug")
expect((edit.start, edit.end) == (4.0, 20.0), "seeded with the candidate's window")
expect(edit.audio_track == AUDIO_BRIEF, "audio defaults to whatever the brief says")
expect(edit.revision == 0, "unedited clips are revision 0")

edit.record("recut", "made it shorter")
edit.record("update_audio", "swapped the track", violations=["Required audio track"])
expect(edit.revision == 2, "each edit bumps the revision")
expect(edit.history[-1].violations == ["Required audio track"], "violations recorded per edit")

edit.caption_preset = "bold_punch"
edit.caption_offset_s = -0.5
edit.audio_track = AUDIO_SOURCE
desc = edit.describe()
print(f"  {desc}")
expect("bold_punch" in desc and "-0.50s" in desc and "audio=source" in desc,
       "describe() surfaces the settings that matter")

print("\n=== state round trip ===")
store = ClipStateStore(tmp / "clip_state.json")
edit.last_required_text_burned = False
edit.last_audio_source = "source"
store.put(edit)
store.save()

reloaded = ClipStateStore.load(tmp)
back = reloaded.get("candidate_03")
expect(back is not None, "state reloads from disk")
expect(back.revision == 2 and len(back.history) == 2, "revision and history survive")
expect(back.caption_preset == "bold_punch", "caption settings survive")
expect(back.last_required_text_burned is False,
       "the renderer's on-screen-text record survives (False, not None)")
expect(back.last_audio_source == "source", "the renderer's audio record survives")

detached = reloaded.copy_of("candidate_03")
detached.start = 999.0
detached.caption_overrides["font_size"] = 10
expect(reloaded.get("candidate_03").start != 999.0,
       "copy_of is detached -- a failed render cannot half-apply state")
expect("font_size" not in reloaded.get("candidate_03").caption_overrides,
       "copy_of deep-copies the overrides dict")

bad = tmp / "bad"
bad.mkdir()
(bad / "clip_state.json").write_text("{not json", encoding="utf-8")
broken = ClipStateStore.load(bad)
expect(broken.edits == {} and broken.load_note, "corrupt state starts fresh and says so")

print("\n=== signals cache round trip ===")
sig = SignalSet(
    source=Path("a/s.mp4"), duration=60.0, scene_cuts=[1.5, 9.25],
    audio_rms=[(0.0, 0.12345), (0.1, 0.9)], audio_hop_s=0.1,
    transcript=[TranscriptSegment(2.0, 4.5, "spoken words")],
    available={"scenes": True}, notes=["a note"],
)
save_signals(tmp, [sig])
loaded, note = load_signals(tmp)
expect(note is None, "clean cache loads without a note")
got = loaded[str(Path("a/s.mp4"))]
expect(got.duration == 60.0 and got.scene_cuts == [1.5, 9.25], "scene cuts survive")
expect(got.transcript[0].text == "spoken words", "timed transcript survives -- recuts keep captions")
expect(got.audio_rms[0][1] == 0.1234 or got.audio_rms[0][1] == 0.1235, "rms rounded, not dropped")

missing, note = load_signals(tmp / "nope")
expect(missing == {} and "re-cuts cannot rebuild speech captions" in note,
       "missing cache is a note, never a crash")

print("\n=== candidates.json round trip ===")
brief_dir = tmp / "camp"
brief_dir.mkdir()
brief = Brief(
    campaign_name="c", campaign_dir=brief_dir,
    required=RequiredElements(
        aspect_ratio=AspectRatio(9, 16), duration=DurationRange(15.0, 30.0),
        on_screen_text="BUY NOW", hashtags=["#ad"],
    ),
)
cands = [
    Candidate(rank=1, source=Path("a/s.mp4"), segment=Segment(1.0, 20.0), score=0.9,
              signal_scores={"audio": 0.5}, reasons=["r1"], transcript_text="t1",
              adjustments=["trimmed"]),
]
cj = tmp / "candidates.json"
write_candidates_json(cj, brief, cands, StyleProfile())
back = read_candidates_json(cj)
expect(len(back) == 1, "one candidate round-trips")
expect(back[0].slug() == "candidate_01", "slug reconstructed")
expect(back[0].signal_scores == {"audio": 0.5}, "signal scores survive the round trip")
expect(back[0].adjustments == ["trimmed"], "adjustments survive the round trip")

print("\n=== guardrail: on-screen text is tri-state ===")
clip = tmp / "candidate_01.mp4"
clip.write_bytes(b"\x00" * 256)

def info_for(dur=20.0):
    return MediaInfo(path=clip, duration=dur, width=1080, height=1920, fps=30.0,
                     has_video=True, has_audio=True, video_codec="h264", audio_codec="aac")

r = check_compliance(brief, clip, info=info_for(), required_text_burned=True)
osd = [x for x in r.results if x.element == "Required on-screen text"][0]
expect(osd.status is Status.MANUAL, "burned required text is MANUAL (pixels are not OCR'd)")
expect(r.compliant, "burned required text is not a violation")

r = check_compliance(brief, clip, info=info_for(), required_text_burned=False)
osd = [x for x in r.results if x.element == "Required on-screen text"][0]
print(f"  not burned -> {osd.status.value}: {osd.detail}")
expect(osd.status is Status.FAIL,
       "verifiably NOT burning required text is a FAIL, not a soft manual note")
expect(not r.compliant, "turning captions off on a text-required brief breaks the brief")

r = check_compliance(brief, clip, info=info_for(), required_text_burned=None)
osd = [x for x in r.results if x.element == "Required on-screen text"][0]
expect(osd.status is Status.MANUAL, "unrecorded is MANUAL -- unknown is not the same as absent")

print("\n=== tool result shape ===")
res = ToolResult(ok=True, tool="recut", message="done", clip_id="candidate_01",
                 violations=["Duration"])
d = res.to_dict()
expect(d["breaks_brief"] is True, "a result with violations reports breaks_brief")
expect(json.dumps(d), "the result serialises to JSON for the model")
expect(ToolResult(ok=True, tool="t", message="m").breaks_brief is False,
       "a clean result does not claim to break the brief")

print("\n=== tool schemas ===")
names = [t["name"] for t in TOOL_SCHEMAS]
print(f"  {names}")
required_tools = {
    "recut", "list_alternate_moments", "update_captions", "update_audio",
    "set_framing", "adjust_pacing", "check_requirement_compliance",
    "place_image_overlay", "remove_image_overlay",
}
expect(set(names) == required_tools, "all nine tools are declared")
expect(len(names) == len(set(names)), "no duplicate tool names")
for schema in TOOL_SCHEMAS:
    expect(bool(schema.get("description")), f"{schema['name']} has a description")
    props = schema["input_schema"]["properties"]
    for req in schema["input_schema"].get("required", []):
        expect(req in props, f"{schema['name']}: required arg {req!r} is declared")
    expect(json.dumps(schema), f"{schema['name']} schema is JSON-serialisable")

caption_style = [t for t in TOOL_SCHEMAS if t["name"] == "update_captions"][0]
expect("bold_punch" in caption_style["input_schema"]["properties"]["style"]["description"],
       "the caption schema names the real presets")
expect(all(p in PRESETS for p in ("default", "bold_punch", "boxed", "minimal", "top")),
       "the presets named in the schema actually exist")

print("\n=== tool descriptions steer, and errors name the right alternative ===")
# Symptom vocabulary, not tool jargon: users describe what they SEE. A model
# with no matching description performs the nearest edit instead of declining,
# which is the failure that produced a null-argument recut in the field.
by_tool = {t["name"]: t["description"].lower() for t in TOOL_SCHEMAS}
for tool_name, phrase in [
    ("set_framing", "cut off"),
    ("set_framing", "landscape"),
    ("update_captions", "late"),
    ("adjust_pacing", "too long"),
    ("recut", "0:42"),
    ("list_alternate_moments", "right now"),
]:
    expect(phrase in by_tool[tool_name],
           f"{tool_name} description carries the symptom {phrase!r}")

# The two tools whose scope is easiest to overstate must keep denying what they
# cannot do, in the text the model actually reads.
expect("does not change the output aspect ratio" in by_tool["set_framing"],
       "set_framing denies changing the aspect ratio (a REQUIRED element)")
expect("does not add internal jump cuts or change playback speed"
       in by_tool["adjust_pacing"],
       "adjust_pacing's scope limit survives the vocabulary rewrite")

# NOT_BUILT is a promise of absence. An entry naming a tool that DOES exist
# would make the model decline something it could actually do.
expect(NOT_BUILT, "the not-built registry is non-empty")
for ask in NOT_BUILT:
    expect(ask not in {t["name"] for t in TOOL_SCHEMAS},
           f"not-built entry {ask!r} is not also a real tool")
expect(any("aspect ratio" in a for a in NOT_BUILT),
       "changing the required aspect ratio is explicitly declared out of scope")
expect(len(_not_built_lines()) == len(NOT_BUILT),
       "every not-built entry reaches the prompt")

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All chat-layer tool tests passed.")
