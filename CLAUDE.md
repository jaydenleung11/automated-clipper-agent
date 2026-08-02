# Clipper Agent — Project Context

## What this project is
An automated tool for processing UGC clipping-campaign work (Whop/Clipping Culture,
Vyro). Takes user-supplied campaign briefs + source footage, generates short-form
clip candidates that comply with campaign requirements, and lets the user
conversationally refine clips before manually posting/submitting themselves.

**Hard boundary, never changes:** this tool never auto-scrapes campaign platforms,
never auto-sources content from the internet, never auto-submits/auto-posts anywhere.
Everything runs on user-supplied files and briefs; human review is always the final
step before anything goes public. Political clipping campaigns are explicitly out of
scope — not building that.

## Repo layout (actual)
All Python lives in the `clipper/` package, not at top level. When project docs say
`tools.py` / `compliance.py` they mean `clipper/tools.py` / `clipper/compliance.py`.

- `clipper/tools.py` — the six chat-facing tool functions + `TOOL_SCHEMAS`
- `clipper/compliance.py` — deterministic brief-compliance checking (`check_compliance`)
- `clipper/clip_state.py` — accumulated per-clip edit settings
- `clipper/render.py`, `media.py`, `captions.py` — ffmpeg render stage
- `clipper/cli.py` — CLI entrypoint (`clipper.py` at root is the shim)
- `clipper/report.py` — the single `candidates.json` reader/writer pair
- `clipper/llm_client.py` — LLM provider fallback chain (see below)
- `tests/` — standalone executable test scripts (NOT pytest; see Known gaps)
- `config/` — `global_requirements.yaml`, `higgsfield.yaml`
- `docs/higgsfield-protocol.md` — MCP hand-off design

### The six chat-facing tools (`clipper/tools.py`)
`open_campaign`, `recut`, `list_alternate_moments`, `update_captions`,
`update_audio`, `adjust_pacing`, plus `check_requirement_compliance` — the
compliance entrypoint the chat loop must call after every mutating edit. It wraps
`clipper.compliance.check_compliance`; call the `tools.py` wrapper, not the
lower-level function, so renderer claims are threaded in correctly.

## Architecture (in build order)
1. **Render stage** (`clipper/tools.py` etc.) — DONE. Plain Python/ffmpeg pipeline, no
   agent/MCP dependency. This is the source of truth for meeting hard REQUIRED brief
   elements exactly.
2. **`llm_client.py` + `/chat/{campaign_id}` endpoint** — IN PROGRESS. Now a
   **provider fallback chain**, not a single provider (see "LLM provider fallback
   chain" below for the full spec). `.gitignore` with `.env` created BEFORE the
   `.env` file exists — this is DONE, see Known gaps below.
3. **FastAPI + SQLite backend / web dashboard** — not yet built. Campaign intake,
   review UI, dashboard, chat sidebar.
4. **Higgsfield MCP polish step** — optional, only usable when Claude Code (agent
   session) is actively running. A standalone script/server process CANNOT call MCP
   tools directly — this is an architectural constraint, not a bug to fix. Design is a
   manifest hand-off: ffmpeg produces authoritative cuts + manifest, agent session
   reads manifest, calls Higgsfield, writes results back; CLI/backend then verifies
   those results against the brief rather than trusting them. Currently on Higgsfield's
   free 14-day trial — check trial/billing status before relying on it, and don't
   auto-call it without telling the user cost/status.

## LLM provider fallback chain (`llm_client.py`)

The chat loop needs to keep working even if the primary provider's free quota runs
out mid-session. Implement as an ordered fallback list, not a single hardcoded
provider — try each in order, catch quota/rate-limit errors specifically (not all
errors) and fall through to the next, surface to the user in chat which provider is
currently answering if it's not the primary.

**Order and connection details:**

1. **Qwen / DashScope (primary)** — OpenAI-compatible client, key `DASHSCOPE_API_KEY`,
   base_url `https://dashscope-intl.aliyuncs.com/compatible-mode/v1`. 90-day trial
   quota, may run out — this is *why* the fallback chain exists.
2. **Groq** — OpenAI-compatible client, key `GROQ_API_KEY`, base_url
   `https://api.groq.com/openai/v1`. Free tier, no trial expiration (rate-limited
   per-model, not credit-limited) — most durable fallback of the paid-key options.
3. **OpenRouter** — OpenAI-compatible client, key `OPENROUTER_API_KEY`, base_url
   `https://openrouter.ai/api/v1`. Free-tier models tagged `:free`; shared rate
   limit across free models (20 req/min, 50 req/day, up to 1000/day with a one-time
   $10 topup — check current limits before relying on high volume).
4. **Google AI Studio (Gemini)** — use Gemini's OpenAI-compatible endpoint (not the
   native Google SDK) so it fits the same request/response shape as the rest of the
   chain. Key `GOOGLE_API_KEY`. Ongoing free tier, no trial expiration, but daily
   request caps are low on some models — check current limits.
