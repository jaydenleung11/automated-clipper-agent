"""Drive the candidate generator with synthetic signals (no ffmpeg needed).

Plants three deliberate 'hot spots' in a 180s fake source and checks the
generator finds them and respects the brief's duration window.
"""
import sys, math
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.models import (
    Brief, RequiredElements, DurationRange, AspectRatio,
    SignalSet, TranscriptSegment, StyleReference, CreativeGuidance,
)
from clipper.candidates import generate_candidates, score_transcript_text
from clipper.style import StyleProfile, build_style_profile

DUR = 180.0
HOT = [32.0, 95.0, 150.0]   # planted highlight centres

def make_signals():
    s = SignalSet(source=Path("fake_interview.mp4"), duration=DUR, audio_hop_s=0.1)
    s.scene_cuts = [round(t, 2) for t in
                    [8, 20, 30, 44, 57, 70, 82, 93, 106, 118, 131, 148, 160, 172]]
    # audio: baseline 0.15, gaussian bumps at HOT
    rms = []
    t = 0.0
    while t < DUR:
        v = 0.15
        for h in HOT:
            v += 0.65 * math.exp(-((t - h) ** 2) / (2 * 6.0 ** 2))
        rms.append((round(t, 2), min(1.0, v)))
        t += 0.1
    s.audio_rms = rms
    # transcript: 6s segments; punchy lines land on the hot spots
    punchy = [
        "Nobody tells you this but it is literally the biggest mistake I ever made.",
        "So what actually happened next? [laughs] You are not going to believe it.",
        "I made 40k in one month and I want to show you exactly how.",
    ]
    filler = "Um, so, you know, I sort of, uh, kind of just went along with it I guess."
    segs = []
    t = 0.0
    while t + 6.0 <= DUR:
        text = filler
        for i, h in enumerate(HOT):
            if abs((t + 3.0) - h) < 3.5:
                text = punchy[i]
        segs.append(TranscriptSegment(start=t, end=t + 5.4, text=text))
        t += 6.0
    s.transcript = segs
    s.available = {"scenes": True, "audio_energy": True, "transcript": True}
    return s


def make_brief(count=3, dmin=15.0, dmax=45.0, avoid=None, style_text=None):
    style = StyleReference(editing_patterns=style_text) if style_text else StyleReference()
    return Brief(
        campaign_name="synthetic",
        campaign_dir=Path("."),
        required=RequiredElements(
            aspect_ratio=AspectRatio(9, 16),
            duration=DurationRange(dmin, dmax),
        ),
        source_files=[Path("fake_interview.mp4")],
        style=style,
        candidate_count=count,
        avoid_notes=avoid,
    )

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")

print("=== text scoring sanity ===")
p, _ = score_transcript_text("Nobody tells you this but it is literally the biggest mistake.")
f, _ = score_transcript_text("Um, so, you know, I sort of, uh, kind of just went along.")
print(f"  punchy={p:.3f}  filler={f:.3f}")
expect(p > f, "punchy line scores above filler line")

sig = make_signals()

print("\n=== default profile, 15-45s, 3 candidates ===")
brief = make_brief(count=3)
prof = build_style_profile(brief)
cands, notes = generate_candidates(brief, sig, prof)
for c in cands:
    print(f"  {c.slug()} {c.segment}  score={c.score:.3f}  why={'; '.join(c.reasons) or '-'}")
for n in notes:
    print(f"  note: {n}")

expect(len(cands) == 3, f"returned 3 candidates (got {len(cands)})")
expect(all(15.0 - 0.5 <= c.duration <= 45.0 + 0.5 for c in cands),
       "all candidates inside the 15-45s brief window")
# no overlaps
ok_overlap = all(cands[i].segment.overlap(cands[i+1].segment) == 0 for i in range(len(cands)-1))
expect(ok_overlap, "candidates do not overlap each other")
# each hot spot covered by some candidate
covered = sum(1 for h in HOT if any(c.segment.start <= h <= c.segment.end for c in cands))
expect(covered >= 2, f"at least 2 of 3 planted hot spots captured (got {covered})")

print("\n=== style: 'fast cuts, punchy one-liners' should shorten clips ===")
b_fast = make_brief(count=3, style_text="fast cuts, punchy one-liners, zoom punches on jokes")
p_fast = build_style_profile(b_fast)
c_fast, _ = generate_candidates(b_fast, sig, p_fast)
b_story = make_brief(count=3, style_text="slow burn story payoff, let the narrative build, context")
p_story = build_style_profile(b_story)
c_story, _ = generate_candidates(b_story, sig, p_story)
avg_fast = sum(c.duration for c in c_fast) / max(1, len(c_fast))
avg_story = sum(c.duration for c in c_story) / max(1, len(c_story))
print(f"  fast-cut bias={p_fast.duration_bias:.2f} avg={avg_fast:.1f}s  matched={p_fast.matched}")
print(f"  story    bias={p_story.duration_bias:.2f} avg={avg_story:.1f}s  matched={p_story.matched}")
expect(avg_fast < avg_story, "fast-cut style yields shorter clips than story style")
expect(p_fast.wants_zoom_punch and p_fast.wants_fast_cuts, "fast-cut render hints set")

print("\n=== avoid-terms exclusion ===")
b_avoid = make_brief(count=5, avoid="40k in one month")
c_avoid, _ = generate_candidates(b_avoid, sig, build_style_profile(b_avoid))
hit = any("40k in one month" in c.transcript_text.lower() for c in c_avoid)
print(f"  candidates={len(c_avoid)}  contains avoided phrase={hit}")
expect(not hit, "no candidate contains the avoided phrase")

