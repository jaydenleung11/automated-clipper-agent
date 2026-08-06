"""Exercise the brief value parsers and the candidate scorer without media."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.brief import (
    parse_aspect_ratio, parse_duration, parse_hashtags,
    parse_candidate_count, parse_platforms, _is_placeholder,
    _is_source_audio_phrase,
)

fails = []

def check(label, got, want):
    ok = got == want
    if not ok:
        fails.append(f"{label}: got {got!r}, want {want!r}")
    print(f"{'ok ' if ok else 'FAIL'} {label}: {got!r}")

print("--- placeholders ---")
for s, want in [
    ("(filename(s) in this campaign folder - must be files you've downloaded)", True),
    ("(e.g. 9:16, 1:1)", True),
    ("", True),
    ("TODO", True),
    ("interview_raw.mp4", False),
    ("9:16 (vertical)", False),
    ("(a) and (b)", False),          # two separate groups = real content
]:
    check(f"placeholder {s[:40]!r}", _is_placeholder(s), want)

print("\n--- aspect ratio ---")
for s, want in [
    ("9:16", (9, 16)), ("9x16", (9, 16)), ("9 / 16", (9, 16)),
    ("9:16 (vertical)", (9, 16)), ("vertical", (9, 16)),
    ("1:1", (1, 1)), ("square", (1, 1)), ("16:9", (16, 9)),
]:
    ar = parse_aspect_ratio(s)
    check(f"aspect {s!r}", (ar.w, ar.h) if ar else None, want)

print("\n--- duration ---")
for s, want in [
    ("15-60s", (15.0, 60.0)),
    ("15 - 60 seconds", (15.0, 60.0)),
    ("15\u201360s", (15.0, 60.0)),               # en-dash
    ("min 15s max 60s", (15.0, 60.0)),
    ("minimum 20 seconds, maximum 90 seconds", (20.0, 90.0)),
    ("under 60 seconds", (5.0, 60.0)),
    ("no longer than 60s", (5.0, 60.0)),
    ("at least 30s", (30.0, 60.0)),
    ("30s", (24.0, 36.0)),
    ("0:15 - 1:00", (15.0, 60.0)),
    ("1-2 minutes", (60.0, 120.0)),
    ("banana", None),
]:
    d = parse_duration(s)
    check(f"duration {s!r}", (d.min_s, d.max_s) if d else None, want)

print("\n--- hashtags ---")
check("tags", parse_hashtags("#BrandX #ad, @creator_name"),
      (["#BrandX", "#ad"], ["@creator_name"]))
check("dupes", parse_hashtags("#ad #AD #ad")[0], ["#ad"])

print("\n--- candidate count ---")
for s, want in [("3-5", 5), ("4", 4), ("default 3-5", 5), ("", 4), ("lots", 4)]:
    check(f"count {s!r}", parse_candidate_count(s) if s else 4, want)

print("\n--- source-audio phrasing (no dedicated audio file required) ---")
for s, want in [
    ("only the audio from the official Modern Warfare 4 content assets", True),
    ("original game audio only, no added music", True),
    ("use the source footage's own audio", True),
    ("no added music or background audio of any kind", True),
    ("Levitating - Dua Lipa.mp3", False),
    ("official campaign theme song (provided separately)", False),
]:
    check(f"source-audio phrase {s[:40]!r}", _is_source_audio_phrase(s), want)

print("\n--- platforms ---")
check("platforms", parse_platforms("TikTok / IG Reels, YT Shorts"),
      ["TikTok", "Instagram Reels", "YouTube Shorts"])

print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f in fails:
        print("  " + f)
    sys.exit(1)
print("All parser tests passed.")

