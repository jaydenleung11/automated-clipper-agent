"""Tests for REQUIRED-term mishearing detection (clipper/transcript_terms.py).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_transcript_terms.py

No ffmpeg, no media, no ASR: the check takes transcript strings, so the real
cases can be reproduced as literals.

The case this exists for is real. faster-whisper transcribed "Callaway" as
"Holloway" and the renderer burned that into the frame directly beneath a
correctly-spelled required on-screen text reading "CALLAWAY EDGE".

What matters here is as much what it stays QUIET about as what it flags. In a
compliance tool a warning that fires on ordinary campaigns is worse than no
warning, because it trains you to skip the real one.
"""
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.transcript_terms import check_transcript_terms, protected_terms

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


@dataclass
class FakeRequired:
    on_screen_text: str = ""
    hashtags: list = field(default_factory=list)
    mentions: list = field(default_factory=list)


@dataclass
class FakeBrief:
    required: FakeRequired = field(default_factory=FakeRequired)


def brief(text="", tags=None, mentions=None):
    return FakeBrief(FakeRequired(text, list(tags or []), list(mentions or [])))


# ==========================================================================
print("=== the real case: Callaway -> Holloway ===")
# ==========================================================================

# Transcript excerpt from the actual clip, verbatim.
REAL = ("I'm at the age now where all my friends are getting into golf. Everyone "
        "was saying that this says pretty good for beginners. Holloway Edge, 540 "
        "for this. Top of the open, and P-Set, the driver, free wood, five hybrid")

b = brief(text="CALLAWAY EDGE", tags=["#golf", "#costco"])
res = check_transcript_terms(b, [REAL])
print(f"  {res.detail}")
expect(res.detected, "the real Callaway -> Holloway mishearing is caught")
expect(any(m.required.lower() == "callaway" and m.heard.lower() == "holloway"
           for m in res.misses),
       f"it names both sides of the pair ({[(m.required, m.heard) for m in res.misses]})")
w = res.warning() or ""
expect("burned into the captions" in w,
       "the warning says WHERE the error ends up, not just that it happened")
expect("post caption" in w,
       "...including the suggested post caption, which uses the same transcript")

# ==========================================================================
print("\n=== silence when the term was said correctly ===")
# ==========================================================================

ok_text = "The Callaway Edge set from Costco is pretty good for beginners."
expect(not check_transcript_terms(brief(text="CALLAWAY EDGE"), [ok_text]).detected,
       "a correctly transcribed term is not flagged")

# ==========================================================================
print("\n=== silence when the term simply was not said ===")
# ==========================================================================

# Required on-screen text frequently is not spoken aloud -- "LINK IN BIO" is a
# caption, not dialogue. Warning on absence would fire on most campaigns.
absent = "Today we are looking at a golf set and hitting a few balls."
r_absent = check_transcript_terms(brief(text="LINK IN BIO"), [absent])
expect(not r_absent.detected,
       "an absent term is NOT reported -- absence is not evidence of mishearing")

# ==========================================================================
print("\n=== the false positives that shaped this check ===")
# ==========================================================================

# 1. A hashtag against an ordinary word. #webdesign vs the spoken "website"
#    scored 0.625 -- IDENTICAL to the real Callaway mishearing. Similarity
#    alone cannot separate them, so hashtags are excluded by field instead.
web = "You can build a website in about a minute with this thing."
r_web = check_transcript_terms(brief(tags=["#ai", "#webdesign"]), [web])
expect(not r_web.detected,
       "a hashtag near-matching an ordinary spoken word is NOT flagged")
expect("webdesign" not in [t.lower() for t in protected_terms(brief(tags=["#webdesign"]))],
       "hashtags are excluded from the protected set entirely")

# 2. A mention against a shorter word sharing a stem. @buildfast vs "builds"
#    scored 0.8 -- HIGHER than the true positive -- purely on shared prefix.
builds = "It builds the whole layout for you in one go."
expect(not check_transcript_terms(brief(mentions=["@buildfast"]), [builds]).detected,
       "a shorter word sharing a stem is not a mishearing (length delta)")

# A mention that IS plausibly misheard still gets through.
r_mention = check_transcript_terms(brief(mentions=["@DannyGrubs"]), ["with Danny Grebs here"])
print(f"  mention case: {[(m.required, m.heard) for m in r_mention.misses]}")

# ==========================================================================
print("\n=== term selection ===")
# ==========================================================================

expect(protected_terms(brief(text="LINK IN BIO")) == [],
       "short words are not protected -- they collide by accident")
expect("CALLAWAY" in protected_terms(brief(text="CALLAWAY EDGE")),
       "a long word in required on-screen text is protected")
terms = protected_terms(brief(text="Callaway edge", mentions=["@callaway"]))
expect(len(terms) == 1, f"the same term from two fields is deduplicated ({terms})")

# ==========================================================================
print("\n=== degrades safely, never blocks ===")
# ==========================================================================

expect(not check_transcript_terms(brief(), []).detected, "no brief terms -> quiet")
expect(not check_transcript_terms(brief(text="CALLAWAY"), []).detected,
       "no transcript -> quiet, not a false alarm")
expect(not check_transcript_terms(brief(text="CALLAWAY"), ["", "   "]).detected,
       "empty transcript text -> quiet")
expect(check_transcript_terms(brief(text="CALLAWAY"), []).warning() is None,
       "nothing detected means no warning string")

from clipper.transcript_terms import TermCheck  # noqa: E402
expect(not hasattr(TermCheck, "block") and not hasattr(TermCheck, "fatal"),
       "TermCheck exposes no blocking flag -- it warns, it cannot refuse a render")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILURE(S):")
    for f_ in fails:
        print("  " + f_)
    sys.exit(1)
print("All transcript-term tests passed.")
