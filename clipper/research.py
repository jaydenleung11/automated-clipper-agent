"""Firecrawl-backed research. Surfaces LINKS and TEXT PATTERNS, never files.

Two jobs, deliberately in one module because they share a transport and must
share one guarantee:

  1. `style_references()` -- what edit style is currently working for a topic,
     read from OFFICIAL, NO-LOGIN research surfaces only (TikTok Creative
     Center, Meta Ad Library, YouTube). Text and patterns; the output feeds the
     intake form's creative-guidance fields.
  2. `self_source_candidates()` -- when a campaign brief explicitly permits
     self-sourced footage, a SHORTLIST of candidate clips for the user to look
     at. Links and titles. Nothing is fetched.

THE GUARANTEE: nothing in this module downloads media, and nothing in it
writes to disk. It returns strings. That is not a convention to be careful
about, it is the whole reason the module is allowed to talk to the internet at
all while `clipper/fetch.py` refuses platform hosts outright.

READ THIS BEFORE "UNIFYING" THE TWO HOST LISTS
----------------------------------------------
`fetch.PLATFORM_HOSTS` and `RESEARCH_SOURCES` here look like they overlap, and
merging them would break one or open the other. They govern DIFFERENT
OPERATIONS:

  * `fetch.PLATFORM_HOSTS` says which hosts we will not DOWNLOAD MEDIA from.
    facebook.com and tiktok.com are on it.
  * `RESEARCH_SOURCES` says which hosts we will READ TEXT from for style
    research. `facebook.com/ads/library` and `ads.tiktok.com` are on it.

Reading the Meta Ad Library's text is not downloading Meta's video, and the
two rules disagreeing about facebook.com is correct, not a bug. Applying the
download deny list here would delete style research entirely; applying this
allow list there would let anyone fetch video off a research surface.

Item 2's shortlist deliberately contains platform links -- that is what
candidate footage IS. They are display-only. The structural guarantee that a
surfaced link cannot become a fetched file is that `fetch.classify_url`
refuses those hosts no matter who hands them over, including the user pasting
one back into the intake form. That property is tested from both sides.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import urlparse

import httpx

from .errors import ClipperError

__all__ = [
    "ResearchError",
    "ResearchUnavailable",
    "ResearchSource",
    "Finding",
    "SourceResult",
    "StyleResearch",
    "CandidateShortlist",
    "RESEARCH_SOURCES",
    "CREATIVE_KEYS",
    "style_references",
    "self_source_candidates",
    "summarise_style",
]

# The ONLY intake fields web research is permitted to propose. Every one of
# these is flexible creative guidance that a human rewrites freely.
#
# The exclusions are the point, and they are structural rather than a matter of
# prompting: `duration`, `aspect_ratio`, `required_audio`, `on_screen_text`,
# `hashtags` and `other_required` are REQUIRED brief elements, checked verbatim
# against the rendered clip by `compliance.py`. They come from the campaign's
# own document and nowhere else. A value scraped off the open web landing in
# one of them would be a compliance requirement invented by a search engine --
# the single worst thing this feature could do. Same reasoning as
# `llm_client._FORBIDDEN_EXTRACTION_KEYS`, one source of untrusted input
# further out.
CREATIVE_KEYS = (
    "tone", "moment_type", "reference_posts", "why_it_worked", "editing_patterns",
)

FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
API_KEY_ENV = "FIRECRAWL_API_KEY"

_MAX_QUERY_CHARS = 500          # Firecrawl's documented hard limit
_DEFAULT_LIMIT = 5
_TIMEOUT = 45.0

# Appended to a self-source search. Measured, not guessed: the bare topic
# returns articles and reviews -- 2 of 5 results were usable video -- because
# text pages outrank clips for a plain topic query. With these words it is 4
# of 5.
#
# The obvious alternative, `site:youtube.com OR site:tiktok.com ...`, scored
# 5 of 5 and was rejected anyway: it would create a SECOND hardcoded list of
# video platforms, maintained separately from `fetch.PLATFORM_HOSTS` and free
# to drift from it. One list, in the module that enforces the boundary. These
# words steer the search without asserting anything about which hosts exist.
_CANDIDATE_QUERY_SUFFIX = "short video clip"


class ResearchError(ClipperError):
    """Research could not be completed. Never fatal to the caller's real job."""


