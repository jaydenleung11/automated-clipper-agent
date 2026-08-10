"""Chat refinement loop: an ordered LLM provider chain over the clip tools.

This module owns the conversation with the model and nothing else. It has no
web-framework dependency on purpose -- `server.py` imports this, never the
reverse -- so the whole loop is testable with a fake client and no network.

Providers
---------
An ordered fallback chain, every tier reached through the same
OpenAI-compatible `openai` package pointed at that tier's `base_url`:

    1. Groq (primary)               GROQ_API_KEY
    2. OpenRouter                   OPENROUTER_API_KEY
    3. Google AI Studio (Gemini)    GOOGLE_API_KEY   (OpenAI-compat endpoint)
    4. Ollama Cloud (last resort)   OLLAMA_API_KEY   (the hosted ollama.com
                                                      service, not a self-hosted
                                                      Ollama app on a local port)

    -- Qwen / DashScope             DASHSCOPE_API_KEY -- PARKED, see
                                    ALL_PROVIDERS. Its config is intact and
                                    `enabled=True` puts it back at the head.

`ALL_PROVIDERS` is every tier; `PROVIDER_CHAIN` is the ones switched on, and
`PRIMARY_PROVIDER` is the head of *that*. A parked tier is never built, never
called, and never counted as a failure or a downgrade -- so the tier that now
answers first is reported as the primary it is, not as a permanent fallback.

One model constant per tier, each written down exactly once -- but note those
constants are **defaults, not the final word**. Free-tier catalogues churn, and
two of these ids were originally hand-copied from documentation. So each tier
also carries selection rules, and `ModelResolver` validates the default against
the provider's own `GET /models` once per process: if the default is present it
wins untouched; if it is absent, a rule-matching id from the live catalogue is
substituted; if discovery itself fails, the default is used anyway and the tier
reports `model_source="default_after_discovery_failed"` rather than dying or
being mistaken for exhausted quota. A model-not-found at request time forces one
re-resolve and a single retry.

Schemas are
OpenAI-style function calling for all five (`tools=[{"type": "function",
"function": {...}}]`, tool calls arriving as `message.tool_calls[]` whose
`.function.arguments` is a JSON *string*). There is no per-provider schema fork
and no routing service -- just a list, tried in order.

Falling through is deliberately narrow, and there are exactly two triggers,
each with its own named predicate:

  * `is_quota_error` -- HTTP 429 and quota/credit-exhausted responses. Falls
    through immediately: asking a spent tier again just burns more of a quota
    that is already gone.
  * `is_transient_server_error` -- 5xx. Retried in place first, with
    exponential backoff (`TRANSIENT_RETRY_ATTEMPTS` attempts), and only if the
    tier is *still* failing does the chain move on. An overloaded upstream is
    not exhausted quota and not a bad key; it is usually just busy. Live
    evidence: Ollama Cloud returned 503 "temporarily overloaded" twice on
    `gpt-oss:120b` and then answered normally on the third attempt.

Everything else surfaces as itself. A 400, a malformed schema, a bug in our own
dispatch: raised, never masked by the next provider answering. A 401 means that
tier is *misconfigured*: it is skipped immediately with its own distinct
warning, no retry (retrying a rejected credential cannot help) and never
counted as spent quota. A tier whose env var is absent is skipped before any
request is made.

The four fall-through outcomes are kept distinct in `provider_chain[].outcome`
-- `quota_exhausted`, `upstream_unavailable`, `misconfigured`,
`skipped_no_key` -- because they need four different things from the user.

The four rules this file exists to enforce
------------------------------------------
1. **The guardrail runs in Python, every time.** After every successful mutating
   tool call the loop calls `CampaignSession.check_requirement_compliance` --
   the `tools.py` wrapper, never the lower-level checker -- and the verdict is
   put in two places: inside that tool's own tool-result message (so the model
   physically cannot receive the edit without it) and in the turn's top-level
   `compliance` list (so the HTTP response carries a Python-produced verdict
   that no prose can substitute for). If the check itself fails, the entry is
   still emitted, with status "unverified". Absence never reads as a pass.

2. **Violations are flagged, never blocked and never hidden.** A user who
   insists on an edit that breaks a REQUIRED element gets the edit *and* the
   violation. Nothing is rolled back.

3. **Re-render from source.** That happens inside `tools.py`; this module must
   never reach around it. It calls the six documented tools and nothing else.

4. **A downgrade is never silent.** When a non-primary tier answers, the turn
   says so in a structured field (`provider`, `provider_fallback`,
   `provider_chain`) *and* in the user-visible reply text. Guardrail behaviour
   in conversation differs between models, so the user has to know which one
   is talking. Tool calls already executed are never replayed across a
   fallover: the accumulated messages are carried forward, side effects are
   not repeated.

Nothing here posts, submits, uploads, or scrapes anything.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .tools import TOOL_SCHEMAS, CampaignSession, ToolResult, _not_built_lines

# --------------------------------------------------------------------------
# Provider chain -- one model id, one base url, one env var name per tier.
# --------------------------------------------------------------------------
#
# Every id below was read off the provider's own current documentation, not
# recalled from memory. Each appears exactly once in this file; swapping a tier
# is a one-line change here and nowhere else.

# 1. Qwen's general-purpose model on Alibaba Cloud Model Studio. The model used
#    throughout Model Studio's OpenAI-compatibility guide, listed as Function
#    Calling capable.
QWEN_MODEL = "qwen-plus"
# Model Studio has SEVERAL regional hosts, and a key is scoped to the region of
# the workspace that issued it -- "international" is not one endpoint. Measured
# 2026-08-02 with this project's key:
#
#   dashscope.aliyuncs.com       (Beijing)    401 invalid_api_key
#   dashscope-intl.aliyuncs.com  (Singapore)  401 invalid_api_key  <- was here
#   dashscope-us.aliyuncs.com    (US)         200 on /models       <- is here
#
# So the intl host was 401ing a key that is genuinely valid, just US-scoped.
# Keep the Singapore URL written down: if a Singapore-issued key ever replaces
# this one, that is the host to come back to.
DASHSCOPE_SINGAPORE_BASE_URL = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_BASE_URL = "https://dashscope-us.aliyuncs.com/compatible-mode/v1"
# `qwen-plus` is present in the US catalogue too, so the model constant is
# unchanged by the region switch.

# 2. Groq lists this on its production-models table and in its tool-use docs as
#    tool-use capable. Free tier is rate-limited rather than credit-limited,
#    which makes it the most durable fallback.
GROQ_MODEL = "llama-3.3-70b-versatile"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"

# 3. OpenRouter free tier. Taken from OpenRouter's own model catalogue filtered
#    to `supported_parameters=tools`, so tool calling is advertised for it.
#    Free models share one rate limit across the account.
OPENROUTER_MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# 4. Google AI Studio through Gemini's OpenAI-compatibility layer -- not the
#    native google-genai SDK -- so it takes the same request shape as the rest
#    of the chain. Model id and base url are the ones in Google's own
#    OpenAI-compatibility page. The trailing slash is Google's, kept verbatim.
GEMINI_MODEL = "gemini-3.6-flash"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

# 5. Ollama *Cloud*: the hosted service at ollama.com, which takes a key like
#    every other tier. Deliberately NOT the self-hosted Ollama app on a local
#    port -- nothing in this module probes for one. gpt-oss is the model in
#    Ollama's own cloud direct-API example and it supports tools.
OLLAMA_MODEL = "gpt-oss:120b"
OLLAMA_CLOUD_BASE_URL = "https://ollama.com/v1"

ENV_FILE_NAME = ".env"

# Seconds before a single provider request is abandoned. With five tiers, a
# generous per-tier timeout adds up to a very slow failure.
REQUEST_TIMEOUT_S = 60.0

# Zero on purpose -- see build_provider_client. The SDK's own 429 retry would
# spend more of an already-exhausted free quota before our fallover triggers,
# and it would also duplicate the 5xx backoff below. Retry policy lives in
# exactly one place: this module.
SDK_RETRIES = 0

# 5xx retry budget, per tier, per model round-trip. Total attempts, so 3 means
# one try plus two retries. Small on purpose: this runs inside a user's chat
# turn, and there are four more tiers waiting behind this one.
TRANSIENT_RETRY_ATTEMPTS = 3
# Exponential: 1s, then 2s. Capped so a future bump to more attempts cannot
# quietly turn into a minute of dead air.
TRANSIENT_RETRY_BASE_DELAY_S = 1.0
TRANSIENT_RETRY_MAX_DELAY_S = 8.0


@dataclass(frozen=True)
class ProviderConfig:
    """One tier of the fallback chain. Holds a variable *name*, never a value."""

    name: str  # stable machine id used in the response contract
    label: str  # what the user sees
    env_var: str
    base_url: str
    # The DEFAULT model. `ModelResolver` may substitute a live catalogue entry
    # if this id is not actually offered -- see the module docstring.
    model: str
    where_to_get_a_key: str
    # True when this tier's key has no distinguishing prefix, so a redaction
    # pattern cannot pin it. Text this provider sends back is truncated hard
    # instead of being trusted to pattern matching.
    opaque_key: bool = False
    # False PARKS the tier: it stays fully implemented and fully configured
    # here, but is left out of the active chain, so it is never built, never
    # called, and never reported as a failure or a fallback. Flipping this one
    # word back to True is the entire re-enable procedure. `parked_reason`
    # records why in the code itself, where the next reader will actually be.
    enabled: bool = True
    parked_reason: str = ""
    # Selection rules used only when the default id is missing from the live
    # catalogue. `requires` are substrings an id MUST contain; `excludes` rule
    # out non-chat models; `prefers` is an ordered shortlist tried first.
    model_requires: tuple[str, ...] = ()
    model_excludes: tuple[str, ...] = ()
    model_prefers: tuple[str, ...] = ()
    # Per-tier request timeout. The last-resort tier runs a much larger model
    # and is documented as slower, so a chain-wide value either cuts it off or
    # makes every other tier fail slowly.
    timeout_s: float = REQUEST_TIMEOUT_S

    def to_dict(self) -> dict:
        return {
            "provider": self.name,
            "label": self.label,
            "model": self.model,
            "env_var": self.env_var,
        }


# Every tier this project knows how to talk to, in preference order. Some may
# be PARKED via the `enabled` flag -- see PROVIDER_CHAIN just below, which is the
# subset actually used. Nothing is deleted when a tier is parked, so turning it
# back on is a one-word edit rather than an archaeology exercise.
ALL_PROVIDERS: tuple[ProviderConfig, ...] = (
    ProviderConfig(
        name="qwen",
        label="Qwen / DashScope",
        env_var="DASHSCOPE_API_KEY",
        base_url=DASHSCOPE_BASE_URL,
        model=QWEN_MODEL,
        where_to_get_a_key="the Alibaba Cloud Model Studio console (US region)",
        # ---------------------------------------------------------------
        # PARKED. Flip this to True to put Qwen back at the head of the chain.
        # That is the only change needed; everything else about this tier is
        # intact and still tested.
        enabled=False,
        # ---------------------------------------------------------------
        parked_reason=(
            "the configured DASHSCOPE_API_KEY is scoped to the US-region "
            "Model Studio workspace (it 401s on the Singapore and Beijing "
            "hosts but authenticates on dashscope-us), AND that account's "
            "free quota is spent: every model returns HTTP 403 "
            "AllocationQuota.FreeTierOnly, 'The free quota has been "
            "exhausted'. Both had to be true for this tier to work, and the "
            "second one needs a billing change, not a code change. To "
            "re-enable: add payment information, or disable 'use free tier "
            "only' mode, in the US-region Model Studio console -- then set "
            "enabled=True here. Guardrail behaviour on this tier has never "
            "been verified and must NOT be assumed from any other tier."
        ),
        model_requires=("qwen",),
        model_excludes=("vl", "audio", "omni", "ocr", "embedding", "asr", "tts",
                        "coder", "math", "image", "mt-"),
        # The default first, then fallbacks. The constant is referenced, never
        # retyped -- each model id still exists in exactly one place.
        model_prefers=(QWEN_MODEL, "qwen-max", "qwen-turbo", "qwen-flash"),
    ),
    ProviderConfig(
        name="groq",
        label="Groq",
        env_var="GROQ_API_KEY",
        base_url=GROQ_BASE_URL,
        model=GROQ_MODEL,
        where_to_get_a_key="the Groq console",
        model_excludes=("whisper", "tts", "guard", "embed", "prompt-guard",
                        "playai", "distil"),
        model_prefers=(GROQ_MODEL, "openai/gpt-oss-120b",
                       "llama-3.1-8b-instant", "openai/gpt-oss-20b"),
    ),
    ProviderConfig(
        name="openrouter",
        label="OpenRouter",
        env_var="OPENROUTER_API_KEY",
        base_url=OPENROUTER_BASE_URL,
        model=OPENROUTER_MODEL,
        where_to_get_a_key="openrouter.ai keys page",
        # Only free variants, and only ones the catalogue says take `tools`.
        model_requires=(":free",),
        model_excludes=("embed", "whisper", "tts", "vision-only"),
    ),
    ProviderConfig(
        name="gemini",
        label="Google AI Studio (Gemini)",
        env_var="GOOGLE_API_KEY",
        base_url=GEMINI_BASE_URL,
        model=GEMINI_MODEL,
        where_to_get_a_key="Google AI Studio",
        model_requires=("gemini",),
        model_excludes=("embedding", "imagen", "veo", "tts", "live",
                        "native-audio", "image", "vision", "learnlm",
                        "thinking", "exp"),
        model_prefers=("flash-latest", "flash"),
    ),
    ProviderConfig(
        name="ollama",
        label="Ollama Cloud",
        env_var="OLLAMA_API_KEY",
        base_url=OLLAMA_CLOUD_BASE_URL,
        model=OLLAMA_MODEL,
        where_to_get_a_key="your ollama.com account settings",
        # Ollama Cloud tokens carry no prefix to match on.
        opaque_key=True,
        model_excludes=("embed", "guard", "vision"),
        model_prefers=("gpt-oss", "qwen", "deepseek", "glm"),
        # Measured: a 120B model on a cold start exceeded 60s in live testing.
        timeout_s=180.0,
    ),
)

# The chain actually used, in order: every tier that is not parked. Derived,
# never hand-maintained, so "which tiers ship" and "which tier is primary" can
# never drift apart -- the parked tier being silently treated as primary would
# make normal operation look like a permanent downgrade.
PROVIDER_CHAIN: tuple[ProviderConfig, ...] = tuple(
    p for p in ALL_PROVIDERS if p.enabled
)

# Tiers that exist but are switched off, with their reasons. Reported by
# /health so a parked tier is visible and explained rather than just absent.
PARKED_PROVIDERS: tuple[ProviderConfig, ...] = tuple(
    p for p in ALL_PROVIDERS if not p.enabled
)

# The head of the ACTIVE chain. Not ALL_PROVIDERS[0] -- if the first tier is
# parked, the primary is whatever really answers first.
PRIMARY_PROVIDER: ProviderConfig = PROVIDER_CHAIN[0]

# Backwards-compatible aliases for the primary tier. Derived, never re-typed,
# so the model id and env var still exist in exactly one place each.
CHAT_MODEL = PRIMARY_PROVIDER.model
API_KEY_ENV = PRIMARY_PROVIDER.env_var
# Every variable this project knows about, parked tiers included: this drives
# secret-hygiene checks and the "nothing is configured" message, and a parked
# tier's key still needs to be gitignored and redacted like any other.
PROVIDER_ENV_VARS: tuple[str, ...] = tuple(p.env_var for p in ALL_PROVIDERS)


# --------------------------------------------------------------------------
# User-selectable models
# --------------------------------------------------------------------------
#
# The chat UI lets the user pick who answers. Two rules make that safe:
#
# 1. **An ALLOW-LIST, never a free-text passthrough.** The wire carries a
#    `key` from this table, not a model id, so no user-supplied string ever
#    reaches a provider. An unknown key is a 422, not a best-effort attempt.
# 2. **A choice names a TIER as well as a model.** `ChatEngine(model=...)`
#    alone would rewrite the head tier's id in place, so picking a Gemini model
#    while Groq is the head would send a Gemini id to Groq and get a confusing
#    404. Every choice therefore carries the provider it belongs to, and the
#    chain is reordered so that tier answers first.
#
# The remaining tiers stay behind the chosen one as fallback, so picking a
# model does not throw away the chain's resilience. `provider_fallback` already
# compares against the head of the chain ACTUALLY IN USE, so a reordered chain
# reports "no downgrade" when the chosen tier answers, and flags it honestly
# when something behind it had to.
#
# Model ids here are OFFERED, not pinned: `ModelResolver` still validates each
# against the live catalogue and substitutes if it has gone stale, exactly as
# it does for the per-tier defaults.


@dataclass(frozen=True)
class SelectableModel:
    """One entry in the chat model picker."""

    key: str  # stable wire id, e.g. "groq:openai/gpt-oss-120b"
    provider: str  # tier name it must run on
    model: str  # id sent to that tier
    label: str  # what the user sees
    note: str = ""  # one-line "why you'd pick this"

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "provider": self.provider,
            "model": self.model,
            "label": self.label,
            "note": self.note,
        }


# "" means "use the configured chain as-is" -- the default, and the only
# option that keeps the full documented fallback order.
AUTO_MODEL_KEY = ""

_EXTRA_MODELS: tuple[SelectableModel, ...] = (
    SelectableModel(
        key="groq:openai/gpt-oss-120b",
        provider="groq",
        model="openai/gpt-oss-120b",
        label="Groq - GPT-OSS 120B",
        note="Strong tool calling. Lower per-minute token cap than Llama 3.3.",
    ),
    SelectableModel(
        key="groq:openai/gpt-oss-20b",
        provider="groq",
        model="openai/gpt-oss-20b",
        label="Groq - GPT-OSS 20B",
        note="Fastest. Good for quick edits, weaker on multi-step reasoning.",
    ),
    SelectableModel(
        key="groq:qwen/qwen3.6-27b",
        provider="groq",
        model="qwen/qwen3.6-27b",
        label="Groq - Qwen3.6 27B",
        note="Alternative mid-size model.",
    ),
)


def _build_model_choices() -> tuple[SelectableModel, ...]:
    """Each active tier's own default, plus the curated alternates.

    Derived from PROVIDER_CHAIN rather than hand-listed, so a parked tier never
    appears in the picker and a re-enabled one appears without a second edit.
    """
    out: list[SelectableModel] = []
    for cfg in PROVIDER_CHAIN:
        out.append(
            SelectableModel(
                key=f"{cfg.name}:{cfg.model}",
                provider=cfg.name,
                model=cfg.model,
                label=f"{cfg.label} - {cfg.model}",
                note="This tier's default model.",
            )
        )
    active = {c.name for c in PROVIDER_CHAIN}
    out.extend(e for e in _EXTRA_MODELS if e.provider in active)
    return tuple(out)


CHAT_MODEL_CHOICES: tuple[SelectableModel, ...] = _build_model_choices()
_CHOICES_BY_KEY: dict[str, SelectableModel] = {c.key: c for c in CHAT_MODEL_CHOICES}


def resolve_model_choice(key: Optional[str]) -> Optional[SelectableModel]:
    """Look up a picker key. None means "use the chain as configured".

    Raises InvalidRequest for anything not on the allow-list -- deliberately
    not a silent fallback to the default, because a user who picked a model and
    silently got a different one has been lied to about who answered.
    """
    if key is None or key == AUTO_MODEL_KEY:
        return None
    if not isinstance(key, str):
        raise InvalidRequest("'model' must be a string key from /chat/models.")
    choice = _CHOICES_BY_KEY.get(key)
    if choice is None:
        raise InvalidRequest(
            f"Unknown model {key!r}. Choose one of: "
            f"{', '.join(sorted(_CHOICES_BY_KEY)) or '(none configured)'}, "
            f"or omit the field to use the configured chain."
        )
    return choice


def chain_for_choice(choice: Optional[SelectableModel]) -> list[ProviderConfig]:
    """The chosen tier first (with the chosen model), the rest behind it."""
    if choice is None:
        return list(PROVIDER_CHAIN)
    head = [
        replace(c, model=choice.model)
        for c in PROVIDER_CHAIN
        if c.name == choice.provider
    ]
    tail = [c for c in PROVIDER_CHAIN if c.name != choice.provider]
    return head + tail


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CAMPAIGNS_DIR = PROJECT_ROOT / "campaigns"

# How many model round-trips one user turn may take. A turn that hits this is
# reported as truncated rather than quietly cut short.
MAX_TOOL_ITERATIONS = 8

# Rough cap on stored conversation length. Trimming only ever happens at whole
# user-turn boundaries -- see `trim_history`.
MAX_HISTORY_MESSAGES = 60

HISTORY_NAME = "chat_history.json"
_HISTORY_FORMAT_VERSION = 1

# Tools that change a clip on disk. Each one is followed by a Python compliance
# check, no exceptions.
MUTATING_TOOLS = frozenset(
    {"recut", "update_captions", "update_audio", "adjust_pacing", "set_framing",
     "place_image_overlay", "remove_image_overlay"}
)

COMPLIANCE_TOOL = "check_requirement_compliance"

# The only statuses the `compliance` array may contain.
COMPLIANCE_STATUSES = frozenset({"clean", "violations", "unverified"})


# --------------------------------------------------------------------------
# Errors -- each carries the HTTP status the endpoint should return.
# --------------------------------------------------------------------------


class ChatError(Exception):
    """Base for everything the endpoint turns into a structured error body.

    Carries an optional `partial`: the ChatTurnResult of a turn that failed
    *after* it had already executed edits. Those edits are on disk and were not
    rolled back, so their compliance verdicts have to reach the caller even
    though the turn is being reported as a failure. Absence must never read as
    a pass -- including on the error path.
    """

    status_code = 500
    code = "chat_error"

    def __init__(self, *args: Any, partial: Optional[dict] = None,
                 partial_notice: str = ""):
        super().__init__(*args)
        self.partial: Optional[dict] = partial
        self.partial_notice: str = partial_notice


class InvalidRequest(ChatError):
    """Malformed body or an unusable campaign id."""

    status_code = 422
    code = "invalid_request"


class CampaignNotFound(ChatError):
    """No such campaign folder under the campaigns directory."""

    status_code = 404
    code = "campaign_not_found"


class CampaignNotRunnable(ChatError):
    """The campaign exists but cannot be refined yet (no candidates, bad brief)."""

    status_code = 409
    code = "campaign_not_runnable"


class LLMNotConfigured(ChatError):
    """No API key configured. Names the variable and the file, never a value."""

    status_code = 503
    code = "llm_not_configured"


class UpstreamRateLimited(ChatError):
    """A provider returned 429 in a context where no fallover applies."""

    status_code = 429
    code = "upstream_rate_limited"


class UpstreamFailure(ChatError):
    """A provider was unreachable or returned an error we cannot act on."""

    status_code = 502
    code = "upstream_failure"


class ProviderChainExhausted(ChatError):
    """No tier answered: each was skipped, spent, rejected, or 5xx-ing.

    Deliberately its own code rather than a generic 500: "all five free tiers
    are spent" and "the server has a bug" are different problems for the user.
    The message names every tier and which of the four it was, so a chain that
    failed because every provider was overloaded does not read as a billing
    problem.
    """

    status_code = 503
    code = "provider_chain_exhausted"


# --------------------------------------------------------------------------
# Secret hygiene
# --------------------------------------------------------------------------
#
# Nothing in this module ever reads a key into a variable, so nothing can
# accidentally format one into a string. This redactor is belt-and-braces for
# text that comes back *from upstream* -- an error body echoing an
# Authorization header, say -- before it is put in an HTTP response or a log.
#
# Five providers means five key formats, and they do not share a prefix:
#
#   DashScope    sk-...            OpenRouter  sk-or-v1-...
#   Groq         gsk_...           Google      AIza...
#   Ollama Cloud opaque -- no pinnable prefix at all
#
# Pattern matching alone therefore cannot be trusted for every tier, which is
# why `redact_provider_text` adds a length-based sweep and a hard truncation on
# top for text that came from a provider rather than from us.

_SECRET_PATTERNS: list[tuple[re.Pattern, Any]] = [
    # Prefixed formats we can pin exactly.
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"), "[redacted]"),  # DashScope, OpenRouter
    (re.compile(r"gsk_[A-Za-z0-9]{16,}"), "[redacted]"),  # Groq
    (re.compile(r"AIza[A-Za-z0-9_\-]{16,}"), "[redacted]"),  # Google AI Studio
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{6,}"), "Bearer [redacted]"),
    # Any `key = value` / `token: value` / `secret=value` assignment, with or
    # without an `api` prefix. Google authenticates with a bare `?key=`, and
    # several providers echo the header name back inside the error body.
    #
    # `(?<![A-Za-z0-9])` rather than `\b`: `_` is a word character, so `\b`
    # cannot fire between it and the `K` in an env-line of the shape
    # `<PROVIDER>_API_KEY=<token>` -- that shape would have slipped past a `\b`
    # here. Letters and digits are still excluded, so `monkey: ...` does not
    # match.
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9])((?:api[\-_ ]?)?(?:key|token|secret)s?"
            r"[\"']?\s*[:=]\s*[\"']?)([^\s,\"'}\]\[&]{6,})"
        ),
        lambda m: m.group(1) + "[redacted]",
    ),
]

# A long unbroken run of key-ish characters containing both a letter and a
# digit. This is the only thing that catches a provider whose key has no
# distinguishing prefix (Ollama Cloud), so it is applied to provider-supplied
# text specifically -- not to our own messages, where it would eat long
# campaign ids.
_OPAQUE_TOKEN_RE = re.compile(
    r"\b(?=[A-Za-z0-9_\-]*[A-Za-z])(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{24,}\b"
)

# Upstream error text is quoted back to the user for diagnosis, but it is
# untrusted input. Cap it.
PROVIDER_DETAIL_MAX_CHARS = 240
# Tiers whose key format has no pinnable prefix get a harder cap, because
# pattern matching is doing less of the work for them.
OPAQUE_KEY_DETAIL_MAX_CHARS = 120


def redact(text: Any) -> str:
    """Strip anything shaped like a credential out of arbitrary text."""
    out = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_provider_text(text: Any, config: Optional["ProviderConfig"] = None) -> str:
    """Redact, sweep long opaque tokens, then truncate. For upstream text only.

    Three layers, because no one of them covers all five tiers:
      1. `redact` handles the four providers with a pinnable key prefix.
      2. the opaque-token sweep handles the one that has none.
      3. truncation bounds how much untrusted text is quoted back at all.
    """
    out = _OPAQUE_TOKEN_RE.sub("[redacted]", redact(text))
    limit = (
        OPAQUE_KEY_DETAIL_MAX_CHARS
        if config is not None and config.opaque_key
        else PROVIDER_DETAIL_MAX_CHARS
    )
    if len(out) > limit:
        out = out[:limit].rstrip() + " ...[truncated]"
    return out


def redact_payload(value: Any) -> Any:
    """Recursively redact every string in a response body.

    A final sweep so hygiene does not depend on every future `warnings.append`
    remembering to redact. Applied to the 200 body as well as error bodies --
    provider text reaches the caller on both paths.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_payload(v) for v in value]
    return value


