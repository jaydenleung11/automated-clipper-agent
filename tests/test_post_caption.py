"""Tests for the post caption (clipper/post_caption.py).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_post_caption.py

Runs entirely offline. `assemble` and `verify_caption` are pure, and
`build_caption` takes a `router`, so no provider is ever called here.

The caption is where the REQUIRED elements that are NOT in the video file live
-- hashtags, mentions, FTC disclosure -- so this file is mostly about one
question: can a model's behaviour, good or bad, change whether those end up in
the text? It must not be able to.

  * required tokens are guaranteed by Python, not by the model complying;
  * a token present in the wrong CASE is a distinct, reported state, never a
    silent pass and never a silent rewrite;
  * `#ad` is not satisfied by `#adventure`;
  * a disclosure is NEVER invented -- a paying campaign with none is flagged;
  * verification works on text this module did not write, because the user is
    expected to rewrite the hook.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper.compliance import Status
from clipper.models import (
    AspectRatio, Brief, Candidate, CreativeGuidance, DurationRange,
    RequiredElements, Segment,
)
from clipper import post_caption

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


def make_brief(*, hashtags=(), mentions=(), disclosure=None, cta=None,
               payout=None, platforms=(), guidelines=None, tone=None):
    return Brief(
        campaign_name="Acme launch",
        campaign_dir=Path("."),
        required=RequiredElements(
            aspect_ratio=AspectRatio(9, 16),
            duration=DurationRange(15, 60),
            hashtags=list(hashtags),
            mentions=list(mentions),
            disclosure=disclosure,
        ),
        payout=payout,
        target_platforms=list(platforms),
        creative=CreativeGuidance(tone=tone, cta=cta, caption_guidelines=guidelines),
    )


def make_candidate(transcript=""):
    return Candidate(
        source=Path("src.mp4"), segment=Segment(0.0, 20.0), rank=1, score=1.0,
        transcript_text=transcript,
    )


# ==========================================================================
print("=== required tokens are guaranteed by Python, not by the model ===")
# ==========================================================================

spec = post_caption.spec_from_brief(
    make_brief(hashtags=["#acme", "#ad"], mentions=["@acmehq"], cta="Link in bio"))

# A model that writes a lovely hook and forgets every required token.
draft = post_caption.assemble("This changed how I train.", spec)
for token in ("#acme", "#ad", "@acmehq"):
    expect(token in draft.text, f"{token} is in the caption even though the hook omitted it")
expect("Link in bio" in draft.text, "the CTA from the brief is included")
expect(not draft.issues, f"a fully-assembled caption has no issues ({draft.issues})")
expect(set(draft.appended) >= {"#acme", "#ad", "@acmehq"},
       f"the tokens Python had to add are reported, not hidden ({draft.appended})")

# A model that DID include them must not get duplicates.
draft2 = post_caption.assemble("Try #acme today, thanks @acmehq #ad", spec)
expect(draft2.text.count("#acme") == 1, f"no duplicate #acme ({draft2.text!r})")
expect(draft2.text.count("@acmehq") == 1, "no duplicate @acmehq")
expect(draft2.text.count("#ad") == 1, "no duplicate #ad")
expect(not draft2.appended, f"nothing was appended when the hook had them ({draft2.appended})")


# ==========================================================================
print("\n=== invented tags are removed ===")
# ==========================================================================
# The brief is the authority on what tags the post carries. A model adding
# #fyp #viral to a brand campaign has invented campaign content, and an
# unrequested @mention is worse than noise.

draft3 = post_caption.assemble("Big day #fyp #viral @randomperson", spec)
expect("#fyp" not in draft3.text and "#viral" not in draft3.text,
       f"invented hashtags are stripped ({draft3.text!r})")
expect("@randomperson" not in draft3.text, "an invented @mention is stripped")
expect(set(draft3.removed) == {"#fyp", "#viral", "@randomperson"},
       f"and what was removed is reported ({draft3.removed})")
expect("#acme" in draft3.text and "@acmehq" in draft3.text,
       "the brief's own tags survive the strip")


# ==========================================================================
print("\n=== #ad is not satisfied by #adventure ===")
# ==========================================================================

ad_spec = post_caption.spec_from_brief(make_brief(hashtags=["#ad"]))
issues = post_caption.verify_caption("Great #adventure out there", ad_spec)
expect(any(i.status == Status.FAIL for i in issues),
       "#adventure does not satisfy a required #ad")
expect(any("missing" in i.detail for i in issues),
       f"and it is reported as missing ({[i.detail for i in issues]})")
expect(not post_caption.verify_caption("Grab it now #ad", ad_spec),
       "the real #ad does satisfy it")
expect(not post_caption.verify_caption("#ad at the start", ad_spec),
       "position in the string does not matter")


# ==========================================================================
print("\n=== a case-variant is its own reported state ===")
# ==========================================================================
# Not a silent pass (the brief said verbatim) and not a silent rewrite (the
# user may have typed it deliberately). It is reported, with both spellings.

case_spec = post_caption.spec_from_brief(make_brief(hashtags=["#AcmeAd"]))
issues = post_caption.verify_caption("here we go #acmead", case_spec)
expect(len(issues) == 1 and issues[0].status == Status.FAIL,
       f"a case mismatch is a reported failure ({issues})")
expect("#acmead" in issues[0].detail and "#AcmeAd" in issues[0].detail,
       f"and names BOTH spellings so the fix is obvious ({issues[0].detail})")
expect("capitalisation" in issues[0].detail,
       "the reason says it is a capitalisation problem, not a missing tag")


# ==========================================================================
print("\n=== FTC disclosure: enforced if named, NEVER invented ===")
# ==========================================================================

# 1. named explicitly -> required, verbatim
named = post_caption.spec_from_brief(
    make_brief(disclosure="Paid partnership with Acme", payout="per 1k"))
expect(named.disclosure == "Paid partnership with Acme", "an explicit disclosure is picked up")
expect(not named.payout_without_disclosure, "and a paying campaign with one is not flagged")
d = post_caption.assemble("A hook.", named)
expect("Paid partnership with Acme" in d.text, "the disclosure is in the caption")
expect(not post_caption.verify_caption(d.text, named), "and verifies clean")
expect(any(i.status == Status.FAIL
           for i in post_caption.verify_caption("A hook with no disclosure.", named)),
       "a caption missing the required disclosure FAILS")

# 2. already among the hashtags -> recognised, not duplicated
implicit = post_caption.spec_from_brief(
    make_brief(hashtags=["#acme", "#ad"], payout="per 1k"))
expect(implicit.disclosure == "#ad",
       f"a disclosure-shaped required hashtag IS the disclosure ({implicit.disclosure})")
expect(not implicit.payout_without_disclosure, "so the campaign is not flagged as lacking one")
d2 = post_caption.assemble("A hook.", implicit)
expect(d2.text.count("#ad") == 1, f"and it is not duplicated ({d2.text!r})")

# 3. paying campaign, no disclosure anywhere -> FLAGGED, nothing added
unflagged = post_caption.spec_from_brief(
    make_brief(hashtags=["#acme"], payout="per 1k views"))
expect(unflagged.disclosure is None, "no disclosure is inferred")
expect(unflagged.payout_without_disclosure, "a paying campaign with none is flagged")
d3 = post_caption.assemble("A hook.", unflagged)
for invented in ("#ad", "#sponsored", "paid partnership"):
    expect(invented not in d3.text.lower(),
           f"NOTHING resembling a disclosure was invented ({invented!r})")
flag = [i for i in d3.issues if i.element == "FTC disclosure"]
expect(len(flag) == 1 and flag[0].status == Status.MANUAL,
       f"the flag is MANUAL -- a decision for the user, not a failure ({d3.issues})")
expect("does not guess" in flag[0].action or "added nothing" in flag[0].action,
       f"and says the tool added nothing ({flag[0].action})")

# 4. unpaid campaign with no disclosure -> not flagged, nothing added
unpaid = post_caption.spec_from_brief(make_brief(hashtags=["#acme"]))
expect(not unpaid.payout_without_disclosure,
       "an unpaid campaign with no disclosure is NOT flagged")
expect(not post_caption.assemble("A hook.", unpaid).issues,
       "and produces a clean caption")


# ==========================================================================
print("\n=== length is checked against the TIGHTEST target platform ===")
# ==========================================================================
# One caption is pasted to every target. Reporting Instagram's 2200 while X
# would cut it at 280 is a limit that passes and a post that fails.

multi = post_caption.spec_from_brief(
    make_brief(hashtags=["#acme"], platforms=["TikTok", "X"]))
expect(multi.char_limit == 280, f"the tightest limit wins ({multi.char_limit})")
long_text = "word " * 100 + "#acme"
issues = post_caption.verify_caption(long_text, multi)
expect(any(i.element == "Caption length" and i.status == Status.FAIL for i in issues),
       "an over-limit caption FAILS")
expect(any("truncation" in i.action.lower() or "cut the required" in i.action.lower()
           for i in issues),
       "and explains that truncation would take the hashtags with it")

tiktok_only = post_caption.spec_from_brief(
    make_brief(hashtags=["#acme"], platforms=["TikTok"]))
expect(tiktok_only.char_limit == 2200, "a single platform uses its own limit")
expect(not any(i.element == "Caption length"
               for i in post_caption.verify_caption(long_text, tiktok_only)),
       "the same text is fine for TikTok alone")

no_platform = post_caption.spec_from_brief(make_brief(hashtags=["#acme"]))
expect(no_platform.char_limit is None, "no target platform means no length claim")
expect(not any(i.element == "Caption length"
               for i in post_caption.verify_caption(long_text, no_platform)),
       "and no length issue is invented")


# ==========================================================================
print("\n=== verification works on text this module did not write ===")
# ==========================================================================
# The user rewriting the hook in their own voice is expected and correct. The
# check has to survive it -- that is the whole reason verify_caption is pure
# and separate from assemble.

hand_written = "I rewrote this entirely myself.\n\n#acme #ad @acmehq"
expect(not post_caption.verify_caption(hand_written, spec),
       "a hand-written caption carrying every token verifies clean")
broken = "I rewrote this and dropped a tag.\n\n#acme @acmehq"
issues = post_caption.verify_caption(broken, spec)
expect(len(issues) == 1 and "#ad" in issues[0].detail,
       f"and one that dropped a tag names exactly that tag ({issues})")


# ==========================================================================
print("\n=== status is a BARE string, renderable straight into a pill ===")
# ==========================================================================
# `Status` subclasses str, so `i.status == Status.MANUAL` is true whether the
# field holds the enum member or the plain word -- every assertion above
# passes either way. But `str(Status.MANUAL)` is "Status.MANUAL", and that is
# what rendered into a pill on the live page. Caught by looking, not by the
# suite, so here is the assertion that would have caught it.

paid = post_caption.spec_from_brief(make_brief(hashtags=["#acme"], payout="per 1k"))
for issue in post_caption.assemble("A hook.", paid).issues:
    expect(f"{issue.status}" in ("PASS", "FAIL", "MANUAL"),
           f"status formats as the bare word, not an enum repr ({issue.status!r})")
    expect(type(issue.status) is str,
           f"and is a plain str, not a Status member ({type(issue.status).__name__})")

missing = post_caption.verify_caption("nothing here", post_caption.spec_from_brief(
    make_brief(hashtags=["#acme"], platforms=["X"])))
expect(missing and all(f"{i.status}" in ("PASS", "FAIL", "MANUAL") for i in missing),
       f"verify_caption's statuses format bare too ({[i.status for i in missing]})")


# ==========================================================================
print("\n=== build_caption never fails the page ===")
# ==========================================================================


class Msg:
    def __init__(self, c): self.content = c


class Resp:
    def __init__(self, c): self.choices = [type("C", (), {"message": Msg(c)})()]


class Cfg:
    label = "FakeProvider"


class Router:
    def __init__(self, payload): self.payload = payload
    def complete(self, **kw): return Resp(self.payload), Cfg()


class Boom:
    def complete(self, **kw): raise RuntimeError("every provider is down")


brief = make_brief(hashtags=["#acme", "#ad"], cta="Link in bio", payout="per 1k")
cand = make_candidate("This is the spoken transcript. It has several sentences in it.")

good = post_caption.build_caption(brief, cand, router=Router("A hook the model wrote."))
expect("A hook the model wrote." in good.text, "the model's hook is used")
expect(good.model_wrote_hook and good.provider_label == "FakeProvider",
       "and the provider is named")
expect("#acme" in good.text and "#ad" in good.text, "required tokens still guaranteed")

dead = post_caption.build_caption(brief, cand, router=Boom())
expect(dead.text, "a total provider failure still produces a caption")
expect("#acme" in dead.text and "#ad" in dead.text,
       "with the required tokens intact -- Python put them there, not the model")
expect(not dead.model_wrote_hook,
       "and model_wrote_hook is False, so a flat hook is not mistaken for a written one")
expect(any(i.element == "Caption hook" and i.status == Status.MANUAL for i in dead.issues),
       f"the fallback is surfaced as needing a rewrite ({dead.issues})")

empty = post_caption.build_caption(brief, cand, router=Router("   "))
expect(not empty.model_wrote_hook, "an empty model response counts as no hook")
expect(empty.text, "and still yields a usable caption")

# A model ignoring rule 1 and writing tags anyway.
spammy = post_caption.build_caption(
    brief, cand, router=Router("Check it out #fyp #viral #ad"))
expect("#fyp" not in spammy.text and "#viral" not in spammy.text,
       f"tags the model invented are stripped even on the build path ({spammy.text!r})")
expect(spammy.text.count("#ad") == 1, "and a required one it happened to write is not doubled")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILED:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("all post-caption tests passed")
