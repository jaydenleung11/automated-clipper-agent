"""Tests for the optional Higgsfield polish step.

Runs without ffmpeg and without any MCP connection: the media prober is
injected, so the brief-verification rules are exercised directly.
"""
import sys, json, tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.models import (
    Brief, RequiredElements, DurationRange, AspectRatio, Candidate, Segment,
    StyleReference,
)
from clipper.media import MediaInfo
from clipper.style import build_style_profile
from clipper.polish import (
    assess_eligibility, TrialStatus, write_polish_manifest,
    verify_polish_results, append_usage_log, sha256_file,
)

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


def make_brief(tmp, style_text=None, dmin=15.0, dmax=45.0, osd=None, aspect=(9, 16)):
    return Brief(
        campaign_name="polish test",
        campaign_dir=tmp,
        required=RequiredElements(
            aspect_ratio=AspectRatio(*aspect),
            duration=DurationRange(dmin, dmax),
            on_screen_text=osd,
        ),
        source_files=[tmp / "src.mp4"],
        style=StyleReference(editing_patterns=style_text) if style_text else StyleReference(),
        candidate_count=2,
    )


print("=== eligibility: pacing vs visual treatment ===")
tmp = Path(tempfile.mkdtemp(prefix="polish_"))

b_pacing = make_brief(tmp, "fast cuts, subtitle burns on every line, zoom punch on jokes")
e_pacing = assess_eligibility(b_pacing, build_style_profile(b_pacing))
print(f"  pacing-only -> eligible={e_pacing.eligible}: {e_pacing.reason}")
expect(not e_pacing.eligible, "pacing-only style notes do NOT trigger a restyle")

b_visual = make_brief(tmp, "anime style with neon cyberpunk grade, fast cuts")
p_visual = build_style_profile(b_visual)
e_visual = assess_eligibility(b_visual, p_visual)
print(f"  visual      -> eligible={e_visual.eligible}: {e_visual.cues if hasattr(e_visual,'cues') else e_visual.restyle_cues}")
expect(e_visual.eligible, "visual treatment notes DO trigger a restyle")
expect(p_visual.wants_fast_cuts, "pacing hints still detected alongside restyle")

b_blank = make_brief(tmp)
e_blank = assess_eligibility(b_blank, build_style_profile(b_blank))
expect(not e_blank.eligible, "blank style reference does not trigger a restyle")

print("\n=== trial gate warnings ===")
expired = TrialStatus(plan="trial", trial_start=date(2026, 7, 1), trial_days=14)
w = expired.warnings(today=date(2026, 8, 1))
print(f"  expired: {w}")
expect(any("ended" in x for x in w), "expired trial produces an explicit warning")
expect(expired.days_remaining(date(2026, 8, 1)) == -17, "days_remaining goes negative when expired")

soon = TrialStatus(plan="trial", trial_start=date(2026, 7, 20), trial_days=14)
w = soon.warnings(today=date(2026, 8, 1))
print(f"  ending soon: {w}")
expect(any("ends in" in x for x in w), "near-expiry trial warns")

paid = TrialStatus(plan="paid", trial_start=date(2026, 7, 25))
w = paid.warnings(today=date(2026, 8, 1))
print(f"  paid: {w}")
expect(any("BILLED" in x for x in w), "non-trial plan warns about billing")

unknown = TrialStatus(plan="trial", trial_start=None)
w = unknown.warnings(today=date(2026, 8, 1))
expect(any("not recorded" in x for x in w), "missing trial_start is reported, not guessed")

# The free plan is its own state, not a trial and not a paid plan. On
# 2026-08-03 `balance` reported {"credits": 10, "subscription_plan_type":
# "free"} while config said `plan: trial`. Both of the other two messages are
# actively wrong here: "may be BILLED" sends the user hunting a charge that
# cannot happen on a free plan, and the trial wording implies days remaining
# that do not exist.
free = TrialStatus(plan="free", trial_start=None)
w = free.warnings(today=date(2026, 8, 1))
print(f"  free: {w}")
expect(len(w) == 1, "the free plan reports exactly one thing, not a pile")
expect(not any("BILLED" in x for x in w),
       "a free plan is never described as billable -- calls fail, they do not charge")
expect(not any("not recorded" in x or "Trial start" in x for x in w),
       "a free plan has no trial window, so no expiry warning is emitted")
expect(any("credits" in x.lower() for x in w),
       "the free plan points at the credit allowance, which is the real limit")
# Case-insensitivity matters: the value is free-form text out of a YAML file.
expect(TrialStatus(plan="FREE").warnings(today=date(2026, 8, 1))
       == free.warnings(today=date(2026, 8, 1)),
       "plan matching is case-insensitive, as it is for the other states")

print("\n=== manifest ===")
camp = Path(tempfile.mkdtemp(prefix="polish_camp_"))
out = camp / "output"
prev = out / "previews"
prev.mkdir(parents=True)
base1 = prev / "candidate_01_src.mp4"
base1.write_bytes(b"BASECUT-ONE" * 100)
base2 = prev / "candidate_02_src.mp4"
base2.write_bytes(b"BASECUT-TWO" * 100)