def load_env_file(project_root: Optional[Path] = None) -> Optional[str]:
    """Load `.env` into the process environment. Returns a note, never a value.

    python-dotenv is optional at import time so this module (and its tests) run
    without it installed. The key's value is never returned, logged, or bound.
    """
    root = Path(project_root) if project_root else PROJECT_ROOT
    env_path = root / ENV_FILE_NAME
    try:
        from dotenv import load_dotenv  # type: ignore
    except ImportError:
        return (
            "python-dotenv is not installed, so "
            f"{ENV_FILE_NAME} was not read; the provider keys "
            f"({', '.join(PROVIDER_ENV_VARS)}) must already be in the "
            "environment. Install it with `pip install -r requirements.txt`."
        )
    if not env_path.is_file():
        return None
    load_dotenv(dotenv_path=str(env_path), override=False)
    return None


def parked_summary(config: ProviderConfig, max_chars: int = 150) -> str:
    """One short line saying why a tier is parked; full text in `parked_reason`.

    Splits on ". " rather than "." so it does not cut a reason in half at the
    dot inside an error code like `AllocationQuota.FreeTierOnly` -- which is
    exactly what a naive split did, producing a sentence that stopped mid-word.
    """
    text = " ".join(config.parked_reason.split())
    head = text.split(". ")[0]
    if len(head) > max_chars:
        head = head[:max_chars].rstrip() + "..."
    return head


def provider_key_present(config: ProviderConfig) -> bool:
    """True when this tier's key is set. Returns a bool, never the key."""
    return bool(os.environ.get(config.env_var, "").strip())


def configured_providers(
    chain: Sequence[ProviderConfig] = PROVIDER_CHAIN,
) -> list[str]:
    """Names of the tiers that have a key present. No values, ever."""
    return [p.name for p in chain if provider_key_present(p)]


def api_key_configured() -> bool:
    """True when *any* tier in the chain is usable. A bool, not a key."""
    return bool(configured_providers())


def require_api_key(project_root: Optional[Path] = None) -> None:
    """Raise a message naming the variables and the file -- never a value."""
    if api_key_configured():
        return
    load_env_file(project_root)
    if api_key_configured():
        return
    root = Path(project_root) if project_root else PROJECT_ROOT
    tiers = "\n".join(
        f"       {i}. {p.env_var:<20} {p.label} ({p.where_to_get_a_key})"
        for i, p in enumerate(PROVIDER_CHAIN, start=1)
    )
    # Parked tiers are listed too, but separately and marked as switched off --
    # otherwise a user sets that key, gets nothing, and has no way to find out
    # why. Setting it is genuinely not the fix.
    parked = "".join(
        f"\n       (parked, not tried: {p.env_var:<20} {p.label} -- "
        f"{parked_summary(p)})"
        for p in PARKED_PROVIDERS
    )
    raise LLMNotConfigured(
        "No LLM provider is configured: none of the active chain's keys are "
        "set.\n"
        f"  -> Create {root / ENV_FILE_NAME} with at least one of these lines "
        f"(the chain is tried top to bottom):\n{tiers}{parked}\n"
        f"  -> {ENV_FILE_NAME} is already gitignored; "
        f"see {ENV_FILE_NAME}.example for the expected variable names.\n"
        "  -> This tool never generates, stores, or transmits your keys "
        "anywhere but the provider you configured."
    )


