"""The caption you paste into the platform when you post the clip.

This is the text that carries the REQUIRED elements which do NOT live in the
video file: hashtags, mentions, and any FTC disclosure. `compliance.py` marks
all of those MANUAL for exactly that reason -- it inspects a video and they are
not in one. So the caption is where they are actually satisfied or missed, and
it gets the same treatment every other REQUIRED element gets in this project:

    THE MODEL WRITES THE PROSE. PYTHON GUARANTEES THE REQUIRED TOKENS.

`build_caption` asks the provider chain for a hook, then assembles the final
text deterministically and re-checks it. A model that forgets `#ad` does not
produce a caption missing `#ad`; it produces one where Python appended it and
said so. A model that invents a hashtag the brief never asked for has it
removed. Neither outcome is left to the model behaving.

`verify_caption` is pure, offline, and the real backstop: hand it any text --
ours, or one the user rewrote by hand -- and it says what is missing. That
separation is deliberate. The user WILL rewrite the hook in their own voice,
which is exactly what they should do, and the check has to still work
afterwards.

ON FTC DISCLOSURE, AND WHY THIS TOOL NEVER DECIDES IT
-----------------------------------------------------
Whether a post legally needs a disclosure, and what it must say, depends on the
relationship between the poster and the brand -- facts this tool does not have
and cannot infer from a brief. So:

  * a disclosure the brief SPECIFIES is treated as REQUIRED and enforced
    verbatim, like any other required token;
  * a campaign that pays (a `payout` in the brief) but names no disclosure is
    FLAGGED, every time, with no guess about what it should say;
  * a disclosure is NEVER invented, and never silently omitted.

Flagging rather than deciding is the same rule the compliance guardrail
follows, and it matters more here than anywhere else in the codebase: getting
this wrong is a legal exposure for the user, not a rejected submission.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Sequence

from .compliance import Status
from .models import Brief, Candidate

__all__ = [
    "CaptionSpec",
    "CaptionIssue",
    "CaptionDraft",
    "spec_from_brief",
    "verify_caption",
    "build_caption",
    "PLATFORM_LIMITS",
    "DISCLOSURE_TOKENS",
]

# Advisory caption limits. The platform is the source of truth and these move;
# they exist to catch "this will be truncated and take the required hashtags
# with it", which is a real way to fail a campaign while looking fine locally.
PLATFORM_LIMITS: dict[str, int] = {
    "tiktok": 2200,
    "instagram": 2200,
    "reels": 2200,
    "youtube": 5000,
    "shorts": 5000,
    "facebook": 5000,
    "x": 280,
    "twitter": 280,
}

# Tokens that READ as a disclosure. Used only to NOTICE that the brief already
# carries one, never to add one -- see the module docstring.
DISCLOSURE_TOKENS = (
    "#ad", "#ads", "#sponsored", "#paidpartnership", "#partner",
    "paid partnership", "sponsored by", "#gifted",
)

_HASHTAG_RE = re.compile(r"[#@][\w.]+", re.UNICODE)


@dataclass
class CaptionSpec:
    """Everything the caption must carry, pulled from the brief.

    Separate from `Brief` so `verify_caption` can be called on a hand-written
    caption with no campaign folder in sight.
    """

    hashtags: list[str] = field(default_factory=list)
    mentions: list[str] = field(default_factory=list)
    disclosure: Optional[str] = None
    cta: Optional[str] = None
    guidelines: Optional[str] = None
    tone: Optional[str] = None
    platforms: list[str] = field(default_factory=list)
    # True when the campaign pays but names no disclosure -- a flag, not a fix.
    payout_without_disclosure: bool = False

    @property
    def required_tokens(self) -> list[str]:
        """Every string that must appear verbatim, in output order."""
        tokens = list(self.hashtags) + list(self.mentions)
        if self.disclosure and self.disclosure not in tokens:
            tokens.append(self.disclosure)
        return tokens

    @property
    def char_limit(self) -> Optional[int]:
        """The TIGHTEST limit across the target platforms.

        Tightest, not per-platform, because one caption is pasted to all of
        them. Reporting 2200 while X would cut it at 280 is a limit that
        passes and a post that fails.
        """
        limits = [
            PLATFORM_LIMITS[key]
            for platform in self.platforms
            for key in PLATFORM_LIMITS
            if key in platform.lower()
        ]
        return min(limits) if limits else None


@dataclass(frozen=True)
class CaptionIssue:
    element: str
    # The compliance vocabulary, as a PLAIN string ("PASS"/"FAIL"/"MANUAL"),
    # not the `Status` enum member. `Status` subclasses str, so comparisons
    # against it still work -- but `str(Status.MANUAL)` is "Status.MANUAL",
    # and everything downstream (the dashboard's status->class helpers, the
    # serialised report) expects the bare word. Storing the enum rendered
    # "Status.MANUAL" into a pill on the live page.
    status: str
    detail: str
    action: str = ""


@dataclass
class CaptionDraft:
    """A caption plus an honest account of how it got that way."""

    text: str
    issues: list[CaptionIssue] = field(default_factory=list)
    # Tokens Python had to add because the model left them out.
    appended: list[str] = field(default_factory=list)
    # Hashtags/mentions the model invented that the brief never asked for.
    removed: list[str] = field(default_factory=list)
    provider_label: str = ""
    model_wrote_hook: bool = True

    @property
    def has_violations(self) -> bool:
        return any(i.status == Status.FAIL for i in self.issues)

    @property
    def needs_attention(self) -> bool:
        return bool(self.issues) or bool(self.appended) or bool(self.removed)


def spec_from_brief(brief: Brief) -> CaptionSpec:
    """Pull the caption's requirements out of a parsed brief.

    Disclosure resolution, in order:
      1. an explicit `disclosure` on RequiredElements (a brief that names one);
      2. a disclosure-looking token already among the required hashtags -- the
         brief asked for `#ad`, which IS the disclosure, and duplicating it
         would be wrong;
      3. nothing -- and if the campaign pays, that is flagged.
    """
    req = brief.required
    disclosure = (getattr(req, "disclosure", None) or "").strip() or None

    if disclosure is None:
        for tag in req.hashtags + req.mentions:
            if tag.lower() in DISCLOSURE_TOKENS:
                disclosure = tag
                break

    paid = bool((brief.payout or "").strip())
    return CaptionSpec(
        hashtags=list(req.hashtags),
        mentions=list(req.mentions),
        disclosure=disclosure,
        cta=brief.creative.cta,
        guidelines=getattr(brief.creative, "caption_guidelines", None),
        tone=brief.creative.tone,
        platforms=list(brief.target_platforms),
        payout_without_disclosure=paid and disclosure is None,
    )


def _contains_token(text: str, token: str) -> bool:
    """Verbatim, case-sensitive, and not as part of a longer tag.

    `#ad` must not be satisfied by `#adventure`. For hashtags and mentions the
    boundary is the tag character run; for a prose disclosure ("paid
    partnership with Acme") a plain substring is the right test.
    """
    if not token:
        return False
    if token[0] in "#@":
        return any(found == token for found in _HASHTAG_RE.findall(text))
    return token in text


def _case_variant_of(text: str, token: str) -> Optional[str]:
    """The same token in different case, if that is what is actually present."""
    if token and token[0] in "#@":
        for found in _HASHTAG_RE.findall(text):
            if found.lower() == token.lower() and found != token:
                return found
        return None
    lowered, target = text.lower(), token.lower()
    index = lowered.find(target)
    if index == -1:
        return None
    found = text[index: index + len(token)]
    return found if found != token else None


def verify_caption(text: str, spec: CaptionSpec) -> list[CaptionIssue]:
    """Check a caption -- ours or hand-written -- against the brief. Pure.

    This is the backstop the whole module exists for, so it makes no
    assumption that the text came from `build_caption`. The user rewriting the
    hook is expected and correct; the check has to survive it.
    """
    issues: list[CaptionIssue] = []

    for token in spec.required_tokens:
        if _contains_token(text, token):
            continue
        variant = _case_variant_of(text, token)
        if variant:
            issues.append(CaptionIssue(
                "Required hashtag/mention",
                Status.FAIL.value,
                f"{token!r} appears as {variant!r} -- different capitalisation",
                f"The brief writes it {token!r}. Match it exactly.",
            ))
        else:
            issues.append(CaptionIssue(
                "Required hashtag/mention",
                Status.FAIL.value,
                f"{token!r} is missing from the caption",
                "The brief requires it. Add it before posting.",
            ))

    if spec.payout_without_disclosure:
        issues.append(CaptionIssue(
            "FTC disclosure",
            Status.MANUAL.value,
            "this campaign pays, and the brief does not specify a disclosure",
            "Check whether this post needs one (#ad, 'paid partnership', ...). "
            "This tool does not guess what it should say, and has added nothing.",
        ))

    limit = spec.char_limit
    if limit is not None and len(text) > limit:
        tightest = min(
            (p for p in spec.platforms
             if any(k in p.lower() for k in PLATFORM_LIMITS)),
            key=lambda p: next(PLATFORM_LIMITS[k] for k in PLATFORM_LIMITS
                               if k in p.lower()),
            default="",
        )
        issues.append(CaptionIssue(
            "Caption length",
            Status.FAIL.value,
            f"{len(text)} characters, over the {limit} limit"
            + (f" for {tightest}" if tightest else ""),
            "Shorten the hook. Truncation would cut the required hashtags off "
            "the end, where they are.",
        ))

    return issues


def _strip_invented_tags(text: str, spec: CaptionSpec) -> tuple[str, list[str]]:
    """Remove hashtags/mentions the brief never asked for.

    A model that adds `#fyp #viral` to a brand campaign has invented campaign
    content. Harmless-looking, but the brief is the authority on what tags the
    post carries and an unrequested `@somebody` is worse than noise.
    """
    allowed = {t.lower() for t in spec.required_tokens if t and t[0] in "#@"}
    removed: list[str] = []

    def replace(match: re.Match) -> str:
        token = match.group(0)
        if token.lower() in allowed:
            return token
        removed.append(token)
        return ""

    cleaned = _HASHTAG_RE.sub(replace, text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, removed


def assemble(hook: str, spec: CaptionSpec) -> CaptionDraft:
    """Build the final caption from a hook. Pure, deterministic, no network.

    Order is hook -> CTA -> disclosure -> tags, because the disclosure should
    be readable rather than buried at the end of a tag wall, and because
    platforms that truncate do it from the end.
    """
    hook, removed = _strip_invented_tags((hook or "").strip(), spec)

    blocks: list[str] = []
    if hook:
        blocks.append(hook)
    if spec.cta and spec.cta.strip() and spec.cta.strip() not in hook:
        blocks.append(spec.cta.strip())

    appended: list[str] = []
    if spec.disclosure and not _contains_token(hook, spec.disclosure):
        blocks.append(spec.disclosure)
        appended.append(spec.disclosure)

    tags = [t for t in (spec.hashtags + spec.mentions)
            if t != spec.disclosure and not _contains_token(hook, t)]
    if tags:
        blocks.append(" ".join(tags))
        appended.extend(tags)

    text = "\n\n".join(blocks).strip()
    return CaptionDraft(
        text=text,
        issues=verify_caption(text, spec),
        appended=appended,
        removed=removed,
    )


_SYSTEM_PROMPT = """You write the opening line of a social post for a short-form video clip. A human reviews and edits it before posting.

You are writing ONLY the hook -- the first sentence or two that makes someone stop scrolling. Something else appends the call to action, the disclosure and the hashtags afterwards.

Rules, all absolute:
1. Never write a hashtag or an @mention. Not one, not even a generic #fyp. They are added afterwards from the campaign brief, and any you write will be deleted.
2. Never invent a fact about the product, brand, price, offer or result. You are given a transcript of what is actually said in the clip and the campaign's own guidance; if something is not there, do not claim it.
3. The transcript comes from automatic speech recognition and misheards names. Do not repeat a proper noun from the transcript unless it also appears in the campaign guidance -- write around it instead.
4. Never write a disclosure ("#ad", "paid partnership") yourself. If one is needed it is added afterwards from the brief.
5. Two sentences at most. No emoji unless the tone guidance asks for them. No quotation marks around the whole thing.

Respond with ONLY the hook text. No JSON, no labels, no prose about your answer."""


def build_caption(
    brief: Brief,
    candidate: Candidate,
    *,
    router=None,
    spec: Optional[CaptionSpec] = None,
) -> CaptionDraft:
    """Generate a post caption for one clip.

    Never raises for a provider problem: a caption is a convenience, and
    failing the page the user is reviewing a clip on because a free tier ran
    out would be the wrong trade. On failure it falls back to a deterministic
    hook and says `model_wrote_hook=False`, so "the model was not involved" is
    visible rather than inferred from the prose being flat.
    """
    from . import llm_client

    spec = spec or spec_from_brief(brief)

    transcript = (candidate.transcript_text or "").strip()
    context = [f"Campaign: {brief.campaign_name}"]
    if spec.tone:
        context.append(f"Tone: {spec.tone}")
    if spec.guidelines:
        context.append(f"Caption guidance from the brief: {spec.guidelines}")
    if brief.creative.moment_type:
        context.append(f"Kind of moment: {brief.creative.moment_type}")
    if transcript:
        context.append(f"Transcript of the clip (ASR, may mishear names):\n{transcript[:1500]}")
    else:
        context.append("No transcript is available for this clip.")

    hook = ""
    provider_label = ""
    model_wrote_hook = True
    try:
        if router is None:
            # Same trap `research._api_key` hit: only `server.py` calls
            # `load_env_file` at startup, so any other entry point -- the CLI,
            # a test client, a direct import -- builds a router with no keys
            # and every tier reports itself unconfigured. The blanket `except`
            # below would then swallow that into a silent fallback hook, and
            # the panel would say "no model wrote it" on a machine where the
            # keys are fine. `override=False` makes this idempotent.
            llm_client.load_env_file()
        active = router if router is not None else llm_client.ProviderRouter()
        response, config = active.complete(
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(context)},
            ],
            max_tokens=200,
        )
        provider_label = config.label
        hook = (response.choices[0].message.content or "").strip()
    except Exception:  # noqa: BLE001 -- see docstring: never fail the page
        model_wrote_hook = False

    if not hook:
        model_wrote_hook = False
        hook = _fallback_hook(transcript)

    draft = assemble(hook, spec)
    draft.provider_label = provider_label
    draft.model_wrote_hook = model_wrote_hook
    if not model_wrote_hook:
        draft.issues.insert(0, CaptionIssue(
            "Caption hook",
            Status.MANUAL.value,
            "written mechanically from the transcript, not by a model",
            "Rewrite the opening line in your own voice before posting.",
        ))
    return draft


def _fallback_hook(transcript: str) -> str:
    """The old behaviour: the first usable sentence of the transcript.

    Kept as the floor rather than the default. It is a weak hook and it can
    carry an ASR mishearing straight into the post -- which is precisely why
    `model_wrote_hook=False` is surfaced instead of quietly returning this.
    """
    for sentence in re.split(r"(?<=[.!?])\s+", (transcript or "").strip()):
        sentence = sentence.strip()
        if 10 <= len(sentence) <= 110:
            return sentence
    return ""


def caption_lines(draft: CaptionDraft) -> Sequence[str]:
    """The draft as README lines. One formatter, two callers."""
    return draft.text.splitlines()