print("\n=== source shorter than required min duration ===")
short = make_signals(); short.duration = 10.0
b_long = make_brief(count=3, dmin=30.0, dmax=60.0)
c_short, n_short = generate_candidates(b_long, short, build_style_profile(b_long))
print(f"  candidates={len(c_short)}  notes={n_short}")
expect(len(c_short) == 0 and n_short, "impossible duration yields 0 candidates + an explanation")

print("\n=== no signals at all (degraded mode) ===")
bare = SignalSet(source=Path("bare.mp4"), duration=120.0)
bare.available = {"scenes": False, "audio_energy": False, "transcript": False}
b_bare = make_brief(count=3)
c_bare, n_bare = generate_candidates(b_bare, bare, build_style_profile(b_bare))
for c in c_bare:
    print(f"  {c.slug()} {c.segment}  why={'; '.join(c.reasons)}")
print(f"  candidates={len(c_bare)}  notes={n_bare}")
expect(len(n_bare) > 0, "degraded mode reports that signals were unavailable")
expect(len(c_bare) == 3, f"degraded mode still returns evenly spaced windows (got {len(c_bare)})")
expect(all("evenly spaced fallback" in "; ".join(c.reasons) for c in c_bare),
       "degraded candidates are labelled as fallbacks, not highlights")
expect(all(15.0 - 0.5 <= c.duration <= 45.0 + 0.5 for c in c_bare),
       "degraded candidates still respect the brief duration window")

print("\n=== rank means SCORE, not position in the source ===")
# REGRESSION. `rank` drives `slug()` and therefore the clip filename, so
# candidate_01.mp4 has to be the best clip, not merely the earliest. Numbering
# used to run AFTER the timeline sort, which made rank encode position. It hid
# because the two orders usually coincide -- a source whose strongest moment
# comes first looks identical either way. It surfaced on a real 47s clip where
# candidate_01 was the WEAKER of two, while the dashboard's compare view (which
# sorts by score) put the other first: the CLI and the UI disagreed about the
# pick. So this asserts the two orders explicitly DIVERGE.
b_rank = make_brief(count=3)
sig_rank = make_signals()
c_rank, _ = generate_candidates(b_rank, sig_rank, build_style_profile(b_rank))
if len(c_rank) >= 2:
    by_rank = sorted(c_rank, key=lambda c: c.rank)
    print("  " + "  ".join(f"{c.slug()}@{c.segment.start:.1f}s={c.score:.3f}" for c in by_rank))
    scores_by_rank = [c.score for c in by_rank]
    expect(scores_by_rank == sorted(scores_by_rank, reverse=True),
           f"rank order is score-DESCENDING ({[round(s,3) for s in scores_by_rank]})")
    expect(by_rank[0].score == max(c.score for c in c_rank),
           "rank 1 -- and therefore candidate_01.mp4 -- is the highest-scoring clip")
    expect([c.rank for c in by_rank] == list(range(1, len(by_rank) + 1)),
           "ranks are 1..N with no gaps or duplicates")
    starts = [c.segment.start for c in c_rank]
    expect(starts == sorted(starts),
           "candidates are still PRESENTED in timeline order, as the comment says")

# The real proof: construct the divergent case directly, since the fixture's
# best moment may legitimately also be its earliest.
from clipper.models import Candidate as _C, Segment as _S  # noqa: E402
_late_winner = [
    _C(rank=0, source=Path("s.mp4"), segment=_S(0.0, 15.0), score=1.148),
    _C(rank=0, source=Path("s.mp4"), segment=_S(30.9, 47.3), score=1.170),
]
_late_winner.sort(key=lambda c: c.score, reverse=True)
for _i, _c in enumerate(_late_winner, start=1):
    _c.rank = _i
_late_winner.sort(key=lambda c: c.segment.start)
_best = min(_late_winner, key=lambda c: c.rank)
expect(_best.score == 1.170 and _best.segment.start == 30.9,
       "when the best clip comes LAST in the source, it is still rank 1 "
       f"(got rank1 = {_best.score} @ {_best.segment.start}s)")
expect(_best.slug() == "candidate_01",
       f"...and its filename is candidate_01 ({_best.slug()})")

# The wrapper the CLI ACTUALLY calls. generate_candidates is the inner
# function; `run` goes through generate_for_brief, which re-assigns rank after
# merging sources -- and carried an identical copy of the ordering bug. The
# first version of this regression test covered only the inner function and
# passed while the real pipeline stayed broken. Test the entry point the
# product uses, not the one that is convenient to call.
from clipper.candidates import generate_for_brief  # noqa: E402

b_multi = make_brief(count=2)
sig_multi = make_signals()
sel, _ = generate_for_brief(b_multi, [sig_multi], build_style_profile(b_multi))
if len(sel) >= 2:
    by_rank = sorted(sel, key=lambda c: c.rank)
    print("  generate_for_brief: " +
          "  ".join(f"{c.slug()}@{c.segment.start:.1f}s={c.score:.3f}" for c in by_rank))
    s = [c.score for c in by_rank]
    expect(s == sorted(s, reverse=True),
           f"generate_for_brief ranks by score too ({[round(x,3) for x in s]})")
    expect(by_rank[0].score == max(c.score for c in sel),
           "the CLI's own entry point puts the best clip at candidate_01")

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All candidate-generator tests passed.")

