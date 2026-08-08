"""Tests for Firecrawl-backed research (clipper/research.py).

Standalone executable script with a hand-rolled expect(), like the rest of
tests/ -- NOT pytest.

    python tests/test_research.py

Runs entirely offline: `style_references` and `self_source_candidates` take a
`transport` callable, so every test here drives fabricated Firecrawl bodies.
No key, no network. That is the same reason `source_captions.find_caption_band`
takes an array rather than a path.

What matters here, in order of how much damage getting it wrong would do:

  * research can NEVER propose a REQUIRED brief element. Those are checked
    verbatim against the render; a duration invented by a search engine is the
    worst thing this feature could produce;
  * host restriction is ENFORCED on results, not merely requested via `site:`;
  * "found nothing" is a red-flag RESULT, never an exception and never a
    silently-empty success;
  * a shortlisted platform link cannot become a downloaded file -- asserted
    from both sides, here and against fetch.classify_url.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clipper import fetch, research

fails = []
def expect(cond, msg):
    if not cond:
        fails.append(msg)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}")


def body(*urls, title="A result", description="snippet text"):
    return {"success": True, "data": {"web": [
        {"title": title, "url": u, "description": description} for u in urls]}}


class FakeMessage:
    def __init__(self, content):
        self.content = content


class FakeResponse:
    def __init__(self, content):
        self.choices = [type("C", (), {"message": FakeMessage(content)})()]


class FakeConfig:
    label = "FakeProvider"


class FakeRouter:
    """Stands in for ProviderRouter. `payload` is whatever the 'model' emits.

    Records every user-message it was handed, so a test can assert on what the
    summariser was actually SHOWN -- not merely on what it returned.
    """

    def __init__(self, payload):
        self.payload = payload
        self.prompts = []

    def complete(self, **kwargs):
        self.prompts.append(kwargs["messages"][-1]["content"])
        return FakeResponse(self.payload), FakeConfig()


# ==========================================================================
print("=== host restriction is enforced on RESULTS, not just requested ===")
# ==========================================================================

# The `site:` operator is a request to a third party. If the engine ignores it
# -- or an SEO'd page ranks for the query -- the result must still be dropped.
queries = []


def leaky_transport(query, limit):
    queries.append(query)
    return body(
        "https://ads.tiktok.com/business/creativecenter/topads/x",
        "https://www.facebook.com/ads/library/?id=1",
        "https://www.youtube.com/watch?v=abc",
        "https://spam.example.com/best-tiktok-ads-2026",   # must be dropped
        "https://ads.tiktok.com/help/article/x",           # right host, wrong path
    )


result = research.style_references("Acme energy drink", transport=leaky_transport)
urls = [f.url for f in result.findings]
expect(not any("spam.example.com" in u for u in urls),
       f"an off-host result is dropped even though the engine returned it ({urls})")
expect(not any("/help/article" in u for u in urls),
       "a right-host wrong-path result is dropped (path_prefix is enforced too)")
expect(any("creativecenter" in u for u in urls),
       "the legitimate TikTok Creative Center result survives")
expect(any("/ads/library" in u for u in urls),
       "the legitimate Meta Ad Library result survives")

expect(all(q.startswith("site:") for q in queries),
       f"every query still ASKS for the restriction as well ({queries[:1]})")
expect(len(queries) == len(research.RESEARCH_SOURCES),
       f"one query per official source ({len(queries)})")
expect(all("ads.tiktok.com" in q or "facebook.com" in q or "youtube.com" in q
           for q in queries),
       "queries name only the three official surfaces")

# Subdomain handling, both directions.
src = research.META_AD_LIBRARY
expect(src.matches("https://www.facebook.com/ads/library/?id=1"),
       "a subdomain of an allowed host matches")
expect(not src.matches("https://facebook.com.evil.example/ads/library/x"),
       "a host merely CONTAINING the allowed name does not match")
expect(not src.matches("https://www.facebook.com/marketplace/x"),
       "the right host with the wrong path does not match")


# ==========================================================================
print("\n=== 'found nothing' is a flagged result, never an exception ===")
# ==========================================================================

# Caught explicitly rather than called bare. "Found nothing" turning back into
# an exception is a real regression -- it would take down whatever page called
# it -- and a bare call would report that only as a script crash, without
# naming the property. See CLAUDE.md, "Test traps": failing by name is the bar.
empty = None
raised = ""
try:
    empty = research.style_references(
        "Nonexistent brand",
        transport=lambda q, n: {"success": True, "data": {"web": []}})
except research.ResearchError as exc:
    raised = f"{type(exc).__name__}: {exc}"
expect(not raised,
       f"an all-empty search RETURNS a flagged result rather than raising ({raised})")

if empty is None:  # keep the rest of the file runnable after the failure above
    empty = research.StyleResearch(topic="Nonexistent brand", results=[
        research.SourceResult(source=s) for s in research.RESEARCH_SOURCES])
expect(not empty.found_anything, "an all-empty search reports found_anything False")
expect(len(empty.flagged_sources) == len(research.RESEARCH_SOURCES),
       "every source that returned nothing is flagged individually")
expect(all(r.reason for r in empty.flagged_sources),
       "each flagged source carries a reason string for the UI to show")

# Per-source, not blended: "Meta found nothing" is information a merged list
# would destroy. Each of the three lands in a DIFFERENT state here.
def partial(query, limit):
    if "facebook.com" in query:
        return {"success": True, "data": {"web": []}}
    if "ads.tiktok.com" in query:
        return body("https://ads.tiktok.com/business/creativecenter/inspiration/topads/pc/en")
    return body("https://www.youtube.com/shorts/abc")


mixed = research.style_references("Acme", transport=partial)
by_key = {r.source.key: r for r in mixed.results}
expect(not by_key["youtube_trending"].flagged,
       "a topic-searchable source with results is not flagged")
expect(by_key["meta_ad_library"].flagged
       and "no results" in by_key["meta_ad_library"].reason,
       "an empty source is flagged as empty")
expect(by_key["tiktok_creative_center"].flagged
       and "browse surface" in by_key["tiktok_creative_center"].reason,
       "a BROWSE surface is flagged even though it returned results, and says why")
expect(mixed.found_anything, "one topic-searchable source counts as found_anything")
expect(len(mixed.results) == 3, f"all three sources are reported ({len(mixed.results)})")


def erroring(query, limit):
    if "youtube.com" in query:
        raise research.ResearchError("Firecrawl returned HTTP 500 for this search.")
    return body("https://www.facebook.com/ads/library/?id=1")


errs = research.style_references("Acme", transport=erroring)
by_key_e = {r.source.key: r for r in errs.results}
expect(by_key_e["youtube_trending"].flagged
       and "500" in by_key_e["youtube_trending"].reason,
       "a failing source is flagged with its own error, not lumped in with 'empty'")
expect(by_key_e["meta_ad_library"].findings,
       "one source erroring does not lose the others")


# ==========================================================================
print("\n=== browse surfaces are links, never evidence ===")
# ==========================================================================
# Measured, not assumed: a live site:ads.tiktok.com/business/creativecenter
# query WITH a topic returns zero, and WITHOUT one returns the Top Ads entry
# points. Feeding those to the summariser labelled with the campaign's topic
# would invite a confident sentence about a page that says nothing on it.

tiktok_urls = [f.url for f in mixed.browse_links]
expect(tiktok_urls and all("ads.tiktok.com" in u for u in tiktok_urls),
       f"browse-surface findings land in browse_links ({tiktok_urls})")
expect(not any("ads.tiktok.com" in f.url for f in mixed.evidence),
       "...and are kept OUT of evidence")
expect(any("youtube.com" in f.url for f in mixed.evidence),
       "while a topic-searchable source's findings ARE evidence")
expect(len(mixed.findings) == len(mixed.evidence) + len(mixed.browse_links),
       "findings is the union of the two, so nothing is silently dropped")

# The query for a browse surface must not carry the topic -- including it is
# what returned zero live.
browse_queries = [q for q in queries if "ads.tiktok.com" in q]
expect(browse_queries and not any("Acme energy drink" in q for q in browse_queries),
       f"a browse surface is queried WITHOUT the topic ({browse_queries})")
topic_queries = [q for q in queries if "youtube.com" in q]
expect(topic_queries and all("Acme energy drink" in q for q in topic_queries),
       f"a topic-searchable source IS queried with the topic ({topic_queries})")

# The summariser must never see a browse link.
_probe = FakeRouter('{"tone": "x"}')
research.summarise_style(mixed, router=_probe)
expect(_probe.prompts, "the summariser was actually called")
expect("youtube.com" in _probe.prompts[0],
       "the evidence findings are shown to the summariser")
expect("ads.tiktok.com" not in _probe.prompts[0],
       "a browse-surface link is NEVER shown to the summariser as topic evidence")


# ==========================================================================
print("\n=== research can NEVER propose a REQUIRED brief element ===")
# ==========================================================================
# The single most damaging thing this feature could do is put a value scraped
# off the open web into a field that compliance.py checks verbatim against the
# rendered clip.

REQUIRED_FIELDS = ("duration", "aspect_ratio", "required_audio",
                   "on_screen_text", "hashtags", "other_required")
for key in REQUIRED_FIELDS:
    expect(key not in research.CREATIVE_KEYS,
           f"{key!r} is not something research may propose")
expect(set(research.CREATIVE_KEYS) == {
    "tone", "moment_type", "reference_posts", "why_it_worked", "editing_patterns"},
    f"CREATIVE_KEYS is exactly the flexible guidance set ({research.CREATIVE_KEYS})")


found = research.style_references("Acme", transport=leaky_transport)

# An instruction-ignoring model smuggling REQUIRED fields into its JSON.
smuggled = (
    '{"tone": "punchy", "moment_type": "reaction", "reference_posts": "",'
    ' "why_it_worked": "", "editing_patterns": "hard cuts",'
    ' "duration": "15-60s", "aspect_ratio": "1:1", "on_screen_text": "BUY NOW",'
    ' "hashtags": "#ad", "other_required": "must show logo",'
    ' "campaign_id": "evil", "source_files": "C:\\\\evil.mp4"}'
)
fields, notice = research.summarise_style(found, router=FakeRouter(smuggled))
expect(set(fields) == set(research.CREATIVE_KEYS),
       f"the output dict is EXACTLY CREATIVE_KEYS, rebuilt not passed through ({sorted(fields)})")
for key in REQUIRED_FIELDS + ("campaign_id", "source_files"):
    expect(key not in fields, f"a smuggled {key!r} is dropped on the floor")
expect(fields["tone"] == "punchy" and fields["editing_patterns"] == "hard cuts",
       "the legitimate creative values still come through")

# Always all five keys, blank where unsupported -- a caller merging this into
# the form must not have to distinguish "absent" from "empty".
sparse, _ = research.summarise_style(found, router=FakeRouter('{"tone": "calm"}'))
expect(set(sparse) == set(research.CREATIVE_KEYS) and sparse["why_it_worked"] == "",
       "missing keys come back as empty strings, not absent")


# ==========================================================================
print("\n=== summariser failure modes are flagged, never guessed ===")
# ==========================================================================

nothing = research.style_references(
    "X", transport=lambda q, n: {"success": True, "data": {"web": []}})
fields, notice = research.summarise_style(nothing, router=FakeRouter("{}"))
expect(all(v == "" for v in fields.values()), "no findings -> nothing pre-filled")
expect("nothing usable" in notice, f"and the user is told why ({notice})")

fields, notice = research.summarise_style(found, router=FakeRouter("not json at all"))
expect(all(v == "" for v in fields.values()), "unparseable summary -> nothing pre-filled")
expect("by hand" in notice, f"and the user is told to fill it in by hand ({notice})")
expect("FakeProvider" in notice, "the notice names which provider failed")

fields, notice = research.summarise_style(found, router=FakeRouter('"a string"'))
expect(all(v == "" for v in fields.values()), "valid JSON that is not an object -> blank")

# Partial-source trouble is surfaced even on an otherwise successful summary,
# and each flagged source is named with its OWN reason -- "returned nothing"
# and "cannot be searched by topic" are different problems needing different
# responses from the user.
fields, notice = research.summarise_style(
    mixed, router=FakeRouter('{"tone": "punchy"}'))
expect("Meta Ad Library" in notice and "no results" in notice,
       f"an empty source is named in the notice, as empty ({notice})")
expect("TikTok Creative Center" in notice and "browse surface" in notice,
       f"a browse surface is named in the notice, as a browse surface ({notice})")
expect("YouTube" not in notice,
       f"the source that actually worked is NOT named as a problem ({notice})")
expect(fields["tone"] == "punchy",
       "and the summary still comes through despite the flags")


# ==========================================================================
print("\n=== the shortlist surfaces links and cannot download them ===")
# ==========================================================================

shortlist_queries = []


def shortlist_transport(query, limit):
    shortlist_queries.append(query)
    return body("https://www.youtube.com/watch?v=abc",
                "https://www.tiktok.com/@u/video/1")


shortlist = research.self_source_candidates(
    "acme gameplay", transport=shortlist_transport)
# The bare topic returns articles, not clips (measured: 2 of 5 usable). The
# steer is part of the contract, not an incidental detail.
expect(shortlist_queries and "acme gameplay" in shortlist_queries[0]
       and shortlist_queries[0] != "acme gameplay",
       f"the candidate query steers toward video, not just the raw topic "
       f"({shortlist_queries})")
expect(not any("site:" in q for q in shortlist_queries),
       "and does NOT hardcode a second list of video platform hosts")
expect(len(shortlist.findings) == 2,
       "platform links ARE returned -- candidate footage is what they are")
expect(not shortlist.flagged, "a shortlist with results is not flagged")

# The structural guarantee: every link this produces is refused by the
# downloader, no matter who hands it over. Asserted from BOTH sides so that
# loosening either one alone fails here.
for finding in shortlist.findings:
    verdict = fetch.classify_url(finding.url)
    expect(verdict.kind == "platform",
           f"a shortlisted link is refused by the downloader ({finding.url})")
    expect(not verdict.allowed,
           f"...and `allowed` is False for it ({finding.url})")

source_text = (Path(__file__).resolve().parent.parent
               / "clipper" / "research.py").read_text(encoding="utf-8")
# Asserted as plain, separate conditions. The first version of this check was
# `A or B` where B was independently true, so it held no matter what A did --
# vacuous, and it read fine. See CLAUDE.md, "Test traps".
expect("download_asset" not in source_text,
       "research.py never calls the downloader")
expect("def download" not in source_text,
       "research.py defines no download function of its own")
for writer in ("open(", "write_text", "write_bytes", "mkdir", "shutil"):
    expect(writer not in source_text,
           f"research.py has no filesystem write path ({writer!r} absent)")

empty_short = research.self_source_candidates(
    "x", transport=lambda q, n: {"success": True, "data": {"web": []}})
expect(empty_short.flagged, "an empty shortlist is flagged rather than shown as done")

errored = research.self_source_candidates(
    "x", transport=lambda q, n: (_ for _ in ()).throw(research.ResearchError("boom")))
expect(errored.flagged and "boom" in errored.error,
       "a failed shortlist search is a flagged result, not an exception")


# ==========================================================================
print("\n=== no key is 'not set up', not 'this failed' ===")
# ==========================================================================


def no_key(query, limit):
    raise research.ResearchUnavailable("FIRECRAWL_API_KEY is not set, so ...")


try:
    research.style_references("Acme", transport=no_key)
    expect(False, "a missing key raises ResearchUnavailable")
except research.ResearchUnavailable as exc:
    expect("FIRECRAWL_API_KEY" in str(exc), "a missing key names the variable to set")
except research.ResearchError:
    expect(False, "a missing key must raise ResearchUnavailable specifically")

expect(issubclass(research.ResearchUnavailable, research.ResearchError),
       "ResearchUnavailable is a ResearchError, so a broad except still catches it")
expect(research.ResearchUnavailable is not research.ResearchError,
       "...but is its own type, so the UI can say 'not set up' rather than 'failed'")

# One query per source would mean three identical key errors; it stops at one.
attempts = []


def counting_no_key(query, limit):
    attempts.append(query)
    raise research.ResearchUnavailable("no key")


try:
    research.style_references("Acme", transport=counting_no_key)
except research.ResearchUnavailable:
    pass
expect(len(attempts) == 1,
       f"a missing key stops after the first source, not once per source ({len(attempts)})")

try:
    research.style_references("   ", transport=leaky_transport)
    expect(False, "an empty topic is refused")
except research.ResearchError as exc:
    expect("needs a topic" in str(exc), "an empty topic is refused before searching")


print("\n" + "=" * 60)
if fails:
    print(f"{len(fails)} FAILED:")
    for f in fails:
        print(f"  - {f}")
    sys.exit(1)
print("all research tests passed")