def build_provider_client(
    config: ProviderConfig, project_root: Optional[Path] = None
) -> Any:
    """Construct one tier's OpenAI-compatible client.

    `openai` is imported here rather than at module scope so the chat loop can
    be unit-tested with a fake client on a machine that has not installed it.
    """
    if not provider_key_present(config):
        load_env_file(project_root)
    if not provider_key_present(config):
        root = Path(project_root) if project_root else PROJECT_ROOT
        raise LLMNotConfigured(
            f"{config.env_var} is not set, so the {config.label} tier cannot be "
            f"used.\n"
            f"  -> Add `{config.env_var}=<your key>` to {root / ENV_FILE_NAME} "
            f"(already gitignored). Get one from {config.where_to_get_a_key}."
        )
    try:
        from openai import OpenAI  # type: ignore
    except ImportError as exc:  # pragma: no cover - environment problem
        raise LLMNotConfigured(
            "The `openai` package is not installed (it is the "
            "OpenAI-compatible client used for every tier of the provider "
            "chain).\n  -> pip install -r requirements.txt"
        ) from exc
    # The value is passed straight from the environment into the client and is
    # never bound to a name here.
    #
    # max_retries=0 is deliberate and load-bearing. The SDK retries 429 on its
    # own by default, which on a free tier means burning several requests of a
    # quota that is *already* exhausted before our fallover ever sees the
    # error. Retrying is this chain's job, and its answer is "ask the next
    # provider", not "ask the same one again". The timeout stops one
    # unreachable tier from stalling the whole chain.
    return OpenAI(
        api_key=os.environ[config.env_var],
        base_url=config.base_url,
        timeout=config.timeout_s,
        max_retries=SDK_RETRIES,
    )


def build_client(project_root: Optional[Path] = None) -> Any:
    """The primary tier's client. Kept for callers that want just tier 1."""
    require_api_key(project_root)
    return build_provider_client(PRIMARY_PROVIDER, project_root)


# --------------------------------------------------------------------------
# Schema translation: TOOL_SCHEMAS -> OpenAI-style function schemas
# --------------------------------------------------------------------------
#
# One source of truth. `tools.py` owns the schemas; this derives the wire format
# at import time. There is deliberately no second hand-written copy, because the
# two would drift and the model would start over-promising -- `adjust_pacing`'s
# stated scope limit in particular has to reach the model verbatim.


def _normalize_json_schema(node: Any) -> Any:
    """Recursively rewrite union `type: [...]` into `anyOf`, losslessly.

    JSON Schema allows both spellings; the OpenAI function-calling dialect is
    consistently exercised with single-type properties, and `anyOf` is the more
    widely accepted form. Descriptions and property names are copied untouched
    -- this only changes how a union of types is spelled.
    """
    if isinstance(node, list):
        return [_normalize_json_schema(v) for v in node]
    if not isinstance(node, dict):
        return node

    out = {k: _normalize_json_schema(v) for k, v in node.items()}
    kinds = out.get("type")
    if isinstance(kinds, list):
        del out["type"]
        out["anyOf"] = [{"type": k} for k in kinds]
    return out


def _allow_null(prop: Any) -> Any:
    """Let an OPTIONAL property also accept an explicit JSON null.

    Weaker free-tier models routinely spell "I am not setting this" as
    `"start": null` rather than by omitting the key. Providers validate the
    tool call against the schema we sent them, server-side, before we ever see
    it -- so a bare `{"type": "number"}` turns that habit into a hard 400 that
    kills the whole turn. Groq did exactly this on `recut`:
    `'/start': expected number, but got null`.

    Widening the schema is the honest fix rather than a workaround: null and
    omitted genuinely mean the same thing for every optional argument in
    `TOOL_SCHEMAS` (each maps to a handler default). `_drop_null_optionals`
    then strips them at dispatch so the handler still sees "omitted", which is
    what keeps a non-None default like `recut(snap=True)` intact.

    REQUIRED properties are deliberately left alone -- for those, null is a
    real error and must still be rejected rather than quietly swallowed.
    """
    if not isinstance(prop, dict):
        return prop
    out = dict(prop)
    if "anyOf" in out:
        variants = list(out["anyOf"])
        if not any(v.get("type") == "null" for v in variants if isinstance(v, dict)):
            variants.append({"type": "null"})
        out["anyOf"] = variants
    elif "type" in out:
        kind = out.pop("type")
        out["anyOf"] = [{"type": kind}, {"type": "null"}]
    return out


def to_openai_tools(schemas: Sequence[dict] = TOOL_SCHEMAS) -> list[dict]:
    """Derive OpenAI-style function schemas from the project's TOOL_SCHEMAS."""
    tools: list[dict] = []
    for schema in schemas:
        params = copy.deepcopy(schema.get("input_schema") or {})
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        params = _normalize_json_schema(params)
        required = set(params.get("required") or ())
        params["properties"] = {
            name: (prop if name in required else _allow_null(prop))
            for name, prop in (params.get("properties") or {}).items()
        }
        tools.append(
            {
                "type": "function",
                "function": {
                    # Verbatim. Softening any of this -- especially the
                    # adjust_pacing scope limit -- lets the model over-promise.
                    "name": schema["name"],
                    "description": schema["description"],
                    "parameters": params,
                },
            }
        )
    return tools


OPENAI_TOOLS: list[dict] = to_openai_tools()
TOOL_NAMES: frozenset = frozenset(s["name"] for s in TOOL_SCHEMAS)


def _schema_description(name: str) -> str:
    for schema in TOOL_SCHEMAS:
        if schema["name"] == name:
            return schema["description"]
    return ""


# --------------------------------------------------------------------------
# System prompt
# --------------------------------------------------------------------------



def _campaign_images_line(session) -> str:
    """One line naming the images available to overlay, or saying there are none."""
    try:
        names = sorted(
            p.relative_to(session.campaign_dir).as_posix()
            for base in (session.campaign_dir, session.campaign_dir / "assets")
            if base.is_dir()
            for p in base.iterdir()
            if p.is_file() and p.suffix.lower() in (
                ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
        )
    except OSError:
        names = []
    if not names:
        return ("Images available to overlay: none in this campaign folder. If the "
                "user wants a logo on the video, they must put the file there first.")
    return "Images available to overlay: " + ", ".join(names)


def build_system_prompt(session: CampaignSession) -> str:
    """Campaign facts plus the rules the model does not get to reinterpret."""
    req = session.brief.required
    lines = [
        "You help a human refine short-form video clips for a UGC clipping "
        "campaign. You edit clips by calling tools. You never post, submit, "
        "upload, or schedule anything, and you never fetch media from the "
        "internet -- the human reviews and posts everything themselves.",
        "",
        f"Campaign: {session.brief.campaign_name}",
        f"Clips available: {', '.join(sorted(session.candidates))}",
        # Named up front so the model can call place_image_overlay with a real
        # filename instead of guessing one and burning a turn on the error.
        _campaign_images_line(session),
        "",
        "REQUIRED brief elements (these are the campaign's hard rules):",
        f"- Aspect ratio: {req.aspect_ratio}",
        f"- Duration: {req.duration}",
    ]
    if req.use_source_audio:
        lines.append("- Audio: the footage's own audio")
    elif req.audio_file is not None:
        lines.append(f"- Audio: the exact track '{req.audio_file.name}'")
    if req.on_screen_text:
        lines.append(f"- On-screen text: {req.on_screen_text!r}")
    if req.hashtags or req.mentions:
        lines.append(
            "- Hashtags/mentions (these go in the post caption, not the video): "
            + " ".join(req.hashtags + req.mentions)
        )
    for item in req.other:
        lines.append(f"- {item}")

    lines += [
        "",
        "How you must behave:",
        "1. Compliance is not yours to assert. After every edit, this "
        "application runs a deterministic Python check against the brief and "
        "shows the user the result directly. Never tell the user a clip is "
        "compliant, passes, or is 'good to go' on your own authority; refer to "
        "the check's result, which is attached to every edit's tool result.",
        "2. If the user asks for something that would break a REQUIRED element, "
        "say so plainly first, then do it if they still want it. Never refuse "
        "silently and never comply silently -- the edit happens and the "
        "violation is shown.",
        "3. Only claim what the tools actually do. In particular: "
        f"adjust_pacing -- {_schema_description('adjust_pacing')} If the user "
        "wants internal jump cuts or dead air removed mid-clip, tell them that "
        "is not built rather than implying adjust_pacing does it.",
        "4. One tool call at a time. Wait for each result before the next.",
        "5. Clip ids look like 'candidate_01'. If the user is vague about which "
        "clip, ask rather than guessing.",
        "6. Be brief and concrete. Say what changed and what the check said.",
        "7. Users describe symptoms, not tools. Translate before you call "
        "anything:",
        "   - 'cut off at the sides', 'the end screen/logo/text is chopped', "
        "'it was landscape and is now too zoomed in' -> set_framing "
        "(mode='fit'). This is FRAMING, not timing. Do not call recut for it.",
        "   - 'too long', 'too short', 'tighten it' -> adjust_pacing.",
        "   - 'start/end it somewhere else', 'begin at 0:42' -> recut, with "
        "real seconds.",
        "   - 'captions too small/late/wrong wording/wrong position' -> "
        "update_captions.",
        "   - 'different moment', 'what else is there' -> "
        "list_alternate_moments first, then act on a real timestamp from it.",
        "8. Never invent a timestamp. If you do not know where something is in "
        "the source, call list_alternate_moments or ask -- do not guess a "
        "number, and do not call a tool with empty or null arguments hoping it "
        "will work out. Omit an argument you are not setting.",
        "9. If nothing in your tool list can do what was asked, say so plainly "
        "and describe what the tools can do instead. Do not call the nearest "
        "tool as a substitute -- a real edit that was not asked for is worse "
        "than an honest 'that is not built'.",
        "",
        "NOT BUILT. If the user asks for any of these, say so directly and do "
        "not call a tool. Never imply a tool does one of them:",
        *_not_built_lines(),
    ]
    if session.notes:
        lines += ["", "Notes about this campaign's data:"] + [
            f"- {n}" for n in session.notes
        ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Conversation history -- one JSON file per campaign
# --------------------------------------------------------------------------
#
# Mirrors ClipStateStore: format_version, atomic write-then-replace, and a
# corrupt file starts fresh with a note rather than taking the conversation
# down. Step 3 swaps this for SQLite behind the same three methods.


def trim_history(
    messages: Sequence[dict], max_messages: int = MAX_HISTORY_MESSAGES
) -> tuple[list[dict], Optional[str]]:
    """Drop the oldest *whole turns* until the history fits.

    A turn starts at a `role: "user"` message and runs to just before the next
    one. Cutting anywhere else can separate an assistant message carrying
    `tool_calls` from its `role: "tool"` replies, which the API rejects -- so
    the only legal cut points are user-message indices.
    """
    msgs = list(messages)
    if len(msgs) <= max_messages:
        return msgs, None

    starts = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    if not starts:
        # No turn boundary exists; refuse to cut rather than orphan a tool reply.
        return msgs, (
            "chat history has no user-turn boundary to trim at, so it was left "
            "at full length."
        )

    for start in starts:
        if start == 0:
            continue
        if len(msgs) - start <= max_messages:
            return msgs[start:], (
                f"trimmed {start} older message(s) from the conversation "
                f"(whole turns only) to stay under {max_messages}."
            )

    last = starts[-1]
    if last == 0:
        return msgs, (
            "the current turn alone exceeds the history cap; it was kept whole "
            "rather than split."
        )
    return msgs[last:], (
        f"trimmed {last} older message(s); only the most recent turn fits under "
        f"{max_messages}."
    )


def _repair_leading_orphans(messages: list[dict]) -> tuple[list[dict], Optional[str]]:
    """Drop any messages before the first user message.

    A history that begins with a `role: "tool"` message (or an assistant
    tool-call whose replies were lost) is rejected by the API. This can only
    happen after a crash mid-turn.
    """
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            if i == 0:
                return messages, None
            return messages[i:], (
                f"{HISTORY_NAME} began mid-turn; dropped {i} orphaned "
                f"message(s) from the front."
            )
    if messages:
        return [], f"{HISTORY_NAME} contained no complete turn; starting fresh."
    return messages, None


class ChatHistoryStore:
    """Loads and saves one campaign's conversation as plain JSON."""

    def __init__(self, path: Path, messages: Optional[list[dict]] = None):
        self.path = Path(path)
        self.messages: list[dict] = messages or []
        self.load_note: Optional[str] = None
        # Which model last wrote to this chat history. The engine updates it when
        # a fallback tier answers, so the file records what actually replied.
        self.model_note: str = CHAT_MODEL

    @classmethod
    def load(cls, output_dir: Path) -> "ChatHistoryStore":
        path = Path(output_dir) / HISTORY_NAME
        store = cls(path)
        if not path.is_file():
            return store

        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            store.load_note = f"{HISTORY_NAME} could not be read ({exc}); starting fresh."
            return store

        if not isinstance(payload, dict):
            store.load_note = f"{HISTORY_NAME} is not an object; starting fresh."
            return store

        if payload.get("format_version") != _HISTORY_FORMAT_VERSION:
            store.load_note = (
                f"{HISTORY_NAME} was written by a different version "
                f"({payload.get('format_version')!r}); starting fresh."
            )
            return store

        raw = payload.get("messages")
        if not isinstance(raw, list):
            store.load_note = f"{HISTORY_NAME} has no message list; starting fresh."
            return store

        kept = [m for m in raw if isinstance(m, dict) and m.get("role")]
        if len(kept) != len(raw):
            store.load_note = (
                f"{HISTORY_NAME} had {len(raw) - len(kept)} malformed message(s); "
                f"they were skipped."
            )
        kept, repair_note = _repair_leading_orphans(kept)
        if repair_note:
            store.load_note = repair_note
        store.messages = kept
        return store

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": _HISTORY_FORMAT_VERSION,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "model": self.model_note,
            "messages": self.messages,
        }
        # Write-then-replace: a crash mid-write must not destroy the history.
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        return self.path

    def clear(self) -> None:
        """Drop this campaign's CONVERSATION. Not the speech transcript.

        Clips, clip_state.json, renders and the cached faster-whisper transcript
        are all untouched -- this object only ever owns chat_history.json.
        """
        self.messages = []


# --------------------------------------------------------------------------
# Turn result types -- the frozen response contract lives here
# --------------------------------------------------------------------------


@dataclass
class ToolCallRecord:
    """One tool the model asked for, and what Python actually did about it."""

    id: str
    name: str
    arguments: dict = field(default_factory=dict)
    ok: bool = False
    message: str = ""
    clip_id: str = ""
    mutating: bool = False
    error: Optional[str] = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
            "ok": self.ok,
            "message": self.message,
            "clip_id": self.clip_id,
            "mutating": self.mutating,
            "error": self.error,
            "warnings": self.warnings,
        }