brief = make_brief(camp, "anime style, neon", osd="ACME ENERGY")
cands = [
    Candidate(rank=1, source=camp / "src.mp4", segment=Segment(10.0, 30.0), score=1.0),
    Candidate(rank=2, source=camp / "src.mp4", segment=Segment(60.0, 80.0), score=0.9),
]
profile = build_style_profile(brief)
elig = assess_eligibility(brief, profile)
trial = TrialStatus(plan="trial", trial_start=date(2026, 7, 28), trial_days=14)
mpath = out / "polish_manifest.json"
manifest = write_polish_manifest(
    mpath, brief, cands, profile, elig, trial, {1: base1, 2: base2}
)
print(f"  clips in manifest: {len(manifest['clips'])}")
print(f"  restyle prompt   : {manifest['restyle_prompt']}")
expect(mpath.is_file(), "manifest written")
expect(len(manifest["clips"]) == 2, "both base cuts listed")
expect(manifest["gate"]["must_call_balance_first"] is True, "manifest mandates the balance check")
expect(manifest["clips"][0]["base_cut_sha256"] == sha256_file(base1), "base cut hashed")
expect(manifest["hard_requirements_to_preserve"]["aspect_ratio"] == "9:16",
       "hard requirements carried into the manifest")

print("\n=== verification rules ===")

def fake_probe(width=1080, height=1920, duration=20.0, audio=True):
    def _p(path):
        return MediaInfo(path=path, duration=duration, width=width, height=height,
                         fps=30.0, has_video=True, has_audio=audio,
                         video_codec="h264", audio_codec="aac" if audio else None)
    return _p

good = out / "candidate_01_restyled.mp4"
good.write_bytes(b"RESTYLED" * 50)

def results_for(path, score=0.77):
    return {
        "plan_at_run_time": "trial",
        "balance_reported": "unlimited (trial)",
        "clips": [{"slug": "candidate_01", "restyled_path": str(path), "virality_score": score}],
    }

# 1. clean pass
v, n = verify_polish_results(brief, manifest, results_for(good), prober=fake_probe())
print(f"  clean: accepted={v[0].accepted} problems={v[0].problems}")
expect(v[0].accepted, "correct restyle accepted")
expect(v[0].virality_score == 0.77, "virality score recorded")
expect(any("on-screen text" in p for p in v[0].problems),
       "required on-screen text still raises a manual-verify note")

# 2. duration drift
v, _ = verify_polish_results(brief, manifest, results_for(good), prober=fake_probe(duration=23.5))
print(f"  duration drift: accepted={v[0].accepted}")
expect(not v[0].accepted, "duration drift rejected")
expect(any("drifted" in p for p in v[0].problems), "drift explained")

# 3. wrong aspect ratio (16:9 came back)
v, _ = verify_polish_results(brief, manifest, results_for(good),
                             prober=fake_probe(width=1920, height=1080))
print(f"  wrong aspect: accepted={v[0].accepted}")
expect(not v[0].accepted, "wrong aspect ratio rejected")

# 4. audio stripped
v, _ = verify_polish_results(brief, manifest, results_for(good), prober=fake_probe(audio=False))
expect(not v[0].accepted, "missing audio rejected")

# 5. base cut tampered with
base1.write_bytes(b"TAMPERED")
v, _ = verify_polish_results(brief, manifest, results_for(good), prober=fake_probe())
print(f"  tampered base: accepted={v[0].accepted} problems={v[0].problems}")
expect(not v[0].accepted, "modified base cut rejected")
expect(any("source of truth" in p for p in v[0].problems), "tamper explained clearly")
base1.write_bytes(b"BASECUT-ONE" * 100)  # restore

# 6. missing restyled file
v, _ = verify_polish_results(brief, manifest, results_for(out / "nope.mp4"), prober=fake_probe())
expect(not v[0].accepted, "missing restyled file rejected")

# 7. no restyle returned at all -> base cut stands, not a failure
v, _ = verify_polish_results(
    brief, manifest,
    {"plan_at_run_time": "trial", "clips": [{"slug": "candidate_01", "virality_score": 0.4}]},
    prober=fake_probe())
print(f"  no restyle returned: accepted={v[0].accepted} problems={v[0].problems}")
expect(v[0].accepted, "clip with only a virality score still passes")

print("\n=== usage log ===")
v, _ = verify_polish_results(brief, manifest, results_for(good), prober=fake_probe())
log = out / "higgsfield_usage.md"
append_usage_log(log, brief, manifest, results_for(good), v)
append_usage_log(log, brief, manifest, results_for(good), v)   # second run appends
text = log.read_text(encoding="utf-8")
print(f"  log length: {len(text)} chars, runs recorded: {text.count('## Run ')}")
expect(log.is_file(), "usage log written")
expect(text.count("## Run ") == 2, "second run appends rather than overwrites")
expect("shorts_studio_create" in text, "log records which tool was used")
expect("virality_predictor" in text, "log records virality scoring")
expect("trial" in text.lower(), "log records the plan at run time")

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All polish tests passed.")
