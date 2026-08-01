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

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All candidate-generator tests passed.")