@dataclass
class ComplianceEntry:
    """A Python-produced verdict. Never parsed out of the model's prose.

    `status` and `report` are formally coupled, and the coupling is enforced in
    `__post_init__` rather than left as a convention:

        clean / violations  ->  `report` MUST be present
        unverified          ->  `report` MUST be absent

    Both directions matter, because a client renders the two separately: a
    "VIOLATES the brief" badge above an empty detail block, or an
    "UNVERIFIED - not a pass" badge above a full green report, are each a badge
    disagreeing with its own evidence. Making the pair unconstructible is the
    only way that disagreement stops being a thing a future edit can reintroduce.

    Construct verdict entries through `from_tool_result`, never by hand: a tool
    that returns ok=True with no report at all is a real possibility
    (`ToolResult.compliance` is Optional), and the factory turns that into an
    honest `unverified` instead of raising inside the guardrail.
    """

    clip_id: str
    status: str  # clean | violations | unverified
    after_tool: str = ""
    violations: list[str] = field(default_factory=list)
    # Verbatim ComplianceReport.to_dict(). Present iff status is not unverified.
    report: Optional[dict] = None
    error: Optional[str] = None
    # False when the tool this check followed reported FAILURE. The verdict is
    # still real -- it describes the clip as it stands now -- but the caller
    # needs to know the edit did not complete cleanly.
    after_tool_ok: bool = True

    def __post_init__(self) -> None:
        if self.status not in COMPLIANCE_STATUSES:
            raise ValueError(
                f"compliance status {self.status!r} is not one of "
                f"{sorted(COMPLIANCE_STATUSES)}"
            )
        if self.status == "unverified":
            if self.report is not None:
                raise ValueError(
                    "compliance status 'unverified' cannot carry a report: "
                    "'unverified' means the check did not produce a verdict, so "
                    "a report attached to it would contradict its own badge. "
                    "Use status 'clean' or 'violations' if there really is one."
                )
        elif self.report is None:
            raise ValueError(
                f"compliance status {self.status!r} requires a report: a "
                f"verdict with no evidence renders as a badge whose detail "
                f"block silently disagrees with it. Use 'unverified' (with an "
                f"`error`) when the check could not produce a report -- "
                f"'unverified' is never a pass, so nothing is hidden by it."
            )

    @classmethod
    def unverified(
        cls, clip_id: str, after_tool: str, error: str
    ) -> "ComplianceEntry":
        """The check did not produce a verdict. Never a pass, never silence."""
        return cls(
            clip_id=clip_id,
            status="unverified",
            after_tool=after_tool,
            error=error,
        )

    @classmethod
    def from_tool_result(
        cls, result: ToolResult, after_tool: str, fallback_clip_id: str = ""
    ) -> "ComplianceEntry":
        """Build an entry from a successful `check_requirement_compliance`.

        The one place a clean/violations entry is minted, so the "a verdict
        always carries its report" invariant has exactly one thing to police.
        A missing report degrades to `unverified` here instead of raising: the
        guardrail must never be the thing that takes a turn down, and a clip
        whose report went missing is genuinely unknown, not clean.
        """
        clip_id = result.clip_id or fallback_clip_id
        if result.compliance is None:
            return cls.unverified(
                clip_id,
                after_tool,
                "the compliance check reported success but returned no report, "
                "so there is no verdict to show. Treat compliance as unknown, "
                "not as a pass.",
            )
        return cls(
            clip_id=clip_id,
            status="violations" if result.violations else "clean",
            after_tool=after_tool,
            violations=list(result.violations),
            report=result.compliance,
        )

    def to_dict(self) -> dict:
        return {
            "clip_id": self.clip_id,
            "status": self.status,
            "after_tool": self.after_tool,
            "violations": self.violations,
            "report": self.report,
            "error": self.error,
            "after_tool_ok": self.after_tool_ok,
        }


@dataclass
class ChatTurnResult:
    """Everything one POST /chat/{campaign_id} returns."""

    campaign_id: str
    reply: str = ""
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    compliance: list[ComplianceEntry] = field(default_factory=list)
    clips_changed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    truncated: bool = False
    model: str = CHAT_MODEL
    # -- provider chain (added when the chain replaced the single provider) --
    provider: str = PRIMARY_PROVIDER.name
    provider_label: str = PRIMARY_PROVIDER.label
    provider_fallback: bool = False
    provider_chain: list[ProviderAttempt] = field(default_factory=list)
    # Mutating tool calls that actually EXECUTED this turn -- incremented the
    # moment the handler returns, so it counts edits that reached the renderer
    # whether they succeeded or failed. Calls rejected before dispatch (bad JSON
    # arguments, a non-object argument, an unknown tool name) never touched a
    # clip and are deliberately not counted here.
    edits_executed: int = 0

    # -- "did the guardrail run?", answered by the response itself -----------
    #
    # Without these a client has to correlate `compliance[]` against
    # `tool_calls[].mutating` to tell "no clip was modified" (empty array is
    # correct and clean) from "a clip was modified and its verdict went
    # missing" (empty array is an alarm). That inference used to live in the
    # dashboard, which means it lived in exactly one client and every other
    # client read a missing verdict as a pass. Both are derived, never stored,
    # so they cannot drift from the arrays they describe.

    @property
    def compliance_ran(self) -> bool:
        """True when the deterministic Python check produced at least one verdict."""
        return bool(self.compliance)

    @property
    def compliance_complete(self) -> bool:
        """True when every executed edit has a Python verdict in `compliance[]`.

        False is the alarm state: an edit ran and its verdict is missing. It is
        computed here rather than left to the client precisely so that a client
        which renders nothing but this flag still cannot mistake a missing
        verdict for a clean one.
        """
        verdicts = sum(
            1 for c in self.compliance if c.after_tool in MUTATING_TOOLS
        )
        return verdicts >= self.edits_executed

    def redact_in_place(self) -> "ChatTurnResult":
        """Sweep every string this turn will hand out. Returns self.

        Called once, at the point the result leaves the chat loop -- so a
        result is redaction-safe *by construction*, not because whoever
        transports it remembered to sweep. The CLI, a test, and an importing
        dashboard get the same guarantee the HTTP layer does. `server.py` still
        sweeps as belt-and-braces; that is now genuinely redundant rather than
        load-bearing.
        """
        self.reply = redact(self.reply)
        self.warnings = [redact(w) for w in self.warnings]
        for call in self.tool_calls:
            call.message = redact(call.message)
            call.error = redact(call.error) if call.error else call.error
            call.warnings = [redact(w) for w in call.warnings]
            call.arguments = redact_payload(call.arguments)
        for entry in self.compliance:
            entry.error = redact(entry.error) if entry.error else entry.error
            entry.violations = [redact(v) for v in entry.violations]
            if entry.report is not None:
                entry.report = redact_payload(entry.report)
        for attempt in self.provider_chain:
            attempt.detail = redact(attempt.detail)
        return self

    def to_dict(self) -> dict:
        return {
            "campaign_id": self.campaign_id,
            "reply": self.reply,
            "tool_calls": [t.to_dict() for t in self.tool_calls],
            "compliance": [c.to_dict() for c in self.compliance],
            "clips_changed": self.clips_changed,
            "warnings": self.warnings,
            "usage": self.usage,
            "truncated": self.truncated,
            "model": self.model,
            "provider": self.provider,
            "provider_label": self.provider_label,
            "provider_fallback": self.provider_fallback,
            "provider_chain": [a.to_dict() for a in self.provider_chain],
            "compliance_ran": self.compliance_ran,
            "edits_executed": self.edits_executed,
            "compliance_complete": self.compliance_complete,
            # A complete turn says so about itself. `error_body` flips this to
            # true on the partial it attaches to an error, so a body that has
            # been cached, logged, or replayed out of context still carries the
            # fact that it is a fragment of a FAILED turn -- rather than being
            # shape-identical to a 200 and readable as a successful one.
            "partial": False,
        }


def incomplete_turn_notice(result: ChatTurnResult) -> str:
    """Plain-text summary of what really happened before a turn blew up.

    Goes into the *message* of the error body, not just the structured
    `partial`, so a client that only renders `error.message` still learns that
    an edit landed and whether it broke the brief.
    """
    if not result.tool_calls:
        return ""

    bits: list[str] = []
    edits = [t for t in result.tool_calls if t.mutating and t.ok]
    if edits:
        clips = ", ".join(result.clips_changed) or "an unnamed clip"
        bits.append(
            f"IMPORTANT: this turn failed only AFTER {len(edits)} edit(s) had "
            f"already been rendered to disk ({clips}). Nothing was rolled back."
        )

    # An edit that reported FAILURE may still have changed the clip: the
    # renderer swaps the file over before its final bookkeeping. That deserves
    # the same plain-text warning as a successful edit, because a client that
    # renders only `error.message` never sees `after_tool_ok: false`.
    failed_edits = [t for t in result.tool_calls if t.mutating and not t.ok]
    if failed_edits:
        targets = ", ".join(
            sorted({t.clip_id for t in failed_edits if t.clip_id})
        ) or "an unnamed clip"
        bits.append(
            f"IMPORTANT: {len(failed_edits)} edit(s) reported FAILURE "
            f"({targets}), but the renderer replaces the clip file before its "
            f"final bookkeeping, so the clip may have changed anyway. Python "
            f"re-checked compliance regardless; those entries are marked "
            f"after_tool_ok=false."
        )

    for entry in result.compliance:
        if entry.status == "violations":
            bits.append(
                f"COMPLIANCE (deterministic Python check): "
                f"{entry.clip_id or 'the edited clip'} VIOLATES REQUIRED brief "
                f"element(s): {', '.join(entry.violations)}."
            )
        elif entry.status == "unverified":
            bits.append(
                f"COMPLIANCE: {entry.clip_id or 'the edited clip'} could NOT be "
                f"verified ({entry.error}). Treat compliance as unknown, not as "
                f"a pass."
            )
    if result.compliance and not bits:
        bits.append("COMPLIANCE: see the `partial.compliance` array below.")
    if bits:
        bits.append(
            "The full turn so far, including every compliance verdict, is in "
            "this response's `partial` field."
        )
    return " ".join(bits)


def mark_partial(turn_body: dict) -> dict:
    """Stamp a turn body as a fragment of a FAILED turn. Returns a copy.

    A partial is shape-identical to a 200 body, which is convenient -- a client
    renders it with the same code -- and dangerous, because once it is detached
    from the error that carried it (cached, logged, replayed, forwarded) there
    is nothing left in it saying the turn did not finish. So it says so itself.
    `ChatTurnResult.to_dict` already emits `partial: false`; this is the only
    thing that ever sets it true, and the field is always present either way, so
    the marker cannot be missing-and-therefore-ambiguous.
    """
    marked = dict(turn_body)
    marked["partial"] = True
    return marked


def error_body(code: str, message: str, partial: Optional[dict] = None) -> dict:
    """Build the one error body shape. No web framework involved.

    This lives here rather than in `server.py` precisely so it can be unit
    tested: the hop between "the verdict left `run_turn`" and "the verdict
    reached the caller" is exactly where a partial result could go missing
    without anyone noticing. `server.py` only wraps the returned dict in a
    JSONResponse.

    `error` keeps its two documented keys. `partial` is a sibling, present only
    when a turn failed after it had already executed tool calls, and marked
    `partial: true` inside itself so it can never be mistaken for a 200.
    """
    body: dict = {"error": {"code": code, "message": redact(message)}}
    if partial is not None:
        body["partial"] = mark_partial(redact_payload(partial))
    return body


def error_body_from(exc: Exception, code: str, message: str) -> dict:
    """Error body for an exception, folding in any partial turn it carries."""
    notice = getattr(exc, "partial_notice", "") or ""
    return error_body(
        code,
        f"{notice} {message}".strip() if notice else message,
        getattr(exc, "partial", None),
    )


# --------------------------------------------------------------------------
# Campaign id validation
# --------------------------------------------------------------------------

# One path component: starts alphanumeric, then alphanumerics, dot, dash,
# underscore. That alone excludes separators, "..", and the leading "." / "_"
# that `discover_campaigns` treats as hidden/template folders.
_CAMPAIGN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")


def resolve_campaign_dir(
    campaign_id: str, campaigns_dir: Optional[Path] = None
) -> Path:
    """Map a campaign id to its folder, refusing anything that escapes the root."""
    root = Path(campaigns_dir) if campaigns_dir else DEFAULT_CAMPAIGNS_DIR
    root = root.resolve()

    if not isinstance(campaign_id, str) or not campaign_id:
        raise InvalidRequest("campaign_id is required.")
    if campaign_id != campaign_id.strip():
        raise InvalidRequest("campaign_id must not have leading or trailing whitespace.")
    if not _CAMPAIGN_ID_RE.match(campaign_id):
        raise InvalidRequest(
            f"campaign_id {campaign_id!r} is not a valid campaign folder name. "
            f"Use a single folder name: letters, digits, dot, dash, underscore, "
            f"starting with a letter or digit."
        )
    if campaign_id.endswith("."):
        raise InvalidRequest("campaign_id must not end with a dot.")

    candidate = (root / campaign_id).resolve()
    # Belt and braces: even though the pattern cannot express traversal, the
    # resolved path must sit directly inside the campaigns directory.
    if candidate.parent != root:
        raise InvalidRequest(
            f"campaign_id {campaign_id!r} does not resolve to a folder directly "
            f"inside the campaigns directory."
        )
    if not candidate.is_dir():
        raise CampaignNotFound(f"No campaign folder named {campaign_id!r}.")
    return candidate


# --------------------------------------------------------------------------
# Tool dispatch
# --------------------------------------------------------------------------


def _optional_params(tool_name: str) -> frozenset:
    """Argument names a tool declares but does not require."""
    for schema in TOOL_SCHEMAS:
        if schema["name"] == tool_name:
            params = schema.get("input_schema") or {}
            return frozenset(params.get("properties") or ()) - frozenset(
                params.get("required") or ()
            )
    return frozenset()


def _drop_null_optionals(tool_name: str, args: dict) -> dict:
    """Treat `"x": null` on an OPTIONAL argument as if `x` were omitted.

    The counterpart to `_allow_null`. Passing the null straight through would
    not be equivalent to omitting it: `recut(snap=True)` and every other
    non-None default would be overwritten with None and evaluate falsey, so
    "start at 12s" would silently also disable boundary snapping.

    Scoped to optional arguments on purpose. A null in a REQUIRED slot is left
    in place so the handler raises on it -- stripping it would turn a real
    error into a confusing "missing argument" further down.
    """
    optional = _optional_params(tool_name)
    return {k: v for k, v in args.items() if not (v is None and k in optional)}


