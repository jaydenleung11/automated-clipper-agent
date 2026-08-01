"""End-to-end: filled brief -> parse -> candidates -> report files.

Skips the ffmpeg stage by feeding synthetic signals, so this exercises the
brief parser, style profile, generator and both report writers together.
"""
import sys, tempfile, math
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, ROOT)

from clipper.brief import parse_brief
from clipper.candidates import generate_for_brief
from clipper.style import build_style_profile
from clipper.report import write_candidates_json, write_run_report
from clipper.requirements_config import load_global_requirements
from clipper.media import MediaInfo
from clipper.models import SignalSet, TranscriptSegment

FILLED = """# Campaign Brief

## Basics
- **Campaign name:** Acme Energy Drink Q3
- **Source platform (Whop group):** Clipping Culture
- **Target posting platform(s):** TikTok / IG Reels
- **Payout structure:** $2 per 1k views
- **Source footage file(s):** podcast_ep12.mp4

---

## REQUIRED elements (non-negotiable - breaking these = rejection)
- **Required audio:** none specified - use source audio
- **Required on-screen text/captions:** "ACME ENERGY" in first 3 seconds
- **Required hashtags/tags:** #AcmeEnergy #ad @acmedrinks
- **Required format/aspect ratio:** 9:16
- **Min/max duration:** 15-45s
- **Other hard requirements from the brief:** Must show the can on screen at least once
  No competitor brands visible

## Creative / optional guidance (flexible - use judgment)
- **Tone/vibe:** funny, high energy
- **What kind of moment to clip:** punchy one-liners
- **CTA to include (if any):** link in bio

---

## Style reference (fill in before generating clips)
> Quick pass on top-performing clips before cutting.

- **Reference post(s) looked at:** @creator viral clip, 2.1M views
- **Why it went viral / worked:** strong hook in the first 3 seconds
- **Editing patterns to borrow:** fast cuts, subtitle burns on every line, zoom punch on jokes

---

## Quality & safety checklist (pulled from Global Campaign Requirements)

- [x] Clean visuals, no blur/artifacts
- [ ] Clean audio, no clipping/distortion
- [ ] Nothing NSFW, no hate/harassment/misleading claims
- [ ] Likes will be visible on the post (not hidden)
- [ ] I can commit to keeping this post live 30 days
- [ ] My page/post audience is primarily Tier 1-2 countries
- [ ] I can realistically hit 0.20% engagement rate on this post

---

## Notes for the tool
- **Number of candidate clips wanted:** 3-5
- **Anything to avoid clipping:** the divorce story, competitor mentions
"""

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")

tmp = Path(tempfile.mkdtemp(prefix="clipper_e2e_"))
camp = tmp / "acme_q3"
camp.mkdir()
(camp / "brief.md").write_text(FILLED, encoding="utf-8")
(camp / "podcast_ep12.mp4").write_bytes(b"\x00" * 2048)   # placeholder, never probed here
(camp / "platform.txt").write_text("YouTube Shorts\n", encoding="utf-8")

brief, issues = parse_brief(camp)
print("\n--- parsed brief ---")
print(f"  name       : {brief.campaign_name}")
print(f"  platforms  : {brief.target_platforms}")
print(f"  aspect     : {brief.required.aspect_ratio}")
print(f"  duration   : {brief.required.duration}")
print(f"  audio      : source={brief.required.use_source_audio} file={brief.required.audio_file}")
print(f"  osd text   : {brief.required.on_screen_text}")
print(f"  hashtags   : {brief.required.hashtags}  mentions: {brief.required.mentions}")
print(f"  other req  : {brief.required.other}")
print(f"  count      : {brief.candidate_count}")
print(f"  avoid      : {brief.avoid_notes}")
print(f"  sources    : {[p.name for p in brief.source_files]}")
print(f"  checklist  : {len(brief.quality_checklist)} items, "
      f"{sum(1 for c in brief.quality_checklist if c.checked)} ticked")
print("\n--- issues ---")
print(issues.format() or "  (none)")