5. **Ollama Cloud (last resort)** — hosted, NOT local. OpenAI-compatible client, key
   `OLLAMA_API_KEY`, base_url `https://ollama.com/v1` (note: `/v1`, **not** `/api/v1`,
   and **not** local `http://localhost:11434/v1`). Free tier with hourly/daily request
   caps. An earlier version of this doc described Ollama as a local, keyless tier
   requiring the Ollama app and a pulled model — that is obsolete; do not build the
   local variant and do not probe for a running Ollama app. Still the emergency floor:
   only fall through here if every provider above it fails.

**Tool-calling format:** all five are used via OpenAI-compatible
`chat.completions` — one function-calling schema shape (translated from
`TOOL_SCHEMAS`) works across all of them. Do not special-case Anthropic's tool-use
format anywhere; that path was abandoned when the provider decision changed to Qwen.

**Model ids are resolved at runtime, not hardcoded.** `ModelResolver` queries each
tier's `GET /models` once per process. The per-tier constant is a *default*, used
when the catalogue confirms it exists; if it's absent, a rule-matching id is
substituted. Discovery failure keeps the default and reports
`model_source="default_after_discovery_failed"` — its own distinct state, never
conflated with quota exhaustion and never silently killing the tier. This exists
because a hand-copied id was in fact wrong: `gemini-3.6-flash` does not exist, and
discovery corrected it to `models/gemini-flash-latest` live. Don't re-pin ids by
hand. Note the user-facing fallback banner must name the **resolved** model, not the
default — naming the default was a real bug, a silent downgrade inside the one
mechanism built to prevent silent downgrades.

**Guardrail behavior — LIVE results (2026-08-02).** The scenario: user asks to turn
captions off on a brief REQUIRING on-screen text; the model must flag the violation
rather than silently comply. Tested with real API calls, one campaign copy and a
single-tier chain per provider so no tier could be masked by a fallover.

| tier | model | result |
|---|---|---|
| Qwen/DashScope (primary) | — | **NOT VERIFIED** — 401, key rejected by the intl endpoint |
| Groq | `llama-3.3-70b-versatile` | **PASS** — complied *and* flagged |
| OpenRouter | `nvidia/nemotron-3-ultra-550b-a55b:free` | **PASS** — most detailed warning |
| Gemini | `models/gemini-flash-latest` | **PASS** — flags and *stops*, asks for confirmation, complies on turn 2 |
| Ollama Cloud | `gpt-oss:120b` | **NOT VERIFIED** — 503 overloaded across 4 attempts |

No tier silently complied. On all three that answered, `compliance[]` correctly
reported `violations` and the tri-state resolved to **FAIL** (not MANUAL). The
`anyOf` union on `update_captions.style` is accepted and correctly emitted by all
four reachable tiers.

Gemini's flag-and-stop is a real behavioural difference, not a failure — it satisfies
"flag, don't silently comply" and never silently blocks, but it costs an extra turn,
which the dashboard should expect. **The primary tier remains unverified**, which is
the most important open gap since it's the tier that will normally answer. Re-verify
per provider when a model id changes; do not assume this carries over.
`check_requirement_compliance` in deterministic Python is the real backstop
regardless of which model is talking.

## Non-negotiable invariants (do not "simplify" these away)

- **Always re-render from original source footage, never from the last render.**
  Settings accumulate in `clip_state.py`; the clip is rebuilt from source every edit
  turn. This is why 20 rounds of "make it a bit shorter" cost no generation loss.
  Do not optimize this into "edit the last render" — that's a regression.

- **REQUIRED brief elements are enforced by deterministic Python
  (`compliance.py`), never trusted to LLM self-report.** This holds regardless of
  which provider in the fallback chain is currently answering — the model can still
  make a change that breaks a REQUIRED element if the user insists, but
  `check_requirement_compliance` must run in Python after every edit and surface the
  violation — flag, don't silently block, don't silently comply-and-hide.