class ResearchUnavailable(ResearchError):
    """No API key configured. Its own type so the UI can say 'not set up'
    rather than 'this failed' -- the same distinction the provider chain draws
    with `skipped_no_key`, for the same reason: one needs a decision from the
    user, the other needs a retry."""


@dataclass(frozen=True)
class ResearchSource:
    """One official research surface.

    `host` + `path_prefix` are ENFORCEMENT, applied to every result after the
    search returns. The `site:` operator in the query is only a request to the
    search engine -- it is advisory, it is occasionally ignored, and a rule
    that depends on a third party honouring a query string is not a rule.
    """

    key: str
    label: str
    host: str
    path_prefix: str = ""
    query_suffix: str = ""
    # Honest label for how well this surface answers a TOPIC query, surfaced to
    # the user rather than smoothed over.
    caveat: str = ""
    # False for BROWSE surfaces -- ones whose useful pages are a JS app the
    # search index cannot see per-topic. Measured, not assumed: a live
    # `site:ads.tiktok.com/business/creativecenter <topic>` returns zero
    # results, while the same query WITHOUT the topic returns the Top Ads
    # entry points. So for these we drop the topic, return the entry points,
    # and label them as what they are.
    #
    # This is load-bearing, not cosmetic. Handing the summariser a generic
    # Creative Center landing page while telling it the subject is "Prime
    # energy drink" invites it to write a confident sentence about a page that
    # says nothing on the subject -- the exact invented-authority failure the
    # red-flag states exist to prevent.
    topic_searchable: bool = True

    def matches(self, url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not (host == self.host or host.endswith("." + self.host)):
            return False
        return parsed.path.startswith(self.path_prefix) if self.path_prefix else True


TIKTOK_CREATIVE_CENTER = ResearchSource(
    key="tiktok_creative_center",
    label="TikTok Creative Center",
    host="ads.tiktok.com",
    path_prefix="/business/creativecenter",
    query_suffix="top ads",
    topic_searchable=False,
    caveat="browse surface: entry points into Top Ads, not matches for your topic",
)
META_AD_LIBRARY = ResearchSource(
    key="meta_ad_library",
    label="Meta Ad Library",
    host="facebook.com",
    path_prefix="/ads/library",
    # Topic-searchable, but the indexed pages are Ad Library SEARCH URLs whose
    # titles are all "Ad Library - Facebook". The snippets carry the actual ad
    # text, so there is real signal; the titles are worthless and the UI should
    # lean on the snippet.
    caveat="results are Ad Library search pages; the snippet carries the ad text",
)
YOUTUBE_TRENDING = ResearchSource(
    key="youtube_trending",
    label="YouTube",
    host="youtube.com",
    query_suffix="trending shorts",
    # Genuinely topic-searchable -- verified live, returns real Shorts on the
    # subject. Still not the curated Trending feed, and says so.
    caveat="site-restricted search, not the curated Trending feed",
)

RESEARCH_SOURCES: tuple[ResearchSource, ...] = (
    TIKTOK_CREATIVE_CENTER,
    META_AD_LIBRARY,
    YOUTUBE_TRENDING,
)


@dataclass(frozen=True)
class Finding:
    """One result. `snippet` is a short excerpt for the user to judge relevance
    by -- it is never presented as our own description of the page."""

    title: str
    url: str
    snippet: str = ""
    source_label: str = ""


@dataclass(frozen=True)
class SourceResult:
    """What ONE surface returned. Kept per-source rather than blended into a
    single list, because 'Meta Ad Library found nothing' is information the
    user needs and a merged list silently destroys it."""

    source: ResearchSource
    findings: tuple[Finding, ...] = ()
    error: str = ""

    @property
    def topic_matched(self) -> bool:
        """Whether these findings are about the TOPIC, or merely entry points
        into a browse surface. Never inferred from the findings themselves --
        a browse surface returning three results looks identical to a topic
        search returning three, and that is exactly the confusion that would
        let generic pages be presented as evidence."""
        return self.source.topic_searchable

    @property
    def flagged(self) -> bool:
        """True when this surface needs the user's attention rather than
        having quietly produced a usable answer. A browse surface is ALWAYS
        flagged: it did its job, but what it returned is a starting point for
        the user to open, not an answer about their campaign."""
        return bool(self.error) or not self.findings or not self.topic_matched

    @property
    def reason(self) -> str:
        if self.error:
            return self.error
        if not self.findings:
            return "no results from this source"
        if not self.topic_matched:
            return self.source.caveat or "not searchable by topic"
        return ""


@dataclass
class StyleResearch:
    topic: str
    results: list[SourceResult] = field(default_factory=list)

    @property
    def findings(self) -> list[Finding]:
        return [f for r in self.results for f in r.findings]

    @property
    def evidence(self) -> list[Finding]:
        """Findings that are actually ABOUT the topic. This, not `findings`, is
        what may be shown to the summariser -- browse-surface entry points are
        links for the user to open, not evidence about their campaign."""
        return [f for r in self.results if r.topic_matched for f in r.findings]

    @property
    def browse_links(self) -> list[Finding]:
        """Entry points into surfaces that cannot be searched by topic. Worth
        showing the user; never worth summarising."""
        return [f for r in self.results if not r.topic_matched for f in r.findings]

    @property
    def flagged_sources(self) -> list[SourceResult]:
        return [r for r in self.results if r.flagged]

    @property
    def found_anything(self) -> bool:
        return bool(self.evidence)


@dataclass
class CandidateShortlist:
    """Links for the user to look at. Never downloaded, by construction --
    this object holds no path and no bytes."""

    topic: str
    findings: list[Finding] = field(default_factory=list)
    error: str = ""

    @property
    def flagged(self) -> bool:
        return bool(self.error) or not self.findings


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------

# A callable so tests run with no key and no network. Signature mirrors the
# one real implementation below.
Transport = Callable[[str, int], dict]


def _api_key() -> str:
    # `.env` is loaded lazily here rather than assumed. Only `server.py` calls
    # `load_env_file` at startup, so a CLI entry point or a direct import would
    # otherwise report a perfectly good key as "not set up" -- the one failure
    # mode this error message is supposed to rule out. `override=False` makes
    # it idempotent, so calling it again after the server already did is free.
    from . import llm_client
    llm_client.load_env_file()
    key = (os.environ.get(API_KEY_ENV) or "").strip()
    if not key:
        raise ResearchUnavailable(
            f"{API_KEY_ENV} is not set, so web research is switched off. Add it "
            f"to .env to enable style-reference and candidate lookup. Every "
            f"other part of intake works without it."
        )
    return key


def _live_search(query: str, limit: int) -> dict:
    """POST one query to Firecrawl. Returns the parsed body."""
    if len(query) > _MAX_QUERY_CHARS:
        query = query[:_MAX_QUERY_CHARS]
    try:
        # `trust_env=False` for the same reason as clipper/fetch.py: this
        # request carries exactly one credential, the Firecrawl key, and must
        # not pick up ~/.netrc Basic auth on the way out. NO TEST COVERS THIS
        # -- see CLAUDE.md, "Permanently uncovered, by decision".
        with httpx.Client(timeout=_TIMEOUT, trust_env=False) as client:
            response = client.post(
                FIRECRAWL_SEARCH_URL,
                headers={"Authorization": f"Bearer {_api_key()}"},
                json={
                    "query": query,
                    "limit": limit,
                    "sources": [{"type": "web"}],
                    # Deliberately NO `scrapeOptions`. We want titles, URLs and
                    # snippets; asking for page content would pull down full
                    # article text we do not need, cost credits per result, and
                    # start us storing third-party copy verbatim. Patterns and
                    # links only -- see the copyright note in CLAUDE.md.
                },
            )
    except httpx.HTTPError as exc:
        raise ResearchError(f"could not reach Firecrawl: {exc}") from exc

    if response.status_code == 401:
        raise ResearchUnavailable(
            f"Firecrawl rejected {API_KEY_ENV} (401). Check the key value in .env."
        )
    if response.status_code >= 400:
        raise ResearchError(
            f"Firecrawl returned HTTP {response.status_code} for this search."
        )
    try:
        return response.json()
    except ValueError as exc:
        raise ResearchError("Firecrawl returned a response that was not JSON.") from exc


def _findings_from(body: dict, source: Optional[ResearchSource]) -> list[Finding]:
    """Pull `data.web[]` out of a Firecrawl body, filtering by host.

    Tolerant of a missing/!dict body on purpose: a shape change upstream should
    degrade to 'no results', which the caller already renders as a red flag,
    rather than raising into a 500 on a page whose real job is unrelated.
    """
    web = ((body or {}).get("data") or {}).get("web") or []
    out: list[Finding] = []
    for item in web:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        # ENFORCEMENT, not the `site:` operator. A search engine that ignores
        # the operator must not be able to widen our source list.
        if source is not None and not source.matches(url):
            continue
        out.append(Finding(
            title=str(item.get("title") or url).strip(),
            url=url,
            snippet=_short(str(item.get("description") or item.get("snippet") or "")),
            source_label=source.label if source else "",
        ))
    return out


def _short(text: str, limit: int = 240) -> str:
    """One-line excerpt. Bounded because these are third-party words: a snippet
    is fair to show, a wholesale copy of someone's page is not."""
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clean_topic(topic: str) -> str:
    topic = re.sub(r"\s+", " ", (topic or "")).strip()
    if not topic:
        raise ResearchError(
            "Research needs a topic -- the campaign name, brand or game. "
            "Nothing was searched."
        )
    return topic[:200]


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------


def style_references(
    topic: str,
    *,
    limit: int = _DEFAULT_LIMIT,
    transport: Optional[Transport] = None,
) -> StyleResearch:
    """Research what is working for `topic`, on official surfaces only.

    Never raises for "found nothing" -- that is a RESULT, carried per-source in
    `SourceResult.flagged`, because the caller's job is to red-flag it for the
    user rather than to guess. Raises only `ResearchUnavailable` (no key), and
    only when NO source could be attempted.
    """
    topic = _clean_topic(topic)
    search = transport or _live_search

    results: list[SourceResult] = []
    unavailable: Optional[ResearchUnavailable] = None
    for source in RESEARCH_SOURCES:
        query = f"site:{source.host}{source.path_prefix}"
        # A browse surface is queried WITHOUT the topic on purpose. Including
        # it returns zero (measured), and a source that always returns nothing
        # is worse than useless -- it trains you to ignore the flag.
        if source.topic_searchable:
            query += f" {topic}"
        if source.query_suffix:
            query += f" {source.query_suffix}"
        try:
            body = search(query, limit)
        except ResearchUnavailable as exc:
            # No key: every source will fail identically. Record it once and
            # let the caller decide, rather than three copies of one message.
            unavailable = exc
            break
        except ResearchError as exc:
            results.append(SourceResult(source=source, error=str(exc)))
            continue
        results.append(SourceResult(
            source=source, findings=tuple(_findings_from(body, source))))

    if unavailable is not None and not results:
        raise unavailable
    return StyleResearch(topic=topic, results=results)


def self_source_candidates(
    topic: str,
    *,
    limit: int = 8,
    transport: Optional[Transport] = None,
) -> CandidateShortlist:
    """Shortlist candidate clips for a brief that PERMITS self-sourcing.

    Unrestricted by host -- candidate footage lives on the platforms, and that
    is the point. Nothing here is downloaded, and nothing in this module can
    download it: the return value is titles and URLs.

    A brief permitting self-sourcing does NOT make those links fetchable. That
    permission is the campaign organiser's to give; the platforms' terms are
    not, and `fetch.classify_url` refuses those hosts regardless of how the URL
    reaches it. This function exists to save the user a search, not to automate
    a download.
    """
    topic = _clean_topic(topic)
    search = transport or _live_search
    try:
        body = search(f"{topic} {_CANDIDATE_QUERY_SUFFIX}", limit)
    except ResearchUnavailable:
        raise
    except ResearchError as exc:
        return CandidateShortlist(topic=topic, error=str(exc))
    return CandidateShortlist(topic=topic, findings=_findings_from(body, None))


_SUMMARY_SYSTEM_PROMPT = """You summarise EDITING PATTERNS from search results about what short-form video is currently working for a topic. A human reviews and rewrites everything you produce, on a form, before it is used.

Rules, all absolute:
1. Describe PATTERNS in your own words -- hook style, pacing, cut rhythm, caption treatment, what the first two seconds do. Never reproduce ad copy, script lines, captions, taglines or lyrics from the results. If a result's wording is the only thing you could say about it, say nothing about it.
2. Never invent. You are given titles, URLs and short snippets and nothing else. If they do not support a claim, leave the field empty. An empty field is correct; a plausible-sounding guess is not.
3. Never state a campaign requirement. You are not looking at the campaign's brief and you have no idea what it requires. Say nothing about duration, aspect ratio, required audio, on-screen text, hashtags or mandated wording, even if a result mentions them.
4. reference_posts: only URLs that appear in the results given to you, comma separated. Never a URL you recall from elsewhere.

Respond with ONLY a JSON object, no prose before or after, with exactly these keys and no others, every value a string:
{"tone": "", "moment_type": "", "reference_posts": "", "why_it_worked": "", "editing_patterns": ""}"""


def summarise_style(
    research: StyleResearch, *, router=None
) -> tuple[dict[str, str], str]:
    """Turn findings into proposed values for `CREATIVE_KEYS`.

    Returns `(fields, notice)`. `fields` contains only `CREATIVE_KEYS`, always
    all of them, blank where research did not support a value. `notice` is a
    non-empty string when the caller should show a flag.

    Structurally cannot propose a REQUIRED brief element: the output dict is
    rebuilt key-by-key from `CREATIVE_KEYS` rather than passed through, so an
    instruction-ignoring model that emits `"duration": "15-60s"` has it
    dropped on the floor here rather than relied on to have behaved.
    """
    from . import llm_client  # local: keeps research.py importable without a chain

    if not research.found_anything:
        return {k: "" for k in CREATIVE_KEYS}, (
            "Research found nothing usable on the official sources, so the "
            "creative fields were left blank for you to fill in."
        )

    # `evidence`, deliberately not `findings`. Browse-surface entry points are
    # generic landing pages; handing them over labelled with the campaign's
    # topic is an invitation to write something confident about a page that
    # says nothing on the subject.
    lines = [f"Topic: {research.topic}", ""]
    for finding in research.evidence:
        lines.append(f"- [{finding.source_label}] {finding.title} — {finding.url}")
        if finding.snippet:
            lines.append(f"  {finding.snippet}")

    active = router if router is not None else llm_client.ProviderRouter()
    try:
        response, config = active.complete(
            messages=[
                {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(lines)},
            ],
            response_format={"type": "json_object"},
            max_tokens=900,
        )
    except llm_client.ChatError as exc:
        return {k: "" for k in CREATIVE_KEYS}, (
            f"Could not summarise the research ({exc}). The source links are "
            f"still listed below -- fill the creative fields in by hand."
        )

    import json
    try:
        parsed = json.loads(response.choices[0].message.content or "")
        if not isinstance(parsed, dict):
            raise ValueError("not an object")
    except (json.JSONDecodeError, ValueError, AttributeError, IndexError):
        return {k: "" for k in CREATIVE_KEYS}, (
            f"{config.label} did not return a usable summary. The source links "
            f"are still listed below -- fill the creative fields in by hand."
        )

    fields = {k: str(parsed.get(k) or "").strip() for k in CREATIVE_KEYS}

    notice = ""
    flagged = research.flagged_sources
    if flagged:
        notice = "No results from " + ", ".join(
            f"{r.source.label} ({r.reason})" for r in flagged) + "."
    if not any(fields.values()):
        notice = (notice + " ").strip() + (
            "The summary came back empty, so nothing was pre-filled."
        )
    return fields, notice.strip()