expect(not issues.has_errors, "filled brief parses with no blocking errors")
expect(brief.campaign_name == "Acme Energy Drink Q3", "campaign name read")
expect(brief.required.duration.min_s == 15 and brief.required.duration.max_s == 45, "duration 15-45s")
expect(brief.required.hashtags == ["#AcmeEnergy", "#ad"], "hashtags parsed")
expect(brief.required.mentions == ["@acmedrinks"], "mention parsed")
expect(brief.required.use_source_audio, "'none specified' audio -> use source audio")
expect("ACME ENERGY" in (brief.required.on_screen_text or ""), "required on-screen text read")
expect(len(brief.required.other) == 2, f"both 'other REQUIRED' lines captured (got {len(brief.required.other)})")
expect(brief.candidate_count == 5, "3-5 -> 5 candidates")
expect("YouTube Shorts" in brief.target_platforms, "platform.txt merged into targets")
expect(len(brief.quality_checklist) == 7, f"7 checklist items (got {len(brief.quality_checklist)})")
expect(brief.source_files and brief.source_files[0].name == "podcast_ep12.mp4", "source resolved")

profile = build_style_profile(brief)
print("\n--- style profile ---")
for line in profile.describe():
    print("  " + line)
expect(profile.wants_burned_subtitles, "'subtitle burns on every line' -> burn-subtitles hint")
expect(profile.wants_zoom_punch, "'zoom punch' -> zoom hint")
expect(profile.wants_fast_cuts, "'fast cuts' -> fast-cut hint")
expect(profile.hook_weight > 1.0, "'strong hook' raises hook weight")
expect(profile.duration_bias < 0.45, "fast-cut style biases toward shorter clips")

# synthetic signals for the placeholder source
sig = SignalSet(source=brief.source_files[0], duration=200.0, audio_hop_s=0.1)
sig.scene_cuts = [float(t) for t in range(6, 200, 11)]
rms, t = [], 0.0
while t < 200.0:
    v = 0.18 + 0.6 * math.exp(-((t - 60) ** 2) / 50) + 0.55 * math.exp(-((t - 140) ** 2) / 50)
    rms.append((round(t, 2), min(1.0, v)))
    t += 0.1
sig.audio_rms = rms
lines = [
    "This stuff is literally insane, nobody believes me when I say it.",
    "Um, so, you know, kind of just a normal day I guess.",
    "What happened next? [laughs] Absolutely wild.",
    "I went through a divorce that year and it was rough.",
]
segs, t = [], 0.0
i = 0
while t + 6 <= 200.0:
    segs.append(TranscriptSegment(t, t + 5.5, lines[i % len(lines)]))
    t += 6.0; i += 1
sig.transcript = segs
sig.available = {"scenes": True, "audio_energy": True, "transcript": True}

cands, notes = generate_for_brief(brief, [sig], profile)
print("\n--- candidates ---")
for c in cands:
    print(f"  {c.slug()} {c.segment} score={c.score:.3f}")
    print(f"      why: {'; '.join(c.reasons)}")
for n in notes:
    print(f"  note: {n}")

expect(len(cands) > 0, f"generated candidates (got {len(cands)})")
expect(all(14.5 <= c.duration <= 45.5 for c in cands), "all candidates within 15-45s")
expect(not any("divorce" in c.transcript_text.lower() for c in cands),
       "'the divorce story' avoid-term excluded")

info = MediaInfo(path=brief.source_files[0], duration=200.0, width=1920, height=1080,
                 fps=30.0, has_video=True, has_audio=True,
                 video_codec="h264", audio_codec="aac", audio_sample_rate=48000)
reqs, warns = load_global_requirements()
print(f"\n--- global requirements: {len(reqs)} loaded, warnings={warns}")
expect(len(reqs) == 7, f"7 global requirements loaded (got {len(reqs)})")

out = brief.output_dir
write_candidates_json(out / "candidates.json", brief, cands, profile)
write_run_report(out / "candidates.md", brief, cands, [sig], [info], profile,
                 issues, reqs, notes, {})
expect((out / "candidates.json").is_file(), "candidates.json written")
expect((out / "candidates.md").is_file(), "candidates.md written")

report = (out / "candidates.md").read_text(encoding="utf-8")
expect("Manual pre-submission checklist" in report, "report contains the manual checklist")
expect("0.20% engagement" in report, "report carries the engagement-rate requirement")
expect("Likes must be visible" in report, "report carries the likes-visible requirement")
expect("#AcmeEnergy" in report, "report echoes the required hashtags")

print("\n--- report preview (first 60 lines) ---")
for line in report.splitlines()[:60]:
    print("  " + line)

print(f"\nreport at: {out / 'candidates.md'}")
print("=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("End-to-end test passed.")