def build_dispatch(session: CampaignSession) -> dict[str, Callable[..., ToolResult]]:
    """Explicit name -> bound method table.

    Written out by hand on purpose. Attribute lookup by a model-supplied name
    would expose every method on the session, including `apply` and `verify`,
    to anything the model decided to type.
    """
    return {
        "recut": session.recut,
        "list_alternate_moments": session.list_alternate_moments,
        "update_captions": session.update_captions,
        "update_audio": session.update_audio,
        "set_framing": session.set_framing,
        "adjust_pacing": session.adjust_pacing,
        "place_image_overlay": session.place_image_overlay,
        "remove_image_overlay": session.remove_image_overlay,
        COMPLIANCE_TOOL: session.check_requirement_compliance,
    }


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


def _as_plain(value: Any) -> Any:
    """Best-effort convert an SDK object to plain JSON-safe data."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {k: _as_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_as_plain(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return dump()
        except Exception:  # noqa: BLE001 - fall through to vars()
            pass
    return {k: _as_plain(v) for k, v in vars(value).items()} if hasattr(value, "__dict__") else str(value)


def _tool_call_extras(call: Any) -> Optional[dict]:
    """Vendor extensions hanging off a tool call, if the provider sent any.

    Gemini's OpenAI-compatible layer attaches
    `extra_content.google.thought_signature` to every function call and then
    REJECTS the next request with a 400 if that field is missing from the
    assistant message we echo back. Flattening it away broke every multi-step
    tool conversation on that tier -- found by live testing, because a
    single-round-trip mock never replays an assistant tool call.

    Kept generic rather than Gemini-specific: `extra_content` is the
    OpenAI-compatible convention for vendor extensions, so preserving it
    verbatim is the right behaviour for any provider that uses it.
    """
    extra = getattr(call, "extra_content", None)
    if extra is None:
        model_extra = getattr(call, "model_extra", None)
        if isinstance(model_extra, dict):
            extra = model_extra.get("extra_content")
    if not extra:
        return None
    plain = _as_plain(extra)
    return plain if isinstance(plain, dict) and plain else None


def _message_to_dict(message: Any) -> dict:
    """Flatten an SDK assistant message into a plain, re-sendable dict."""
    out: dict = {"role": "assistant", "content": getattr(message, "content", None) or ""}
    calls = getattr(message, "tool_calls", None)
    if calls:
        flattened = []
        for c in calls:
            entry = {
                "id": getattr(c, "id", "") or "",
                "type": "function",
                "function": {
                    "name": getattr(c.function, "name", "") or "",
                    "arguments": getattr(c.function, "arguments", "") or "",
                },
            }
            extras = _tool_call_extras(c)
            if extras is not None:
                entry["extra_content"] = extras
            flattened.append(entry)
        out["tool_calls"] = flattened
    return out


def _accumulate_usage(total: dict, response: Any) -> None:
    usage = getattr(response, "usage", None)
    total["requests"] = total.get("requests", 0) + 1
    if usage is None:
        return
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, key, None)
        if isinstance(value, int):
            total[key] = total.get(key, 0) + value


# --------------------------------------------------------------------------
# Fallover classification
# --------------------------------------------------------------------------
#
# The narrowest predicate that does the job. Bare `except Exception: try the
# next provider` would let a malformed schema, a 400, or a bug in our own
# dispatch be masked by whichever tier happened to answer next -- the failure
# would look like a successful downgrade. So: quota and rate limit only.

# 429 is unambiguous everywhere in the chain.
QUOTA_STATUS_CODES = frozenset({429})

# 5xx: the provider is having a bad time, which is neither our fault nor the
# user's. Retried in place before the chain moves on -- see
# `is_transient_server_error`. 529 is an "overloaded" code used by several
# OpenAI-compatible hosts.
TRANSIENT_STATUS_CODES = frozenset({500, 502, 503, 504, 529})

# SDK exception classes that mean 5xx without always carrying a status code.
_TRANSIENT_EXCEPTION_NAMES = frozenset({"InternalServerError"})

# 402/403 are only quota when the body says so -- a plain 403 is a permissions
# problem, which is a misconfigured tier, not a spent one.
QUOTA_IF_BODY_SAYS_SO_STATUS_CODES = frozenset({402, 403})

# Provider-specific `error.code` / `error.status` values, lowercased.
QUOTA_ERROR_CODES = frozenset({
    "insufficient_quota",  # OpenAI-compatible classic
    "insufficient_user_quota",
    "insufficient_balance",
    "quota_exceeded",
    "allocated_quota_exceeded",  # DashScope
    "rate_limit_exceeded",
    "rate_limit_reached",
    "requestlimitexceeded",  # DashScope throttling
    "throttling",
    "throttling_ratequota",
    "resource_exhausted",  # Gemini's OpenAI-compat layer
    "billing_hard_limit_reached",
    "arrearage",  # DashScope: account in arrears
    "prepaid_bill_overdue",
    "free_tier_exhausted",
    # Observed live from DashScope (US region, 2026-08-02): a 403 whose `code`
    # and `type` are both this, message "The free quota has been exhausted".
    # It was only classified as quota by accident, because the message happens
    # to contain the substring "free tier" further along. Pinning the code
    # makes it deliberate.
    "allocationquota.freetieronly",
})

# Phrases that make a 402/403 a quota problem rather than a permissions one.
QUOTA_BODY_PHRASES = (
    "insufficient quota",
    "insufficient credit",
    "insufficient balance",
    "quota exceeded",
    "exceeded your current quota",
    "out of credit",
    "credit balance",
    "billing hard limit",
    "add more credits",
    "upgrade to increase",
    "free tier",
    "daily limit",
    "rate limit",
    "resource has been exhausted",
    "free quota has been exhausted",  # DashScope, observed live
    "arrears",
    "overdue",
    # Observed live from Ollama Cloud: a 403 reading "this model requires a
    # subscription, upgrade for access". That is an entitlement/plan limit --
    # the free tier does not cover this model -- NOT a bad key. Without these
    # phrases it landed in `is_auth_error` and told the user to go check
    # OLLAMA_API_KEY, sending them after a problem they do not have.
    "requires a subscription",
    "upgrade for access",
    "requires a paid",
    "not available on your plan",
)


def _status_code_of(exc: Exception) -> Optional[int]:
    """Best-effort HTTP status for an SDK exception, from wherever it hides."""
    for attr in ("status_code", "status", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    if isinstance(value, int):
        return value
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict) and isinstance(inner.get("code"), int):
            return inner["code"]
    return None


def _error_codes_of(exc: Exception) -> set[str]:
    """Every provider-supplied error code/type/status token, lowercased."""
    found: set[str] = set()

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            found.add(value.strip().lower())

    for attr in ("code", "type"):
        add(getattr(exc, attr, None))
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        inner = body.get("error") if isinstance(body.get("error"), dict) else body
        if isinstance(inner, dict):
            for key in ("code", "type", "status", "reason"):
                add(inner.get(key))
    return found


def _error_text(exc: Exception) -> str:
    """Redacted, lowercased text of an exception plus its body, for matching."""
    parts = [str(exc)]
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            parts.append(json.dumps(body, default=str))
        except (TypeError, ValueError):  # pragma: no cover - exotic bodies
            parts.append(str(body))
    return redact(" ".join(parts)).lower()


def is_quota_error(exc: Exception) -> bool:
    """True only for quota / rate-limit exhaustion -- the one fallover trigger.

    Everything else (400, 401, 404, 422, 500, our own ChatErrors, a bug in
    dispatch) returns False and is re-raised as itself. This is the single
    place that decision is made.
    """
    if isinstance(exc, ChatError):
        # Our own typed errors are never a reason to try another provider.
        return False

    if QUOTA_ERROR_CODES & _error_codes_of(exc):
        return True

    status = _status_code_of(exc)
    if status in QUOTA_STATUS_CODES:
        return True
    if type(exc).__name__ == "RateLimitError":
        return True
    if status in QUOTA_IF_BODY_SAYS_SO_STATUS_CODES:
        text = _error_text(exc)
        return any(phrase in text for phrase in QUOTA_BODY_PHRASES)
    return False


def is_transient_server_error(exc: Exception) -> bool:
    """True for a 5xx: the tier is broken or busy right now, not spent or wrong.

    Its own state, deliberately separate from `is_quota_error` and
    `is_auth_error`, because the right response differs:

      * quota  -> move on at once; asking again cannot help.
      * auth   -> skip at once; asking again cannot help either.
      * 5xx    -> ask AGAIN, with backoff, before giving up on the tier.

    This is the one place a fall-through can be preceded by a retry. It is
    narrow on purpose: HTTP 5xx status codes only. A dropped connection or a
    client-side timeout is *not* included -- we cannot tell whether the
    provider processed that request, and the model call is the only thing that
    would be repeated, so silence about it is the honest default.

    Note 529 is in the set: several OpenAI-compatible hosts use it for
    "overloaded", which is the same condition as 503 with a different number.
    """
    if isinstance(exc, ChatError):
        return False
    # A 5xx is never quota and never auth; those are 4xx. Checking anyway keeps
    # the three predicates provably disjoint even if a provider mislabels.
    if is_quota_error(exc):
        return False
    status = _status_code_of(exc)
    if status is not None and status in TRANSIENT_STATUS_CODES:
        return True
    return type(exc).__name__ in _TRANSIENT_EXCEPTION_NAMES


def retry_delay_s(attempt: int) -> float:
    """Backoff before retry number `attempt` (1-based). Pure, so it is testable.

    Exponential, capped, and deliberately without jitter: the attempt count is
    tiny, there is exactly one client, and a deterministic delay is one the
    tests can assert on exactly rather than approximately.
    """
    if attempt < 1:
        return 0.0
    return min(
        TRANSIENT_RETRY_BASE_DELAY_S * (2 ** (attempt - 1)),
        TRANSIENT_RETRY_MAX_DELAY_S,
    )


def is_auth_error(exc: Exception) -> bool:
    """True when the tier's credentials were rejected -- misconfigured, not spent.

    Kept strictly distinct from `is_quota_error`: a wrong key produces its own
    visible warning so the user fixes it, instead of quietly looking like a
    free tier that ran out.
    """
    if isinstance(exc, ChatError):
        return False
    if is_quota_error(exc):
        return False
    status = _status_code_of(exc)
    name = type(exc).__name__
    if status == 401 or name == "AuthenticationError":
        return True
    if status == 403 or name == "PermissionDeniedError":
        return True
    return False


def _classify_upstream(exc: Exception, config: Optional[ProviderConfig] = None) -> ChatError:
    """Turn an SDK exception into our own error type, with the text redacted."""
    cfg = config or PRIMARY_PROVIDER
    detail = redact_provider_text(exc, cfg)
    if is_quota_error(exc):
        return UpstreamRateLimited(
            f"{cfg.label} is rate limiting or out of quota: {detail}"
        )
    if is_auth_error(exc):
        return LLMNotConfigured(
            f"{cfg.label} rejected the credentials configured in "
            f"{ENV_FILE_NAME} as {cfg.env_var}. Check that the value is a "
            f"current key for {cfg.where_to_get_a_key}. "
            f"(provider said: {detail})"
        )
    return UpstreamFailure(f"The {cfg.label} call failed: {detail}")


def is_model_not_found(exc: Exception) -> bool:
    """True when the provider says the requested model id does not exist.

    Its own state: not quota (do not fall over), not auth (do not blame the
    key). It means our default id has gone stale, which is recoverable by
    re-resolving against the live catalogue and retrying once.
    """
    if isinstance(exc, ChatError):
        return False
    if is_quota_error(exc) or is_auth_error(exc):
        return False
    codes = _error_codes_of(exc)
    if {"model_not_found", "invalid_model", "model_terminated"} & codes:
        return True
    text = _error_text(exc)
    if _status_code_of(exc) in (400, 404) or "not_found" in codes:
        return any(
            phrase in text
            for phrase in (
                "model_not_found",
                "does not exist",
                "not found",
                "no endpoints found",
                "is not a valid model",
                "unknown model",
                "invalid model",
                "no allowed providers",
            )
        )
    return False


# --------------------------------------------------------------------------
# Model discovery
# --------------------------------------------------------------------------
#
# The hardcoded ids are defaults. Free catalogues churn, so before trusting one
# we ask the provider what it actually offers. The default always wins when it
# is on the list; substitution only happens when it is not.


@dataclass
class ModelResolution:
    """Which model a tier will really use this process, and how we know."""

    model: str
    # default | discovered | default_after_discovery_failed
    source: str
    note: str = ""


def _model_entries(client: Any) -> list[dict]:
    """`GET /models`, flattened to plain dicts. Extra fields are preserved."""
    listing = client.models.list()
    entries: list[dict] = []
    for item in getattr(listing, "data", None) or listing:
        if isinstance(item, dict):
            entries.append(item)
            continue
        dump = getattr(item, "model_dump", None)
        if callable(dump):
            try:
                entries.append(dump())
                continue
            except Exception:  # noqa: BLE001 - fall back to attributes
                pass
        entry = {"id": getattr(item, "id", "")}
        extra = getattr(item, "model_extra", None) or getattr(item, "__dict__", None)
        if isinstance(extra, dict):
            entry.update(extra)
        entries.append(entry)
    return entries


def _advertises_tools(entry: dict) -> Optional[bool]:
    """Tri-state: True/False when the catalogue says, None when it is silent.

    OpenRouter publishes `supported_parameters`; most OpenAI-compatible
    `/models` responses say nothing about capabilities at all. `None` must not
    be read as "no" -- it means unknown, so the id stays eligible.
    """
    params = entry.get("supported_parameters")
    if isinstance(params, (list, tuple)):
        return "tools" in params
    return None


def select_model(config: ProviderConfig, entries: Sequence[dict]) -> Optional[str]:
    """Pick a usable id from a live catalogue, or None if nothing qualifies."""
    ids: list[str] = []
    for entry in entries:
        model_id = str(entry.get("id") or "").strip()
        if not model_id:
            continue
        lowered = model_id.lower()
        if any(req.lower() not in lowered for req in config.model_requires):
            continue
        if any(bad.lower() in lowered for bad in config.model_excludes):
            continue
        # Only exclude on an explicit "no"; silence means unknown, not unusable.
        if _advertises_tools(entry) is False:
            continue
        ids.append(model_id)

    if not ids:
        return None
    for preferred in config.model_prefers:
        for model_id in ids:
            if preferred.lower() in model_id.lower():
                return model_id
    # Deterministic rather than "whatever the provider listed first".
    return sorted(ids)[0]


class ModelResolver:
    """Per-process cache of each tier's resolved model id.

    One `GET /models` per tier per process, and only for a tier that is
    actually used. Nothing here can take a tier down: every failure path ends
    in "use the default and say so".
    """

    def __init__(self) -> None:
        self._resolved: dict[str, ModelResolution] = {}

    def resolve(
        self, config: ProviderConfig, client: Any, *, force: bool = False
    ) -> ModelResolution:
        if not force and config.name in self._resolved:
            return self._resolved[config.name]

        try:
            entries = _model_entries(client)
        except Exception as exc:  # noqa: BLE001 - never fatal, never quota
            resolution = ModelResolution(
                model=config.model,
                source="default_after_discovery_failed",
                note=(
                    f"could not list {config.label}'s models "
                    f"({type(exc).__name__}: "
                    f"{redact_provider_text(exc, config)}); using the built-in "
                    f"default {config.model!r}. This is a DISCOVERY failure, "
                    f"not exhausted quota and not a bad key."
                ),
            )
            self._resolved[config.name] = resolution
            return resolution

        available = {str(e.get("id") or "") for e in entries}
        if not force and config.model in available:
            resolution = ModelResolution(model=config.model, source="default")
        else:
            picked = select_model(config, entries)
            if picked is None:
                resolution = ModelResolution(
                    model=config.model,
                    source="default_after_discovery_failed",
                    note=(
                        f"{config.label} lists {len(available)} model(s), none "
                        f"matching this tier's rules; keeping the default "
                        f"{config.model!r}. If it 404s, the error will say so "
                        f"plainly rather than being hidden."
                    ),
                )
            else:
                resolution = ModelResolution(
                    model=picked,
                    source="discovered",
                    note=(
                        f"{config.label} does not offer {config.model!r}; "
                        f"using {picked!r} from its live catalogue instead."
                    )
                    if picked != config.model
                    else "",
                )
                if picked == config.model:
                    resolution.source = "default"
        self._resolved[config.name] = resolution
        return resolution

    def forget(self, config: ProviderConfig) -> None:
        self._resolved.pop(config.name, None)


# One cache for the process. Discovery results do not vary per campaign.
MODEL_RESOLVER = ModelResolver()


# --------------------------------------------------------------------------
# The chain router
# --------------------------------------------------------------------------


# Why a tier did not answer, in words, in one place. Two call sites render this
# -- the exhaustion error and the user-facing fallback banner -- and they used
# to spell it out separately with an if/else chain that fell through to "no key
# configured" for anything it did not recognise. Adding an outcome would have
# silently mislabelled it as a missing key.
OUTCOME_REASONS: dict[str, str] = {
    "quota_exhausted": "out of quota / rate limited",
    "upstream_unavailable": "provider errored (5xx) and was still failing after "
                            "retries",
    "misconfigured": "credentials rejected",
    "skipped_no_key": "no key configured",
}

# The success outcome has no "why it did not answer" reason, by definition, so
# it is named here rather than being a hole in OUTCOME_REASONS.
ANSWERED_OUTCOME = "answered"

# The closed set the contract documents. `ProviderAttempt` validates against
# this, so a NEW outcome cannot reach a response body until someone has written
# down what it means -- the failure is a loud ValueError at construction, not a
# tier quietly rendering as whatever `.get(outcome, outcome)` falls back to.
# A source-scanning test can only see the call sites it recognises; this sees
# all of them.
PROVIDER_OUTCOMES: frozenset = frozenset(OUTCOME_REASONS) | {ANSWERED_OUTCOME}


@dataclass
class ProviderAttempt:
    """One tier's outcome this turn. Goes straight into the response body."""

    provider: str
    label: str
    model: str
    # One of OUTCOME_REASONS' keys, or "answered". Four distinct failure
    # outcomes, because they need four different things from the user: top up /
    # wait, wait for the provider, fix a key, set a key.
    outcome: str
    detail: str = ""
    # default | discovered | default_after_discovery_failed
    model_source: str = "default"
    # How many HTTP attempts this tier got. >1 only when a 5xx was retried.
    attempts: int = 1

    def __post_init__(self) -> None:
        if self.outcome not in PROVIDER_OUTCOMES:
            raise ValueError(
                f"provider outcome {self.outcome!r} is not one of "
                f"{sorted(PROVIDER_OUTCOMES)}. Add it to OUTCOME_REASONS with "
                f"the sentence a user should read, and to OUTCOME_REASONS / "
                f"OUTCOME_ACTION in webui/static/app.js, before emitting it: an "
                f"unlabelled outcome renders as a bare token or, worse, "
                f"inherits another outcome's explanation."
            )

    def to_dict(self) -> dict:
        return {
            "provider": self.provider,
            "label": self.label,
            "model": self.model,
            "outcome": self.outcome,
            "detail": self.detail,
            "model_source": self.model_source,
            "attempts": self.attempts,
        }