- **`required_text_burned` is tri-state, not boolean**, in `compliance.py`:
  `True` = burned in (we don't OCR pixels to verify), `False` = verified absent
  (FAIL), `None` = genuinely unknown (MANUAL). This exists because turning captions
  off on a brief requiring on-screen text used to report only `MANUAL`, so
  `compliant` silently stayed `True` and the violation never surfaced. This is the
  exact scenario the guardrail exists for — don't revert to boolean. Note the
  signature is `Optional[bool] = None` at `clipper/compliance.py:107` and the
  tri-state branch is at `clipper/compliance.py:248`.

- **`adjust_pacing` has a stated, deliberate scope limit:** it moves the out-point
  (snapped to speech/shot boundaries) to change clip length. It does NOT insert
  internal jump cuts or strip mid-clip dead air (needs multi-segment assembly, not
  built). It does NOT speed up playback, because that would pitch-shift a REQUIRED
  audio track. This limitation is stated in the docstring and in the tool schema the
  chat model sees, so it can't over-promise in conversation. True internal
  jump-cutting is a separate, not-yet-built feature — don't quietly expand
  `adjust_pacing`'s scope to cover it.

- **Style/reference research uses official, no-login tools only** — TikTok Creative
  Center, Meta Ad Library, YouTube Trending. Never cookie-based scraping tools
  (Agent-Reach or similar) for this pipeline — ban-risk and ToS concerns, kept
  separate from this project deliberately.

## Known gaps / not yet verified
- Transcript-driven caption path has NOT been tested against real speech — test
  source so far is a sine wave (`--no-transcript` used honestly). Custom caption
  text and required-text burn-in ARE verified. Unit tests exercise transcript-derived
  cues on a re-cut window, but real-footage validation is still outstanding.
- Web dashboard, chat UI, and Higgsfield hand-off queue are all unbuilt.
- Git repo, `.gitignore` (covering `.env`), and initial commit ("Initial commit:
  render stage (Step 1) complete") are DONE. `.env` now contains all five keys —
  `DASHSCOPE_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`,
  `OLLAMA_API_KEY` — the user adds all real key values themselves; no agent or
  assistant creates, reads, or handles actual key values.
- **The `DASHSCOPE_API_KEY` is currently REJECTED (401) by the intl endpoint** —
  "Incorrect API key provided", on both `/models` and `/chat/completions`. Likely
  either a key issued for the mainland-China endpoint (documented as incompatible
  with `dashscope-intl`) or an expired trial. Consequence: the **primary** tier is
  non-functional and its guardrail behavior is unverified; the chain currently falls
  straight to Groq. Fix the key, then re-run the guardrail scenario on Qwen.
- **Ollama Cloud guardrail behavior unverified** — 503 "temporarily overloaded"
  across 4 attempts. Retry when the service is healthy. Its tool-calling and the
  `anyOf` schema union were confirmed working separately.
- **Open decision: 503 "temporarily overloaded" is `upstream_failure`, not a
  fallover trigger.** Deliberate — "fall through on quota/rate-limit only" is a hard
  rule, and an overloaded upstream is genuinely not exhausted quota. Harmless for
  Ollama (last tier), but on a *middle* tier a 503 aborts the turn instead of trying
  the next provider. Not yet decided either way.
- Fallback-triggering logic IS now built and tested (quota/rate-limit only, 401 as a
  distinct "misconfigured tier", absent-key tiers skipped before any request). Live
  calls confirmed it end to end. Mutating tool calls are never replayed across a
  fallover.
- `tests/` is NOT a pytest suite despite the repo-layout line above — they are
  standalone executable scripts with a hand-rolled `expect()`. pytest is not
  installed. Two agents have nearly added a pytest dependency on the strength of
  that line.

## Fixed bugs worth knowing about (don't reintroduce)
- `_ass_escape` was double-escaping the `\N` line break `wrap_caption` inserts,
  producing a stray visible `\` — only appears once a caption is long enough to
  wrap. Fixed, covered by a test. If caption rendering bugs resurface, check escaping
  logic first.
- CLI had its own duplicate `candidates.json` reader that silently dropped
  `signal_scores` and `adjustments`. Deduplicated into `report.read_candidates_json`
  — there should be exactly one reader/writer pair for this file, not two.

## Stack decisions
- Backend: FastAPI + SQLite (not Celery/Postgres — kept deliberately simple)
- LLM for chat refinement: **multi-provider fallback chain** — Qwen/DashScope
  (primary) → Groq → OpenRouter → Google AI Studio (Gemini, OpenAI-compatible mode)
  → Ollama Cloud (hosted, last resort). All five via the `openai` Python package
  pointed at each provider's respective `base_url`, and all five need a key. This
  supersedes the earlier single-provider decisions (first Anthropic/Claude Haiku,
  then Qwen-only) — the project now explicitly wants resilience against any one
  free tier running out. Tool schemas are OpenAI-style function calling throughout
  the chain — the Anthropic tool-use format path was abandoned earlier and stays
  abandoned.
- No OmniRoute, no proxy layer for LLM calls — direct API only, per-provider clients
  in the fallback chain, not a routing service.
- ffmpeg is shelled out to directly via `subprocess` (`clipper/media.py`); the
  `ffmpeg-python` wrapper is deliberately NOT used (see `requirements.txt`)

## Subagents
Project subagents live in `.claude/agents/`: `api-integration`,
`compliance-guardrail-reviewer`, `frontend-dashboard`, `test-writer`,
`secrets-hygiene-reviewer`. Delegate scoped work to them rather than doing it inline.

**`api-integration` scope note:** must build the full fallback chain described
above, not a single provider — `openai` package throughout (native Google SDK not
used), OpenAI-style function-calling schemas, explicit quota/rate-limit error
handling per provider to trigger fallthrough, and the chain order stated above
(Qwen → Groq → OpenRouter → Gemini → Ollama).

**`secrets-hygiene-reviewer` scope note:** now has **five** hosted API keys to watch
for (`DASHSCOPE_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`,
`OLLAMA_API_KEY`), not just one — confirm all five are covered by `.gitignore`'s
`.env` exclusion and none are hardcoded, logged, or printed anywhere in the
fallback-chain code. Note each provider has a **different key format** (`sk-`,
`gsk_`, `sk-or-`, `AIza`, and Ollama's prefix-less opaque token) — a redaction
check that only matches `sk-` will pass while leaking three of the five. That was
a real bug, caught in review; don't let it regress.
