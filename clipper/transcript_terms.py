"""Flag REQUIRED brief terms that the transcript appears to have misheard.

Speech recognition gets proper nouns wrong more often than ordinary words, and
in clipping work the proper nouns are the whole point: the brand is what the
campaign is paying to have said correctly. On a real clip, faster-whisper
transcribed "Callaway" as "Holloway" and the renderer burned that into the
frame directly beneath a correctly-spelled required on-screen text reading
"CALLAWAY EDGE". The same transcript also feeds the suggested post caption.

The brief already names the strings that matter, so this compares the REQUIRED
on-screen text and mentions against the transcript and warns when a near-miss
looks like a mishearing rather than an absence. Hashtags are excluded on
purpose -- see `protected_terms`.

Deliberately narrow. It does NOT warn merely because a required term is absent:
a brief can require on-screen text nobody says aloud, and warning on that would
cry wolf on most campaigns. It warns only when the transcript contains a token
that is *close to but not equal to* a required one, which is what a mishearing
looks like and what an omission does not.

Advisory, like every other check here. It cannot block a render.

Known limitations, so nobody mistakes a quiet run for a clean one:

* **Single tokens only.** A handle like `@DannyGrubs` is one word here but two
  when spoken ("Danny Grebs"), so a mishearing split across a word boundary is
  missed entirely. Compound handles and multi-word brands are the obvious gap.
* **Thinly calibrated.** The thresholds come from two real clips. See the
  comment on `_SIMILARITY` for why no threshold can fully separate a mishearing
  from a coincidental near-match.
* Terms that appear only as a hashtag are not protected at all.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Iterable, Sequence

# Below this, two words are simply different words. Above it, one is plausibly a
# mis-transcription of the other.
#
# Calibrated on real transcripts, and the calibration is THIN -- two clips. The
# genuine miss (Callaway -> "Holloway") scores 0.625; the nearest innocent word
# in the same transcript ("really") scores 0.571. That is the whole margin.
#
# Worse, on the other clip a hashtag term scored 0.625 against a perfectly
# ordinary word (webdesign -> "website") -- identical to the true positive. So
# raw similarity CANNOT separate a mishearing from a coincidental near-match,
# and no threshold fixes that. What separates them is which brief field the term
# came from; see _protected_fields below.
_SIMILARITY = 0.62

# Short tokens collide by accident far too easily -- "the"/"thy", "set"/"sit" --
# and proper nouns worth protecting are rarely this short.
_MIN_TERM_LEN = 5

# A mishearing substitutes similar-sounding syllables, so it comes out roughly
# the same length: Callaway -> Holloway differs by 0. A word that is several
# characters shorter is usually a genuinely different, shorter word that merely
# shares a stem -- "@buildfast" against the spoken "builds" scored 0.8 on
# similarity alone, which is higher than the real mishearing scored.
_MAX_LEN_DELTA = 2

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'\-]+")


@dataclass
class TermMiss:
    """One required term that the transcript seems to have got wrong."""

    required: str
    heard: str
    similarity: float


@dataclass
class TermCheck:
    misses: list[TermMiss] = field(default_factory=list)
    terms_checked: int = 0
    detail: str = ""

    @property
    def detected(self) -> bool:
        return bool(self.misses)

    def warning(self) -> str | None:
        if not self.misses:
            return None
        pairs = "; ".join(
            f"brief says {m.required!r} but the transcript says {m.heard!r}"
            for m in self.misses[:4]
        )
        more = f" (+{len(self.misses) - 4} more)" if len(self.misses) > 4 else ""
        return (
            f"speech recognition may have misheard a REQUIRED term -- {pairs}{more}. "
            f"That error is burned into the captions and copied into the suggested "
            f"post caption, so check the render and fix the text before posting."
        )


def protected_terms(brief) -> list[str]:
    """The words from the brief worth protecting, deduplicated, case-preserved.

    Only REQUIRED on-screen text and mentions. Two deliberate exclusions:

    * **Hashtags.** They are post metadata and are rarely said out loud, so a
      near-match against a hashtag is far more likely to be coincidence than a
      mishearing. This is not theoretical: `#webdesign` matched the spoken word
      "website" at 0.625 -- the exact score of a real mishearing on the other
      test clip. Including hashtags would have made the very first warning this
      check ever emitted a false one, and a warning that cries wolf on ordinary
      campaigns is worse than no warning at all in a compliance tool.
    * **The campaign name**, which is usually descriptive rather than spoken
      ("Acme launch").

    The cost is real and should not be glossed over: a brand that appears ONLY
    as a hashtag is no longer protected.
    """
    sources: list[str] = []
    req = getattr(brief, "required", None)
    if req is not None:
        if getattr(req, "on_screen_text", None):
            sources.append(req.on_screen_text)
        sources.extend(getattr(req, "mentions", []) or [])

    seen: dict[str, str] = {}
    for chunk in sources:
        for word in _WORD_RE.findall(chunk):
            if len(word) < _MIN_TERM_LEN:
                continue
            seen.setdefault(word.lower(), word)
    return list(seen.values())


def check_transcript_terms(
    brief,
    transcript_texts: Iterable[str],
    *,
    similarity: float = _SIMILARITY,
) -> TermCheck:
    """Compare the brief's REQUIRED terms against what was actually transcribed."""
    terms = protected_terms(brief)
    text = " ".join(t for t in transcript_texts if t)
    if not terms:
        return TermCheck(terms_checked=0, detail="no REQUIRED terms long enough to check")
    if not text.strip():
        return TermCheck(terms_checked=len(terms), detail="no transcript to check against")

    heard = _WORD_RE.findall(text)
    heard_lower = {w.lower() for w in heard}

    misses: list[TermMiss] = []
    for term in terms:
        low = term.lower()
        if low in heard_lower:
            continue  # said correctly; nothing to flag
        best: tuple[str, float] | None = None
        for word in heard:
            wl = word.lower()
            if wl == low or abs(len(wl) - len(low)) > _MAX_LEN_DELTA:
                continue
            ratio = SequenceMatcher(None, low, wl).ratio()
            if ratio >= similarity and (best is None or ratio > best[1]):
                best = (word, ratio)
        # No near-match means the term simply was not said. That is normal --
        # required on-screen text often is not spoken aloud -- so stay quiet.
        if best is not None:
            misses.append(TermMiss(required=term, heard=best[0], similarity=best[1]))

    detail = (
        f"{len(misses)} of {len(terms)} REQUIRED term(s) look mis-transcribed"
        if misses
        else f"{len(terms)} REQUIRED term(s) checked, none obviously misheard"
    )
    return TermCheck(misses=misses, terms_checked=len(terms), detail=detail)


def transcript_texts(signals) -> Sequence[str]:
    """Pull the plain text out of a SignalSet's transcript segments."""
    return [getattr(seg, "text", "") or "" for seg in getattr(signals, "transcript", [])]