class ProviderRouter:
    """Walks the chain in order and hands back whoever answered.

    Once a tier answers, the router stays on it for the rest of the turn --
    re-probing a tier already known to be spent would just burn round-trips.
    Crucially the router only ever retries the *request*; it never re-runs a
    tool. `ChatEngine` owns the messages, and they are carried forward
    untouched across a fallover.
    """

    def __init__(
        self,
        chain: Optional[Sequence[ProviderConfig]] = None,
        clients: Optional[dict] = None,
        *,
        project_root: Optional[Path] = None,
        resolver: Optional[ModelResolver] = None,
        discover_models: bool = True,
        retry_attempts: int = TRANSIENT_RETRY_ATTEMPTS,
        sleep: Optional[Callable[[float], None]] = None,
    ):
        self.chain: list[ProviderConfig] = list(
            PROVIDER_CHAIN if chain is None else chain
        )
        self._clients: dict = dict(clients or {})
        self.project_root = project_root
        self.start_index = 0
        self.active: Optional[ProviderConfig] = None
        self.active_model: str = ""
        self.attempts: list[ProviderAttempt] = []
        # Tiers that rejected `parallel_tool_calls` once; do not re-send it.
        self._no_parallel_param: set[str] = set()
        self._no_response_format: set[str] = set()
        # Model discovery. Off by default in unit tests (a fake client has no
        # catalogue), on for real use.
        self.resolver = resolver if resolver is not None else MODEL_RESOLVER
        self.discover_models = discover_models
        self.model_notes: list[str] = []
        # Kept separate from `model_notes` on purpose. A 503 retry has nothing
        # to do with model discovery, and folding it in labelled it
        # "MODEL DISCOVERY:" to the user -- a wrong explanation for a real
        # event, which is the same class of bug as a silent downgrade.
        self.retry_notes: list[str] = []
        self._resolved_this_turn: dict[str, ModelResolution] = {}
        # 5xx retry policy. `sleep` is injected so tests can assert on the
        # backoff without actually waiting -- a suite that really slept would
        # get slow enough that someone would eventually turn the retry off.
        self.retry_attempts = max(1, int(retry_attempts))
        self._sleep: Callable[[float], None] = (
            sleep if sleep is not None else time.sleep
        )
        # Every backoff waited, in order. Diagnostic, and what the tests read.
        self.slept: list[float] = []

    # -- helpers ---------------------------------------------------------

    def client_for(self, config: ProviderConfig) -> Any:
        client = self._clients.get(config.name)
        if client is None:
            client = build_provider_client(config, self.project_root)
            self._clients[config.name] = client
        return client

    def model_for(self, config: ProviderConfig, *, force: bool = False) -> ModelResolution:
        """Resolve this tier's model id, caching for the whole process."""
        if not self.discover_models:
            return ModelResolution(model=config.model, source="default")
        resolution = self.resolver.resolve(
            config, self.client_for(config), force=force
        )
        if resolution.note and resolution.note not in self.model_notes:
            self.model_notes.append(resolution.note)
        self._resolved_this_turn[config.name] = resolution
        return resolution

    def _record(
        self,
        config: ProviderConfig,
        outcome: str,
        detail: str = "",
        model: Optional[str] = None,
        model_source: str = "",
        attempts: int = 1,
    ) -> None:
        resolution = self._resolved_this_turn.get(config.name)
        self.attempts.append(
            ProviderAttempt(
                provider=config.name,
                label=config.label,
                model=model or (resolution.model if resolution else config.model),
                outcome=outcome,
                # `detail` can contain the provider's own error body, which is
                # untrusted text that may echo an Authorization header. It
                # reaches the caller on the 200 path too, via
                # `provider_chain[].detail`, so it is swept here at the source.
                detail=redact_provider_text(detail, config) if detail else "",
                model_source=model_source
                or (resolution.source if resolution else "default"),
                attempts=attempts,
            )
        )

    def _post(self, config: ProviderConfig, payload: dict) -> Any:
        """One HTTP round-trip, with the optional-param degrade."""
        if config.name in self._no_parallel_param:
            payload.pop("parallel_tool_calls", None)
        if config.name in self._no_response_format:
            payload.pop("response_format", None)
        try:
            return self.client_for(config).chat.completions.create(**payload)
        except ChatError:
            raise
        except Exception as exc:  # noqa: BLE001 - inspected, never swallowed
            if (
                "parallel_tool_calls" in redact(exc)
                and "parallel_tool_calls" in payload
            ):
                # Some deployments reject the parameter outright. Dropping it is
                # safe: execution is serialised in Python regardless.
                self._no_parallel_param.add(config.name)
                payload.pop("parallel_tool_calls", None)
                return self.client_for(config).chat.completions.create(**payload)
            if "response_format" in redact(exc) and "response_format" in payload:
                # Only `extract_brief_fields` ever sends this -- the chat loop
                # never does -- so this branch is inert for every existing
                # call site. json_object mode is confirmed on every Groq model
                # (the acting primary) but was NOT verified across the other
                # three tiers, so a tier that rejects the param outright still
                # gets one retry on the strength of the prompt's own explicit
                # "respond with ONLY a JSON object" instruction, rather than
                # failing outright over one optional parameter.
                self._no_response_format.add(config.name)
                payload.pop("response_format", None)
                return self.client_for(config).chat.completions.create(**payload)
            raise

    def _call_once(self, config: ProviderConfig, kwargs: dict) -> Any:
        """One provider, resolving its model id and retrying a stale one once."""
        resolution = self.model_for(config)
        try:
            return self._post(config, dict(kwargs, model=resolution.model))
        except ChatError:
            raise
        except Exception as exc:  # noqa: BLE001 - inspected, never swallowed
            if not is_model_not_found(exc):
                raise
            # The id we asked for is not offered. That is its own problem --
            # not quota, not a bad key -- and it is recoverable: re-read the
            # live catalogue once, ignoring the stale default, and retry.
            retry = self.model_for(config, force=True)
            if retry.model == resolution.model:
                raise
            self.model_notes.append(
                f"{config.label} rejected {resolution.model!r} as unknown; "
                f"retried once with {retry.model!r} from its live catalogue."
            )
            return self._post(config, dict(kwargs, model=retry.model))

    def _call_with_retries(
        self, config: ProviderConfig, kwargs: dict
    ) -> tuple[Any, int]:
        """`_call_once`, retried with exponential backoff on 5xx only.

        Returns (response, attempts_made) so the attempt count can be reported
        rather than inferred.

        Safe to retry, and this is the reason the retry lives *here* rather than
        around a whole turn: the only thing repeated is the model round-trip.
        No tool has run yet at this point, and tool results already in
        `messages` are carried in as data. A retry can no more re-render a clip
        than a fallover can.

        Quota, auth, 400s and our own errors all leave on the first attempt --
        repeating them just wastes the user's time on a failure that is already
        final.
        """
        last: Exception
        for attempt in range(1, self.retry_attempts + 1):
            try:
                return self._call_once(config, kwargs), attempt
            except ChatError:
                raise
            except Exception as exc:  # noqa: BLE001 - classified, never swallowed
                if not is_transient_server_error(exc):
                    raise
                last = exc
                if attempt >= self.retry_attempts:
                    break
                delay = retry_delay_s(attempt)
                self.retry_notes.append(
                    f"{config.label} returned a transient server error "
                    f"(HTTP {_status_code_of(exc) or '5xx'}) on attempt "
                    f"{attempt} of {self.retry_attempts}; retrying in "
                    f"{delay:g}s. This is the provider being busy, not spent "
                    f"quota and not a bad key."
                )
                self.slept.append(delay)
                self._sleep(delay)
        raise last

    # -- the walk --------------------------------------------------------

    def complete(self, **kwargs: Any) -> tuple[Any, ProviderConfig]:
        """Return (response, the tier that produced it) or raise.

        Falls through on two things only: quota (immediately) and a 5xx that is
        still failing after `retry_attempts` tries. A 401 skips the tier with
        its own outcome and no retry. Anything else -- 400, a schema bug, an
        internal error -- is raised as itself so it cannot hide behind the next
        provider's answer.
        """
        for index in range(self.start_index, len(self.chain)):
            config = self.chain[index]

            if config.name not in self._clients and not provider_key_present(config):
                self._record(
                    config,
                    "skipped_no_key",
                    f"{config.env_var} is not set in {ENV_FILE_NAME}",
                )
                continue

            attempts = 1
            try:
                response, attempts = self._call_with_retries(config, kwargs)
            except ChatError as exc:
                if isinstance(exc, LLMNotConfigured):
                    self._record(config, "misconfigured", str(exc))
                    continue
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                if is_quota_error(exc):
                    self._record(config, "quota_exhausted", str(exc))
                    continue
                if is_transient_server_error(exc):
                    # Retries are already spent by this point. The tier is
                    # genuinely unavailable right now -- which is its own thing,
                    # not exhausted quota and not a rejected key.
                    self._record(
                        config,
                        "upstream_unavailable",
                        f"HTTP {_status_code_of(exc) or '5xx'} on all "
                        f"{self.retry_attempts} attempt(s); the provider is "
                        f"failing or overloaded, which is not a quota or key "
                        f"problem: {exc}",
                        attempts=self.retry_attempts,
                    )
                    continue
                if is_auth_error(exc):
                    self._record(
                        config,
                        "misconfigured",
                        f"credentials rejected (HTTP "
                        f"{_status_code_of(exc) or '401'}); check {config.env_var} "
                        f"in {ENV_FILE_NAME} -- this is a key problem, not spent "
                        f"quota: {exc}",
                    )
                    continue
                # Not quota, not transient, not auth: a real error, and it surfaces.
                raise _classify_upstream(exc, config) from exc

            self._record(config, "answered", attempts=attempts)
            self.active = config
            self.active_model = self.model_for(config).model
            self.start_index = index
            return response, config

        if self.attempts and all(
            a.outcome == "skipped_no_key" for a in self.attempts
        ):
            # Nothing was configured at all. That is a setup problem, not an
            # exhausted chain, and it keeps its own documented status code.
            require_api_key(self.project_root)
        raise ProviderChainExhausted(self.exhaustion_message())

    def exhaustion_message(self) -> str:
        """One explicit error naming every tier and why it did not answer."""
        reasons = dict(
            OUTCOME_REASONS,
            misconfigured="MISCONFIGURED - credentials rejected",
            skipped_no_key="skipped - no key configured",
        )
        lines = []
        seen: set[str] = set()
        for attempt in self.attempts:
            if attempt.outcome == "answered" or attempt.provider in seen:
                continue
            seen.add(attempt.provider)
            why = reasons.get(attempt.outcome, attempt.outcome)
            detail = f" ({attempt.detail})" if attempt.detail else ""
            lines.append(f"  - {attempt.label} [{attempt.model}]: {why}{detail}")
        for config in self.chain:
            if config.name not in seen:
                lines.append(
                    f"  - {config.label} [{config.model}]: not reached"
                )
        return redact(
            f"Every provider in the fallback chain was unavailable, so no model "
            f"could answer this turn. Tiers tried, in order:\n"
            + "\n".join(lines)
            + f"\n  -> Keys live in {ENV_FILE_NAME} (gitignored); "
            f"see {ENV_FILE_NAME}.example for the variable names. No key value "
            f"is included in this message."
        )


class ChatEngine:
    """Runs one user turn against one campaign."""

    def __init__(
        self,
        session: CampaignSession,
        history: ChatHistoryStore,
        client: Any = None,
        *,
        clients: Optional[dict] = None,
        chain: Optional[Sequence[ProviderConfig]] = None,
        model: str = CHAT_MODEL,
        discover_models: Optional[bool] = None,
        max_iterations: int = MAX_TOOL_ITERATIONS,
        max_history_messages: int = MAX_HISTORY_MESSAGES,
        retry_attempts: int = TRANSIENT_RETRY_ATTEMPTS,
        sleep: Optional[Callable[[float], None]] = None,
        on_event: Optional[Callable[[dict], None]] = None,
    ):
        self.session = session
        self.history = history
        self.max_iterations = max_iterations
        self.max_history_messages = max_history_messages
        self.dispatch = build_dispatch(session)
        # Progress listener. Optional and purely observational -- see `_emit`.
        self.on_event = on_event
        # The slow part of a turn happens INSIDE a tool (the ffmpeg pass, then
        # the probe and checks), where this engine cannot see. Handing the
        # session the same emitter lets those narrate themselves onto the one
        # stream, instead of the whole render arriving as a single silent gap.
        session.on_event = self._emit_raw if on_event else None

        resolved: list[ProviderConfig] = list(
            PROVIDER_CHAIN if chain is None else chain
        )
        if model != CHAT_MODEL and resolved:
            # An explicit model override applies to the tier it overrides only.
            resolved[0] = replace(resolved[0], model=model)
        if client is not None and clients is None:
            # A single injected client means a single-tier chain: there is
            # nothing to fall over to, and a caller that handed us one client
            # must not have a second provider silently answer for it.
            resolved = resolved[:1]
            clients = {resolved[0].name: client}

        if discover_models is None:
            # An injected client is a fake or a caller-owned handle; it has no
            # catalogue to discover from. Real clients we build ourselves do.
            discover_models = client is None and clients is None
        self.router = ProviderRouter(
            resolved,
            clients,
            discover_models=discover_models,
            retry_attempts=retry_attempts,
            sleep=sleep,
        )
        # The client currently in use. Tracked so callers (and tests) can see
        # exactly which one answered.
        self._client: Any = client
        self.provider: ProviderConfig = resolved[0] if resolved else PRIMARY_PROVIDER
        self.model = self.provider.model

    @property
    def chain(self) -> list[ProviderConfig]:
        return self.router.chain

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self.router.client_for(self.provider)
        return self._client

    # -- provider call ---------------------------------------------------

    def _complete(self, messages: list[dict]) -> Any:
        """One model round-trip, walking the chain if a tier is out of quota.

        `messages` is the accumulated history, passed through untouched. A
        fallover swaps the *client*, never the conversation -- tool calls that
        already ran stay in `messages` as their recorded results and are never
        re-executed.
        """
        response, config = self.router.complete(
            messages=messages,
            tools=OPENAI_TOOLS,
            # Tool calls are executed strictly in sequence -- two mutating calls
            # in flight would race on clip_state.json and the version archive.
            parallel_tool_calls=False,
        )
        self.provider = config
        # The resolved id, which may differ from the tier's default constant.
        self.model = self.router.active_model or config.model
        self._client = self.router.client_for(config)
        # The chat history records who actually replied, not who we hoped would.
        self.history.model_note = config.model
        return response

    # -- the compliance guardrail ----------------------------------------

    def _compliance_entry(self, clip_id: str, after_tool: str) -> ComplianceEntry:
        """Run the Python guardrail. Always returns an entry, never None.

        Calls the `tools.py` session wrapper so the renderer's own record of
        what it burned in and where the audio came from is threaded through --
        that is what keeps "captions turned off on a text-required brief" a
        FAIL instead of a MANUAL.
        """
        if not clip_id:
            return ComplianceEntry.unverified(
                "",
                after_tool,
                "the edit reported no clip id, so the compliance check could "
                "not be targeted at a clip",
            )
        try:
            result = self.dispatch[COMPLIANCE_TOOL](clip_id=clip_id)
        except Exception as exc:  # noqa: BLE001 - never let this be silence
            return ComplianceEntry.unverified(
                clip_id,
                after_tool,
                f"compliance check raised {type(exc).__name__}: {exc}",
            )

        if not result.ok:
            return ComplianceEntry.unverified(clip_id, after_tool, result.message)
        return ComplianceEntry.from_tool_result(
            result, after_tool=after_tool, fallback_clip_id=clip_id
        )

    @staticmethod
    def _guardrail_notice(entry: ComplianceEntry) -> str:
        prefix = ""
        if not entry.after_tool_ok:
            prefix = (
                "NOTE: the edit that preceded this check reported FAILURE. The "
                "renderer replaces the clip file before its final bookkeeping, "
                "so a failed edit does not guarantee the clip is unchanged. "
                "The verdict below describes the clip as it stands right now. "
            )
        if entry.status == "violations":
            return prefix + (
                "GUARDRAIL (deterministic Python check, already shown to the "
                "user): this clip VIOLATES REQUIRED brief element(s): "
                f"{', '.join(entry.violations)}. Tell the user plainly. Do not "
                "describe the clip as compliant."
            )
        if entry.status == "unverified":
            return prefix + (
                "GUARDRAIL: the compliance check could not complete "
                f"({entry.error}). Compliance is UNKNOWN. Do not state or imply "
                "that this clip meets the brief."
            )
        return prefix + (
            "GUARDRAIL (deterministic Python check, already shown to the user): "
            "no REQUIRED element is verifiably violated. Items marked MANUAL in "
            "the report are still the user's to confirm -- do not call them "
            "passed."
        )

    # -- progress events -------------------------------------------------

    def _emit(self, event: str, **data: Any) -> None:
        """Tell a listener what is happening RIGHT NOW. Best effort, always.

        Purely observational: these events drive a progress display and nothing
        reads them back. Two rules follow from that, and both matter.

        **A listener can never fail a turn.** Anything it raises is swallowed
        here -- a disconnected browser mid-render must not abort an ffmpeg
        render that is already running, and must never cost the user the
        compliance verdict for a clip that is mutated on disk right now.

        **These are not verdicts and must never carry one.** No status, no
        pass/fail, no compliance text. `renderTurnBody` stays the single place
        a verdict is drawn, exactly as it is for the after-the-fact replay. A
        progress line that said "passed" would be a second, unpoliced renderer
        for the one thing this project refuses to render twice.
        """
        self._emit_raw({"event": event, **data})

    def _emit_raw(self, payload: dict) -> None:
        """Forward an already-built event. What `tools.py` hands us."""
        if self.on_event is None:
            return
        try:
            self.on_event(payload)
        except Exception:  # noqa: BLE001 - a broken listener is not a failed turn
            pass

    # -- one tool call ---------------------------------------------------

    def _execute_tool_call(
        self, call: Any, result: ChatTurnResult
    ) -> dict:
        """Run one model-requested tool and build its `role: "tool"` reply."""
        call_id = getattr(call, "id", "") or ""
        name = getattr(getattr(call, "function", None), "name", "") or ""
        raw_args = getattr(getattr(call, "function", None), "arguments", "") or ""

        record = ToolCallRecord(id=call_id, name=name, mutating=name in MUTATING_TOOLS)
        result.tool_calls.append(record)

        # `.function.arguments` is a JSON string. Malformed JSON is reported
        # back to the model as a tool message so it can correct itself, rather
        # than taking the request down.
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError as exc:
            record.error = f"arguments were not valid JSON: {exc}"
            result.warnings.append(f"{name or 'tool'}: {record.error}")
            return self._tool_message(
                call_id,
                {
                    "ok": False,
                    "tool": name,
                    "error": record.error,
                    "hint": "Re-issue the call with a valid JSON arguments object.",
                },
            )

        if not isinstance(args, dict):
            record.error = "arguments must be a JSON object."
            result.warnings.append(f"{name or 'tool'}: {record.error}")
            return self._tool_message(
                call_id, {"ok": False, "tool": name, "error": record.error}
            )
        # Recorded as the model sent it -- the record is evidence, so it shows
        # the real call including any nulls. What the handler receives is the
        # cleaned version.
        record.arguments = args
        args = _drop_null_optionals(name, args)

        handler = self.dispatch.get(name)
        if handler is None:
            record.error = f"unknown tool {name!r}"
            result.warnings.append(record.error)
            return self._tool_message(
                call_id,
                {
                    "ok": False,
                    "tool": name,
                    "error": record.error,
                    "available_tools": sorted(self.dispatch),
                },
            )

        self._emit(
            "tool_start",
            tool=name,
            clip_id=str(args.get("clip_id", "")),
            mutating=record.mutating,
        )

        # Every tool in tools.py is wrapped so it converts exceptions into
        # ToolResult(ok=False). Checking `.ok` is therefore mandatory -- a
        # failure never arrives as an exception.
        tool_result: ToolResult = handler(**args)
        if record.mutating:
            # Counted the instant the handler returns, before anything can go
            # wrong below: from here on the clip file may already have been
            # replaced, so the turn owes the caller a verdict for it. This is
            # what makes `compliance_complete` false rather than absent if the
            # check that follows never appends one.
            result.edits_executed += 1
        record.ok = bool(tool_result.ok)
        record.message = tool_result.message
        record.clip_id = tool_result.clip_id or str(args.get("clip_id", ""))
        record.warnings = list(tool_result.warnings)
        if not tool_result.ok:
            record.error = tool_result.message
        result.warnings.extend(
            f"{name} ({record.clip_id or '-'}): {w}" for w in tool_result.warnings
        )
        # `ok` here is "did the tool run", NOT "did the clip pass" -- those are
        # different questions and only the compliance check answers the second.
        self._emit(
            "tool_done", tool=name, clip_id=record.clip_id, ran=bool(tool_result.ok)
        )
        # No "checking" event here. The guardrail pass that follows narrates
        # itself from inside `verify()` as `recheck`, at the same instant and
        # in more accurate words -- emitting both produced two lines for one
        # thing. One source per line.

        payload = tool_result.to_dict()

        if name == COMPLIANCE_TOOL:
            # The model asked for the check itself. The verdict still has to
            # reach the user through Python, not through the model's summary.
            entry = (
                ComplianceEntry.from_tool_result(
                    tool_result, after_tool=name, fallback_clip_id=record.clip_id
                )
                if tool_result.ok
                else ComplianceEntry.unverified(
                    record.clip_id, name, tool_result.message
                )
            )
            result.compliance.append(entry)
            payload["guardrail_notice"] = self._guardrail_notice(entry)

        elif record.mutating:
            if tool_result.ok and record.clip_id:
                if record.clip_id not in result.clips_changed:
                    result.clips_changed.append(record.clip_id)
            # Non-negotiable: the edit and its verdict travel together, so the
            # model cannot receive one without the other.
            #
            # This runs on a FAILED mutating tool too. `tools.py`'s `apply`
            # swaps the finished render over the live clip file and only then
            # does its state save, README write and quality inspection -- a
            # fault in that tail arrives here as ok=False even though the clip
            # on disk has already changed. ToolResult cannot tell the two
            # apart, so we check instead of assuming, and mark the entry
            # `after_tool_ok=False` rather than pretending the edit landed
            # cleanly. Silence here would read as a pass.
            entry = self._compliance_entry(record.clip_id, after_tool=name)
            entry.after_tool_ok = bool(tool_result.ok)
            result.compliance.append(entry)
            payload["compliance_check"] = entry.to_dict()
            payload["guardrail_notice"] = self._guardrail_notice(entry)

        return self._tool_message(call_id, payload)

    @staticmethod
    def _tool_message(call_id: str, payload: dict) -> dict:
        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(payload, default=str),
        }

    # -- provider surfacing ----------------------------------------------

    def _record_provider(self, result: ChatTurnResult) -> None:
        """Put which tier answered into the response -- and into the reply text.

        A downgrade to a weaker free tier must never be indistinguishable from
        a primary answer: guardrail behaviour in conversation differs by model,
        so the user is told, in the response body and in words.
        """
        answered = [a for a in self.router.attempts if a.outcome == "answered"]
        config = self.provider
        answered_model = self.model
        if answered:
            last = answered[-1]
            config = next(
                (c for c in self.router.chain if c.name == last.provider), config
            )
            answered_model = last.model or config.model
        result.provider = config.name
        result.provider_label = config.label
        result.model = answered_model
        result.provider_chain = list(self.router.attempts)
        # "Primary" means the head of the chain ACTUALLY IN USE, not a module
        # constant. Those differ whenever a tier is parked or a caller supplies
        # its own chain, and comparing against the constant would flag the new
        # first tier as a permanent "fallback" -- turning the one signal that
        # exists to make downgrades visible into noise the user learns to
        # ignore. A parked tier must not make normal operation look degraded.
        primary = self.router.chain[0] if self.router.chain else PRIMARY_PROVIDER
        result.provider_fallback = config.name != primary.name

        # Discovery is its own state. A substituted or un-listable model must
        # never look like exhausted quota, and must never be silent -- the user
        # is entitled to know they are not talking to the documented default.
        #
        # Each prefix labels only the kind of event it actually describes, and
        # the de-dupe compares the FINISHED warning. Comparing the bare note
        # against a list of prefixed warnings never matched, so a note repeated
        # across round-trips was emitted once per round-trip.
        for prefix, notes in (
            ("MODEL DISCOVERY", self.router.model_notes),
            ("PROVIDER RETRY", self.router.retry_notes),
        ):
            for note in notes:
                warning = f"{prefix}: {note}"
                if warning not in result.warnings:
                    result.warnings.append(warning)

        # Misconfigured tiers get their own warning whether or not we fell over
        # -- a wrong key is a thing to fix, not a thing to absorb.
        for attempt in self.router.attempts:
            if attempt.outcome == "misconfigured":
                result.warnings.append(
                    f"PROVIDER MISCONFIGURED: {attempt.label} was skipped "
                    f"because its credentials were rejected. This is a key "
                    f"problem, not exhausted quota -- check the variable named "
                    f"in {ENV_FILE_NAME}. ({attempt.detail})"
                )
            elif attempt.outcome == "upstream_unavailable":
                # Distinct wording on purpose. There is nothing for the user to
                # fix here: no key to correct, no quota to top up. Saying so
                # keeps them from going and looking for one.
                result.warnings.append(
                    f"PROVIDER UNAVAILABLE: {attempt.label} returned a server "
                    f"error on all {attempt.attempts} attempt(s) and was "
                    f"skipped. Nothing is wrong with your key or your quota -- "
                    f"the provider itself is failing or overloaded, and it may "
                    f"work again shortly. ({attempt.detail})"
                )

        if not result.provider_fallback:
            return

        skipped = [
            # OUTCOME_REASONS, not an inline if/else chain: the chain used to
            # end in "no key configured", so a new outcome would have been
            # reported to the user as a missing key it had nothing to do with.
            f"{a.label} ({OUTCOME_REASONS.get(a.outcome, a.outcome)})"
            for a in result.provider_chain
            if a.outcome != "answered"
        ]
        notice = (
            # `answered_model`, NOT config.model: with discovery in play the
            # tier's default constant may not be what actually replied, and a
            # banner that names the wrong model is its own silent downgrade.
            f"[Answered by {config.label} using {answered_model}, NOT the primary "
            f"{primary.label}. Unavailable this turn: "
            f"{'; '.join(skipped) or 'primary provider'}. Different models "
            f"behave differently when asked to break a REQUIRED brief element, "
            f"so weigh this reply accordingly -- the compliance results below "
            f"come from the Python check and are unaffected.]"
        )
        result.warnings.append(notice.strip("[]"))
        result.reply = f"{notice}\n\n{result.reply}" if result.reply else notice

    # -- public entry point ----------------------------------------------

    def run_turn(self, user_message: str, campaign_id: str = "") -> ChatTurnResult:
        if not isinstance(user_message, str) or not user_message.strip():
            raise InvalidRequest("message must be a non-empty string.")

        result = ChatTurnResult(campaign_id=campaign_id, model=self.model)
        if self.history.load_note:
            result.warnings.append(self.history.load_note)
        result.warnings.extend(self.session.notes)

        self.history.messages.append({"role": "user", "content": user_message})
        trimmed, trim_note = trim_history(self.history.messages, self.max_history_messages)
        self.history.messages = trimmed
        if trim_note:
            result.warnings.append(trim_note)

        system = {"role": "system", "content": build_system_prompt(self.session)}

        try:
            for _step in range(self.max_iterations):
                self._emit("thinking", step=_step + 1, model=self.model)
                response = self._complete([system, *self.history.messages])
                _accumulate_usage(result.usage, response)

                choices = getattr(response, "choices", None) or []
                if not choices:
                    raise UpstreamFailure("The model returned no choices.")
                message = choices[0].message

                assistant_dict = _message_to_dict(message)
                self.history.messages.append(assistant_dict)

                calls = getattr(message, "tool_calls", None)
                if not calls:
                    result.reply = assistant_dict.get("content") or ""
                    break

                # Strictly sequential. Concurrency here would race two edits on
                # the same clip_state.json and the same version archive.
                for call in calls:
                    self.history.messages.append(self._execute_tool_call(call, result))
            else:
                result.truncated = True
                result.warnings.append(
                    f"stopped after {self.max_iterations} model round-trips without "
                    f"a final answer. Any tool calls listed above did run and their "
                    f"compliance results are real; the conversation was cut short, "
                    f"not the edits."
                )
                if not result.reply:
                    result.reply = (
                        f"I stopped after {self.max_iterations} steps without "
                        f"finishing. The edits listed did happen and their "
                        f"compliance results below are from the Python check. "
                        f"Tell me what to do next."
                    )
        except Exception as exc:  # noqa: BLE001 - annotated, then re-raised
            # A turn can fail on a LATER round-trip, after an edit has already
            # rendered. Discarding `result` here would throw away a real,
            # Python-produced compliance verdict for a clip that is mutated on
            # disk right now -- the caller would get a bare 502/503 mentioning
            # neither. So the partial turn rides out on the exception.
            #
            # Nothing is swallowed: `exc` is re-raised unchanged at the end.
            # Every step below is guarded, because this is annotation work and
            # a fault in annotation must never mask the fault being annotated.
            partial: Optional[dict] = None
            notice = ""
            try:
                self._record_provider(result)
            except Exception as annotate_exc:  # noqa: BLE001
                notice = (
                    f"(provider attribution failed while reporting this error: "
                    f"{type(annotate_exc).__name__}) "
                )
            try:
                if result.tool_calls:
                    # Swept before it leaves, exactly as on the success path.
                    partial = result.redact_in_place().to_dict()
                    notice += incomplete_turn_notice(result)
            except Exception as annotate_exc:  # noqa: BLE001
                # Say so rather than going quiet: the caller still needs to
                # know a turn got far enough to touch a clip.
                partial = None
                notice += (
                    f"(this turn executed tool calls, but the partial result "
                    f"could not be assembled: {type(annotate_exc).__name__}. "
                    f"Check the campaign's chat_history.json.)"
                )
            if partial is not None or notice:
                try:
                    # ChatError declares these; anything else gets them
                    # dynamically. An exception defining __slots__ has no
                    # __dict__ to attach to -- losing the annotation is far
                    # better than replacing the real fault with AttributeError.
                    exc.partial = partial  # type: ignore[attr-defined]
                    exc.partial_notice = notice.strip()  # type: ignore[attr-defined]
                except AttributeError:
                    pass
            raise
        finally:
            # The chat history is saved even when the provider call blew up
            # mid-turn, so a completed edit is never lost from the record.
            try:
                self.history.save()
            except OSError as exc:
                result.warnings.append(f"could not save {HISTORY_NAME}: {exc}")

        self._record_provider(result)
        # Unconditional, and the last thing that happens: every caller of
        # run_turn -- HTTP, CLI, tests, a dashboard that imports us -- gets a
        # swept result. Hygiene must not depend on the transport layer.
        return result.redact_in_place()


# --------------------------------------------------------------------------
# Per-campaign serialisation
# --------------------------------------------------------------------------
#
# Two turns for the same campaign must not interleave: they would both rewrite
# clip_state.json and both shuffle the .versions archive.

_campaign_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def campaign_lock(campaign_id: str) -> threading.Lock:
    with _locks_guard:
        return _campaign_locks.setdefault(campaign_id, threading.Lock())


def open_session(campaign_dir: Path) -> CampaignSession:
    """Load a campaign, mapping load failures onto the 409 error."""
    try:
        return CampaignSession(Path(campaign_dir))
    except Exception as exc:  # noqa: BLE001 - ToolError and anything it wraps
        raise CampaignNotRunnable(str(exc)) from exc


def run_chat_turn(
    campaign_id: str,
    user_message: str,
    *,
    campaigns_dir: Optional[Path] = None,
    client: Any = None,
    reset_chat_history: bool = False,
    reset: Optional[bool] = None,
    model: Optional[str] = None,
    on_event: Optional[Callable[[dict], None]] = None,
) -> ChatTurnResult:
    """One user turn, end to end. This is what the endpoint calls.

    `reset_chat_history` clears THIS CAMPAIGN'S CONVERSATION (`chat_history.json`)
    before the turn. It does not touch clips, clip_state.json, renders, or the
    speech transcript.

    It was called `reset` and documented as clearing "the transcript", which in
    every other file in this project means the faster-whisper SPEECH transcript
    that drives captions. Nothing in the chat loop has ever been able to delete
    that, but the name invited someone to believe it could -- and the mistake
    runs the dangerous way round, since a user reaching for "clear the chat"
    could reasonably fear they were about to throw away transcription work.

    `reset` is still accepted as a deprecated alias so no caller breaks
    mid-rename. It is not a second switch: passing both with different values is
    rejected rather than silently resolved, because guessing which one the
    caller meant is exactly how a history gets wiped that was not meant to be.
    """
    if reset is not None:
        if reset_chat_history and not reset:
            raise InvalidRequest(
                "'reset' and 'reset_chat_history' were both given with "
                "conflicting values. 'reset' is the deprecated alias of "
                "'reset_chat_history'; send only 'reset_chat_history'."
            )
        reset_chat_history = bool(reset_chat_history or reset)

    # Validated BEFORE the campaign lock and before any work: an unknown key is
    # the caller's mistake, and there is nothing to undo if we reject it here.
    choice = resolve_model_choice(model)

    campaign_dir = resolve_campaign_dir(campaign_id, campaigns_dir)
    with campaign_lock(campaign_id):
        session = open_session(campaign_dir)
        history = ChatHistoryStore.load(session.output_dir)
        if reset_chat_history:
            history.clear()
            history.load_note = None
        if choice is None:
            engine = ChatEngine(session, history, client, on_event=on_event)
        else:
            # The chosen tier leads; the rest of the chain stays behind it, so
            # an explicit pick does not cost the user their fallback.
            engine = ChatEngine(
                session,
                history,
                client,
                chain=chain_for_choice(choice),
                model=choice.model,
                on_event=on_event,
            )
        return engine.run_turn(user_message, campaign_id=campaign_id)


# ==========================================================================
# Intake-time brief extraction
# ==========================================================================
#
# Separate from, and does not touch, the chat loop above. Whop-style clipping
# campaigns typically ship a Google Doc of instructions -- tagging rules, FTC
# disclosure, on-screen text, logo requirements, editing guidelines, what is
# not allowed -- that a user currently has to split by hand across the intake
# form's fields. This turns PASTED TEXT (never a URL -- fetching the doc
# itself would be exactly the auto-sourcing this project's hard boundary
# forbids) into a best-effort pre-fill of that same form. The user still
# reviews and edits every field before the real, completely unchanged
# `new_campaign_submit` validation runs -- this never writes a campaign, a
# brief.md, or a file; it only proposes values for a form a human must submit.
#
# Reuses the SAME provider fallback chain as chat, not a second one -- see
# "one provider chain, not a second hand-maintained copy" elsewhere in this
# file. No tools, no multi-turn loop: one JSON-mode completion.

# Keys the model is allowed to propose. Deliberately excludes `source_files`
# and `campaign_id`: the model has no access to this machine's filesystem and
# must never be trusted to propose a path, let alone a URL that `_validate_sources`
# would then have to catch. Kept out of the schema AND stripped again on the
# way out, so an instruction-ignoring model cannot smuggle either back in.
EXTRACTION_KEYS = (
    "campaign_name", "source_platform", "target_platforms", "payout",
    "duration", "aspect_ratio", "required_audio", "on_screen_text",
    "hashtags", "disclosure", "other_required", "tone", "moment_type", "cta",
    "caption_guidelines",
    "reference_posts", "why_it_worked", "editing_patterns", "candidate_count",
)
_FORBIDDEN_EXTRACTION_KEYS = frozenset({"source_files", "campaign_id"})

_EXTRACTION_MAX_CHARS = 20_000

_EXTRACTION_SYSTEM_PROMPT = """You extract structured campaign-brief fields from a UGC clipping campaign's instructions document, pasted below as plain text. You are filling in a FORM a human will review and edit before anything is created -- you are proposing a best-effort starting point, not making a final decision.

Rules, all absolute:
1. Never invent a value. If the text does not state something, leave that field as an empty string ("" or [] as typed below). A field left empty is correct; a guessed field is not.
2. For on_screen_text, hashtags, and every line of other_required: use the text's OWN wording, verbatim, character for character. These are later checked against the rendered clip exactly as written here -- do not paraphrase, do not summarise, do not correct spelling, do not change capitalisation.
3. duration: use the text's own duration language if stated (e.g. "15-60 seconds", "under 60s", "at least 15s"). Do not convert units or invent a number that was not written.
4. other_required is a JSON array of separate, verbatim requirement lines, one requirement per entry, in the order they appear in the source (this covers logo/on-camera rules, disallowed content, and anything else that does not fit the other fields). Do not merge multiple requirements into one entry, and do not split one requirement across several.
5. hashtags: only tags/mentions the text says are REQUIRED on the post, space separated, exactly as written including the # or @. FTC disclosure sometimes needs to appear as a hashtag AND separately as on-screen text -- if the source text says both, populate both fields, do not pick one.
5a. disclosure: the exact FTC/sponsorship wording the text REQUIRES on the post (e.g. "#ad", "Paid partnership with X"), verbatim. Leave it empty if the text does not state one. NEVER supply a disclosure the text does not contain -- whether one is legally needed is not yours to decide, and a downstream check flags a paying campaign that names none.
5b. caption_guidelines: what the text says about how to write the post's caption/description -- length, style, what to mention. Flexible guidance, not a hard requirement.
6. Never propose a file path, a folder name, or a URL for anything. You have no access to this machine's files.

Respond with ONLY a JSON object, no prose before or after, with exactly these keys and no others, every value a string except other_required which is an array of strings:
{"campaign_name": "", "source_platform": "", "target_platforms": "", "payout": "", "duration": "", "aspect_ratio": "", "required_audio": "", "on_screen_text": "", "hashtags": "", "disclosure": "", "other_required": [], "tone": "", "moment_type": "", "cta": "", "caption_guidelines": "", "reference_posts": "", "why_it_worked": "", "editing_patterns": "", "candidate_count": ""}"""


@dataclass
class BriefExtraction:
    """A pre-fill proposal for the new-campaign form. Never written to disk
    directly -- the caller merges `fields` into the same `values` dict the
    form itself produces, and the existing, unchanged intake validation runs
    exactly as it does for a hand-typed submission."""

    fields: dict[str, str]
    provider_label: str
    provider_fallback: bool
    notice: str = ""


def extract_brief_fields(
    pasted_text: str, *, router: Optional["ProviderRouter"] = None
) -> BriefExtraction:
    """One-shot, tool-free extraction. Raises ChatError subclasses -- the same
    vocabulary `/chat` already uses -- rather than a new error shape."""
    text = (pasted_text or "").strip()
    if not text:
        raise InvalidRequest(
            "Paste the campaign brief's text first -- there is nothing to extract from."
        )
    if len(text) > _EXTRACTION_MAX_CHARS:
        raise InvalidRequest(
            f"That's {len(text):,} characters -- over the {_EXTRACTION_MAX_CHARS:,} "
            "limit. Paste just the requirements section, not the whole document."
        )

    active_router = router if router is not None else ProviderRouter()
    try:
        response, config = active_router.complete(
            messages=[
                {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
            response_format={"type": "json_object"},
            max_tokens=1500,
        )
    except ChatError:
        raise
    except Exception as exc:  # noqa: BLE001 - never let a raw provider error reach the UI
        raise UpstreamFailure(
            f"Could not reach any provider to parse this text: {redact(str(exc))}"
        ) from exc

    raw = ""
    try:
        raw = response.choices[0].message.content or ""
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("response was valid JSON but not an object")
    except (json.JSONDecodeError, ValueError, AttributeError, IndexError) as exc:
        raise UpstreamFailure(
            f"{config.label} did not return a usable structured response "
            f"({type(exc).__name__}). Nothing was pre-filled -- fill the form "
            f"by hand, or try again."
        ) from None

    for bad in _FORBIDDEN_EXTRACTION_KEYS:
        parsed.pop(bad, None)

    fields: dict[str, str] = {}
    for key in EXTRACTION_KEYS:
        value = parsed.get(key, "")
        if key == "other_required" and isinstance(value, list):
            fields[key] = "\n".join(str(v).strip() for v in value if str(v).strip())
        else:
            fields[key] = str(value or "").strip()

    is_primary = config.name == active_router.chain[0].name
    notice = ""
    if not is_primary:
        notice = (
            f"Parsed by a fallback provider ({config.label}), not the primary tier. "
            f"Review the fields below carefully before creating the campaign."
        )

    return BriefExtraction(
        fields=fields,
        provider_label=config.label,
        provider_fallback=not is_primary,
        notice=notice,
    )
