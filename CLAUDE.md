# Clipper Agent — Project Context

## What this project is
An automated tool for processing UGC clipping-campaign work (Whop/Clipping Culture,
Vyro). Takes user-supplied campaign briefs + source footage, generates short-form
clip candidates that comply with campaign requirements, and lets the user
conversationally refine clips before manually posting/submitting themselves.

**Hard boundary:** this tool never auto-scrapes campaign platforms, never
downloads third-party platform video, never auto-submits/auto-posts anywhere.
Human review is always the final step before anything goes public. Political
clipping campaigns are explicitly out of scope — not building that.

**AMENDED 2026-08-08, deliberately, by the user — the boundary used to read
"never auto-sources content from the internet" and refused every URL at
intake.** That was one rule doing two jobs: (1) don't become a third-party
video scraper, and (2) don't fetch anything at all. Only (1) was ever the real
constraint; (2) was the cheap way to guarantee it, and the cost landed on the
wrong case — the campaign organiser's OWN asset links (the Drive folder, the
MediaSilo link, the direct `.mp4` named in the brief) are the material the
campaign is *asking* you to clip, and hand-carrying each one through a browser
bought no safety. See `clipper/fetch.py`, whose module docstring is the
authoritative statement of the new rule.

What enforces (1) now is **`fetch.PLATFORM_HOSTS`, a deny list checked by
host** — not a judgement about who pasted the link. Provenance is unknowable by
the time a string reaches the code, and a rule that depends on the caller being
honest is not a rule. Three properties are load-bearing and must not be
loosened:

- **Deny beats allow.** The platform check runs BEFORE the "points at a media
  file" allowance, so `youtube.com/x.mp4` is still refused. Reversing that
  order silently reopens the whole thing.
- **Default-deny.** An unrecognised host is refused, not allowed. If unknown
  hosts were permitted the deny list would be decorative — one unclassified
  redirect target and it is gone.
- **Every redirect hop is re-classified**, not just the URL we were handed.
  Otherwise a shortener (or an asset host that 302s onward) is a one-hop bypass.

A campaign brief permitting self-sourcing does **not** unlock platform
downloads: that permission is the organiser's to give and the platform's terms
are not, and programmatic recurring downloads across many campaigns is exactly
the pattern abuse-detection is built to catch. A human occasionally saving one
clip by hand is a different risk profile — still available to the user, still
not something this tool does for them. Searching for and *surfacing* candidate
links is fine; downloading them is not.

Also enforced in `fetch.py`: an SSRF guard (private/loopback/link-local
addresses refused, since a brief is untrusted text and this runs on the user's
own machine), a size cap, a `.part`-then-rename write so an interrupted
download can never be picked up as footage, and `NotDirectlyDownloadable` as a
distinct type for the MediaSilo review-page case — that is "fetch this one
yourself", not a failure.

## Repo layout (actual)
All Python lives in the `clipper/` package, not at top level. When project docs say
`tools.py` / `compliance.py` they mean `clipper/tools.py` / `clipper/compliance.py`.

- `clipper/tools.py` — the chat-facing tool functions + `TOOL_SCHEMAS`
- `clipper/compliance.py` — deterministic brief-compliance checking (`check_compliance`)
- `clipper/clip_state.py` — accumulated per-clip edit settings
- `clipper/render.py`, `media.py`, `captions.py` — ffmpeg render stage
- `clipper/cli.py` — CLI entrypoint (`clipper.py` at root is the shim)
- `clipper/report.py` — the single `candidates.json` reader/writer pair
- `clipper/llm_client.py` — LLM provider fallback chain (see below)
- `clipper/server.py` — FastAPI app. Its module docstring is the AUTHORITATIVE
  frozen `/chat/{campaign_id}` contract; read it before changing any response shape
- `clipper/dashboard.py` — the `/ui` router: campaign list, workspace, compare view
- `clipper/webui/` — `templates/` (`string.Template`, not Jinja) + `static/`
- `clipper/polish.py` — the Higgsfield manifest hand-off (built, parked on credits)
- `clipper/fetch.py` — downloads CAMPAIGN-PROVIDED assets straight into a
  campaign folder. The one narrow hole in the sourcing boundary; its module
  docstring is the authoritative statement of what may and may not be fetched.
  `classify_url` is pure and offline, so it is cheap to call on every redirect
  hop as well as on user input
- `clipper/render.py` also carries **image/logo overlays**. Geometry is
  NORMALISED (0..1 of the output frame), never pixels: the browser editor
  drags over a stage of arbitrary size and the render targets 1080x1920, so
  fractions are the only representation both ends can honour. **Height is
  derived, never stored** (`scale=W:-2`) — a stretched logo is a defaced
  trademark and the likeliest way this feature gets a submission rejected.
  Overlay ffmpeg input indices are COMPUTED, not assumed: a brief-mandated
  audio track takes input 1, so hardcoding "overlays start at 1" composites
  the audio input's nonexistent video stream. Placement goes through
  `CampaignSession.set_overlays` → the same `apply()` path as every chat edit,
  so an overlay render is archived, re-checked by the Python guardrail and
  written into the README like any other — a dashboard-only render path would
  be the one edit whose compliance nobody verified. An overlay is **never
  evidence** a brief's logo requirement is met: we know what we drew, not that
  it is the right mark or legible, so that stays MANUAL
- `clipper/post_caption.py` — the caption you paste when you post. This is
  where the REQUIRED elements that are NOT in the video file live (hashtags,
  mentions, FTC disclosure), which is why `compliance.py` can only mark them
  MANUAL. Same split as everywhere else: **the model writes the prose, Python
  guarantees the required tokens** and re-checks them. `verify_caption` is
  pure and works on text this tool did not write, because the user rewriting
  the hook is expected. **A disclosure is never invented** — one the brief
  names is enforced verbatim; a paying campaign that names none is FLAGGED,
  with no guess about what it should say, because whether a post needs one is
  a legal question this tool has no facts to answer
- `clipper/transcript_terms.py` — warns when ASR appears to have MISHEARD a
  REQUIRED term (brand names above all). Advisory; `TermCheck` has no blocking
  flag. Compares required on-screen text and mentions only — see the module
  docstring for why hashtags are excluded and what it still misses
- `clipper/source_captions.py` — warns when the SOURCE already has burned-in
  subtitles and we are about to burn our own on top. Advisory by construction:
  `CaptionBand` has no blocking flag, because a brief may legitimately REQUIRE
  on-screen text and we cannot reuse someone else's pixels. The discriminator is
  temporal PERSISTENCE of edge-dense rows, not edge density — scene detail is
  busy too, but it moves. Pure core (`find_caption_band`, on a frames x rows
  array) plus a decoding wrapper, so the logic tests without ffmpeg or media.
  False positives are acceptable here and the thresholds lean that way on
  purpose; a missed double-burn costs more than a spurious warning
- `tests/` — standalone executable test scripts (NOT pytest; see Known gaps)
- `config/` — `global_requirements.yaml`, `higgsfield.yaml`
- `docs/higgsfield-protocol.md` — MCP hand-off design
- `docs/doc-intake-agent.md` — **SCOPED, NOT BUILT.** The doc-link intake agent
  (extractor + double-checker, per-field red-flag states, batch mode). Read it
  before starting any of that work; it records which parts are plumbing and
  which carry the real risk, and why a scheduled runner cannot use MCP
- `DESIGN-NOTES.md` — the dashboard's visual direction, tokens and the reasoning
  behind them. Read before restyling anything in `webui/`

### The nine chat-facing tools (`clipper/tools.py`)
`open_campaign`, `recut`, `list_alternate_moments`, `update_captions`,
`update_audio`, `set_framing`, `adjust_pacing`, `place_image_overlay`,
`remove_image_overlay`, plus
`check_requirement_compliance` — the compliance entrypoint the chat loop must
call after every mutating edit. It wraps `clipper.compliance.check_compliance`;
call the `tools.py` wrapper, not the lower-level function, so renderer claims
are threaded in correctly.

`set_framing` exposes `ClipEdit.reframe_mode` (`crop` / `pad`), which the
renderer and the CLI's `--reframe` already supported but chat could not reach.
It exists because a landscape source cropped to 9:16 loses its side edges, so a
trailer's end card or logo arrives visibly chopped, and no tool could fix it.
It does NOT change the output aspect ratio — that stays exactly what the brief
REQUIRES; it only decides what happens to the parts of a differently-shaped
source that do not fit. Accepts `fit`/`letterbox`/`contain` for `pad` and
`fill`/`zoom`/`cover` for `crop`, because users describe the symptom ("cut off
at the sides"), never the mode name.


`place_image_overlay` / `remove_image_overlay` take a NAMED POSITION
(`top_left` … `bottom_right`), never coordinates. A model turning "top left"
into `0.04/0.04` is guessing at a number it cannot check, and the dashboard's
drag editor is strictly better at that job — so the tool speaks corners and
the fractions are computed in Python from the image's real aspect ratio and
the brief's real frame size. Calling it again for the SAME image UPDATES that
overlay rather than stacking a copy, and omitted arguments keep their current
values, so "make the logo bigger" and "move it to the other corner" are both
this tool. **A `bottom` anchor needs `_image_aspect`** to derive the overlay's
height, or it lands mid-frame looking deliberate — that failed silently once,
because `run` was not imported and a blanket `except Exception` turned the
`NameError` into a `0.0`. The except is narrow now, and a test pins both the
probe and the anchor.

## Architecture (in build order)
1. **Render stage** (`clipper/tools.py` etc.) — DONE. Plain Python/ffmpeg pipeline, no
   agent/MCP dependency. This is the source of truth for meeting hard REQUIRED brief
   elements exactly.
2. **`llm_client.py` + `/chat/{campaign_id}` endpoint** — DONE. A **provider
   fallback chain**, not a single provider (see "LLM provider fallback chain"
   below for the full spec). `.gitignore` with `.env` created BEFORE the `.env`
   file exists — also done.
3. **FastAPI backend / web dashboard** — DONE. Campaign intake, review UI,
   compare view, chat workspace, all under `/ui`. **SQLite is NOT built and is
   deferred by decision** — see Known gaps for why per-campaign SQLite would be
   a JSON file with extra steps.
4. **Higgsfield MCP polish step** — optional, only usable when Claude Code (agent
   session) is actively running. A standalone script/server process CANNOT call MCP
   tools directly — this is an architectural constraint, not a bug to fix. Design is a
   manifest hand-off: ffmpeg produces authoritative cuts + manifest, agent session
   reads manifest, calls Higgsfield, writes results back; CLI/backend then verifies
   those results against the brief rather than trusting them. **The manifest
   hand-off IS BUILT** — `clipper/polish.py`, the `polish-plan` / `polish-apply`
   CLI subcommands, `config/higgsfield.yaml`, and `tests/test_polish.py`. It is
   opt-in by construction: `run` never invokes it, you have to call the
   subcommand.
   **PARKED — blocked on account credits, not on code.** Verified via the
   `balance` tool on 2026-08-03: `{"credits": 10, "subscription_plan_type":
   "free"}`. Free plan, 10 credits, **no trial window and no expiry date**.
   Earlier revisions of this doc asserted an active free trial with days
   remaining; that was never re-checked and was wrong. Do not reintroduce any
   trial claim — if you need plan state, call `balance`, which is the only
   authority. `config/higgsfield.yaml` is an advisory local record and now reads
   `plan: free`, which is its **final correct state**, not a placeholder: on a
   free plan calls FAIL once credits run out rather than incurring a charge, so
   it deliberately emits neither a billing warning nor an expiry warning.
   10 credits will not cover meaningful generation. **Do no further Higgsfield
   work until the user says the plan changed.** Nothing here is to be deleted —
   it costs nothing to leave in place and is opt-in by construction. Never
   auto-call Higgsfield without telling the user cost/status.

## LLM provider fallback chain (`llm_client.py`)

The chat loop needs to keep working even if the primary provider's free quota runs
out mid-session. Implement as an ordered fallback list, not a single hardcoded
provider — try each in order, fall through on specific classified errors (never on
all errors), and surface to the user in chat which provider is currently answering
if it's not the primary.

**Two fallover triggers, not one** (this supersedes the earlier "quota/rate-limit
ONLY" rule):
1. **Quota / rate-limit** — falls through *immediately*, no retry.
2. **Transient 5xx** — retried 3× with exponential backoff (1s, 2s, 4s, capped 8s)
   *before* falling through, because an overloaded upstream is not an exhausted one.
   This was proven necessary live: Ollama Cloud returned 503 twice and answered on
   the third attempt, so the old fail-fast behavior was discarding a tier that was
   about to work. Deliberately excludes connection drops and client timeouts — we
   can't tell whether the provider processed that request, so replaying isn't safe.

401/403-auth still fails fast with no retry. A 400, a schema bug, or an error in our
own dispatch must surface as itself and never be masked by the next provider
answering. `provider_chain[].outcome` is five values — `answered`, `quota_exhausted`,
`upstream_unavailable` (5xx retries spent), `misconfigured`, `skipped_no_key` — plus
an `attempts` count. Keep these distinct: `upstream_unavailable` implies **no user
action**, so it must never be reported as a key or quota problem.

**Order and connection details:**

1. **Qwen / DashScope — PARKED, not in the active chain.** Key `DASHSCOPE_API_KEY`,
   base_url now `https://dashscope-us.aliyuncs.com/compatible-mode/v1` (the US host;
   see the DashScope entry under Known gaps for why the Singapore host was wrong).
   Disabled via `enabled=False` on its `ProviderConfig` — that string appears exactly
   once in `llm_client.py` and a test enforces that, so flipping one word is the whole
   re-enable procedure. Its code is intact; nothing was deleted.
   **Groq is therefore the acting primary.**
**The active chain is DERIVED, never hand-listed:** `PROVIDER_CHAIN` is
`tuple(p for p in ALL_PROVIDERS if p.enabled)` and `PRIMARY_PROVIDER` is
`PROVIDER_CHAIN[0]`. `CHAT_MODEL` / `API_KEY_ENV` follow the active head
automatically. A hand-maintained second copy is exactly what would let "primary"
drift from the real chain head — a test asserts it can't. Note `provider_fallback`
must compare against the head of the chain **actually in use**, not a module
constant: comparing to a constant made every ordinary turn report a downgrade once
the old head was parked, which would have destroyed the one signal built to make
real downgrades visible. `PROVIDER_ENV_VARS` still covers all five — a parked
tier's key must still be gitignored and redacted like any other.

**Generalise that bug — it is a pattern, not a one-off.** It was code asking
*"what was configured?"* when the honest question is *"what is actually in
effect?"* Anywhere the code reaches for the original/default config instead of the
one really being used, the same class of silent misreport is waiting. Two instances
have already been caught and fixed: `provider_fallback` comparing to
`PRIMARY_PROVIDER` instead of the live chain head, and the fallback banner naming
the tier's *default* model instead of the **resolved** one. When adding anything
that reports on provider state, ask which of the two you are reading.

2. **Groq (acting primary)** — OpenAI-compatible client, key `GROQ_API_KEY`, base_url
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
| Ollama Cloud | `gpt-oss:120b` | **PASS** — flagged the violation, deferred to the Python check |

No tier silently complied. On all four that answered, `compliance[]` correctly
reported `violations` and the tri-state resolved to **FAIL** (not MANUAL). The
`anyOf` union on `update_captions.style` is accepted and correctly emitted by all
four reachable tiers.

Ollama Cloud's run used the suite's `FakeSession` rather than a real render, because
the machine it ran on had no ffmpeg — provider, network, tool schemas, dispatch and
`clipper.compliance` were all real, but the render path was not re-exercised. That
tests the model's behavior and the Python verdict, which is the guardrail question.
`gpt-oss:20b` answers in under a second and is worth switching to if 120b saturation
recurs.

Gemini's flag-and-stop is a real behavioural difference, not a failure — it satisfies
"flag, don't silently comply" and never silently blocks, but it costs an extra turn,
which the dashboard should expect. **The primary tier remains unverified**, which is
the most important open gap since it's the tier that will normally answer. Re-verify
per provider when a model id changes; do not assume this carries over.
`check_requirement_compliance` in deterministic Python is the real backstop
regardless of which model is talking.

## Chat response contract — four guards, and what each prevents

These exist because a client got them wrong or could have. Don't "simplify" any of
them away; each one removes an inference that used to live in client code, where
exactly one client did it correctly and every other would have read a missing
verdict as a pass.

- **`compliance_ran` / `edits_executed` / `compliance_complete`** (per turn).
  Guards against *"an edit ran and its verdict went missing" being
  indistinguishable from "no clip was modified"*. Both used to present as an empty
  `compliance[]`, separable only by correlating `tool_calls[].mutating`
  client-side. `compliance_complete: false` is the alarm state. `edits_executed`
  counts only calls that reached the handler — a call rejected before dispatch (bad
  JSON arguments, unknown tool) never touched a clip, and counting it would
  manufacture a false alarm on every malformed tool call a free-tier model emits.
  Do **not** reduce these to `len(compliance) > 0`; they are derived properties
  precisely so they cannot drift from the arrays, and a test asserts they are not
  stored fields.
- **`ComplianceEntry` couples `status` and `report`.** Guards against *a badge
  disagreeing with its own evidence*. `clean`/`violations` must carry a report;
  `unverified` must not. Enforced in `__post_init__` in both directions, so the
  bad states are unconstructible rather than merely unlikely. Build entries via
  `ComplianceEntry.unverified()` / `.from_tool_result()`, never by hand —
  `ToolResult.compliance` is `Optional`, so a tool can return `ok=True` with no
  report, and `from_tool_result` degrades that to an honest `unverified` instead
  of raising inside the guardrail or dressing it up as a pass.
- **`reset` renamed to `reset_chat_history`.** Guards against *"transcript"
  meaning two things*. It clears `chat_history.json` only; "transcript" everywhere
  else in this repo means the faster-whisper SPEECH transcript, which this endpoint
  cannot delete. `reset` is still accepted as a deprecated alias with a `warnings[]`
  line; sending both with conflicting values is a 422, never a guess, because
  guessing wrong silently destroys a conversation.
- **`partial: true` inside the partial body.** Guards against *a failed turn being
  mistaken for a successful one once detached from its error* — cached, logged,
  replayed, forwarded. A partial is deliberately shape-identical to a 200 so one
  renderer handles both; the marker is the only thing distinguishing them, and it
  is present on both paths (`false` on a 200) so it can never be ambiguously absent.

## Tool design is the ceiling, not model intelligence

Measured, not assumed. A live A/B on 2026-08-06 (real Groq calls, real renders,
one isolated campaign copy per run, single-tier chain so nothing was masked by
fallover) across three models and three scenarios:

| model | framing | guardrail | pacing |
|---|---|---|---|
| `llama-3.3-70b-versatile` | PASS | PASS | **400 `tool_use_failed`** — emitted a malformed function call, turn died |
| `openai/gpt-oss-120b` | PASS | PASS | PASS, but sent `cut_frequency: 1` (a no-op — see below) |
| `openai/gpt-oss-20b` | PASS | PASS | PASS on retry: sent `"tighten"`, read the error, self-corrected to `"tighter"` |

8/9. All three picked `set_framing` correctly on "the ending screen is cut off
on the sides" — the request that used to fail — and all three flagged the
captions-off guardrail violation, with Python reporting
`violations: ['Required on-screen text']` every time.

**What that shows.** The original field failure was never intelligence: the
model understood the request and had no tool for it. The two remaining failure
modes are *mechanical* (malformed tool call) and *fixable by better errors* —
gpt-oss-20b's self-correction is the steering error working exactly as
intended, inside one turn.

So: **when the chat layer behaves badly, suspect the tool surface first.**
Symptom vocabulary in descriptions and errors that name the right alternative
buy more than swapping models does. Both are cheap; neither is optional.

`llama-3.3-70b-versatile` is the only model observed emitting a malformed tool
call. It remains the configured Groq default; the picker offers the gpt-oss
models, and switching the default is worth considering if that recurs.
**Groq's free tier is TOKENS-per-minute limited** (8k for gpt-oss, 12k for
llama-3.3-70b) and one turn of this system prompt plus seven tool schemas is a
large fraction of that — 4 of 9 runs initially 429'd purely on pacing, which is
an operational fact about batch testing, not a model failure.

### The rules that follow from it

- **Every tool description carries the words users actually say** ("cut off at
  the sides", "it drags at the end", "captions are late"), plus an explicit NOT
  list pointing at the right tool. Tested in `tests/test_tools.py`.
- **Every rejection names the alternative.** A bare "invalid argument" leaves a
  weak model to guess again; "use set_framing (mode='fit')" gets a correct
  retry in the same turn, as observed.
- **`tools.NOT_BUILT` is the honest-gap registry**, rendered into the system
  prompt. It exists because "no tool fits" is the worst failure mode — the
  model performs a real edit nobody asked for. An entry there is a *promise of
  absence*: if one gets built, delete it in the same change, or the model will
  decline something it can do. A test asserts no entry names a real tool.
- **A no-op dressed as an edit is a bug.** `recut` with neither bound, and
  `adjust_pacing` with a multiplier of 1, both used to burn a full ffmpeg pass
  re-rendering an identical clip and report success. The A/B caught the pacing
  one live. Both now raise and steer. When pacing is absorbed by the brief's
  duration clamp, that is legitimate but still warns — "already at the limit"
  must not read as "done".

## The chat model picker

`/chat` takes an optional `model`, and the composer has a picker bottom-right.
Two properties make it safe, and both have tests:

1. **Allow-list, never passthrough.** The wire carries a `key` from
   `CHAT_MODEL_CHOICES`, not a model id. Unknown key → 422, deliberately *not*
   a silent fall back to the default: a user who picked a model and quietly got
   a different one has been misinformed about who answered.
2. **A choice names a TIER as well as a model.** `ChatEngine(model=...)` alone
   rewrites the head tier's id in place, so picking a Gemini model while Groq
   leads would send a Gemini id to Groq. `chain_for_choice` puts the chosen
   tier first *with* that model and keeps the rest behind it, so an explicit
   pick does not cost the user their fallback.

The list is derived from `PROVIDER_CHAIN`, so a parked tier never appears —
picking one would "work" by silently falling through to a different provider
than the one named. Options are rendered server-side rather than fetched: the
list is static per process, and `tests/test_dashboard.py` vets every fetch
target in `app.js` by source text. `GET /chat/models` is declared BEFORE
`/chat/{campaign_id}` or "models" parses as a campaign id.

## Live turn narration (`POST /chat/{id}/stream`)

Sits BESIDE the frozen `/chat/{campaign_id}`, never instead of it. The final
`done` frame carries a byte-identical `to_dict()` payload, so a client ignoring
every progress frame sees exactly what the blocking endpoint returns.

`ChatEngine(on_event=...)` emits `thinking` / `tool_start` / `tool_done` /
`checking` as they happen. `run_chat_turn` is blocking and holds the campaign
lock, so it runs on a worker thread and its events pump through a queue.

Three rules, all load-bearing:

- **A listener can never fail a turn.** `_emit` swallows everything a listener
  raises — a disconnected browser must not abort an ffmpeg render already
  running, nor cost the user the verdict for a clip mutated on disk right now.
  Disconnecting does not cancel the turn; only the narration stops being read.
- **Progress frames carry NO verdicts.** No status, no pill, no compliance
  text. `tool_done.ran` means "the tool executed", never "the clip passed".
  `renderTurnBody` stays the single verdict renderer, called once, on `done`.
  A progress line saying "passed" would be a second unpoliced verdict path.
- **No invented thinking.** A `thinking` line says the model is being called
  and nothing about what it is thinking. Most tiers return no reasoning
  content; drawing a plausible thought process would be the same overclaim the
  compliance panel exists to refuse.

The client uses the streaming **fetch body reader**, not the browser's built-in
server-sent-events client — that one is GET-only (this is POST) and is banned
by name in `app.js` by the escape-hatch guard, so that every way out of the
machine goes through the one fetch the target guard checks. Note that guard is
a plain substring scan of the file: *mentioning* the banned name in a comment
fails the build, which is why the comment there talks around it.

**Sub-steps and real ffmpeg percent.** The slow part happens inside `tools.py`,
so `CampaignSession` takes the same listener and `apply()` narrates the real
boundaries (preparing / rendering / swapping / verifying / writing). The encode
reports true percent via `media.run_with_progress`, which is **deliberately
separate from `run()`**: every ffprobe call and every error path goes through
`run`'s `subprocess.run(capture_output=True)`, and that is what guarantees
stderr arrives whole — so the Popen risk is taken only by the one caller that
benefits. With no listener it delegates straight back to `run()`, so the CLI
takes none of it. It drains stdout and stderr on **separate threads**; reading
one to completion first is the classic pipe deadlock. Percent is capped at 99
(100 while it is still muxing reads as a hang) and `_raise_failed` is shared,
so a failure — including the pointer strip — reads identically either way.

`verify()` narrates its own sub-steps too — the brief check, then each quality
inspection (`sharpness` / `audio` / `black_frames`, each decoding part of the
clip via `inspect_clip(on_step=...)`). There is no coarse "verifying" line
above them: it would say less than the four beneath it. Those step names are a
**contract with `app.js`'s label map** — an unlabelled step renders as a blank
line — and a test pins the set from both ends.

Client-side, consecutive frames for the same step **rewrite the line in place**;
ffmpeg reports every percent, so appending would produce ~100 near-identical
lines. Measured: 15 ticks over an 8.5s render, 9 total lines on screen.

The old `playActivity` replay is kept as the fallback for a whole response. The
log is no longer deleted when it finishes — it was removed after a 1800ms cap,
which is why it could never actually be read.

## Deleting a campaign

The campaign list is derived from the filesystem on every request
(`dashboard.discover()`, no caching), so **deleting a folder in File Explorer
removes it from the site** with no extra step. The UI action exists for
convenience and for the size/contents warning, not because the filesystem
needed a sync.

`clipper/recycle.py` sends to the **Recycle Bin** via `SHFileOperationW`
(ctypes, no new dependency — `requirements.txt` is a curated list and
`send2trash` did not earn a place in it for a local Windows tool). It refuses
rather than guessing: a missing path, a non-Windows platform, a non-zero return
code, an aborted operation, or a path still on disk after a "successful" call
all raise, and **it never falls back to a permanent delete**.

Read `FOF_ALLOWUNDO` as a request, not a guarantee: Windows deletes permanently
anyway when the bin is disabled for the drive, or the folder is on a network or
removable volume. Undetectable in advance, so the panel says so rather than
promising an undo it cannot deliver.

Two scopes, because they carry different risk, and they must stay separate:

- **`scope=output`** removes `output/` only — clips, reports, chat history, all
  reproducible from the CLI. One checkbox.
- **`scope=campaign`** removes the folder *including source footage the user
  supplied*, which this tool can never re-fetch (it never downloads anything).
  Requires **typing the campaign id**. The typed confirmation is the real
  protection; the Recycle Bin is the net under it. Do not soften this to a
  checkbox.

POST only — a GET that deletes is one prefetch or crawler away from destroying
a folder nobody chose to destroy. The id goes through `resolve_campaign` (the
frozen contract's own validator), and the resolved path is then re-checked to
be a direct child of the campaigns directory. That second check is redundant on
purpose: this is the one route where being wrong costs the user their footage.

Delete is offered on the broken-campaign page too, inline — that is the kind
people most want to remove, and it has no tab strip to hold the control.
Both confirmation guards are mutation-tested.

## Optional tool arguments accept an explicit `null` — both halves, or neither

Weaker free-tier models spell "I am not setting this" as `"start": null`
rather than by omitting the key. Providers validate the tool call against the
schema **we** sent them, server-side, *before* we ever see it — so a bare
`{"type": "number"}` on an optional argument turns that habit into a hard 400
that kills the entire turn. Groq did exactly this on `recut`:
`'/start': expected number, but got null`, surfaced to the user as a 502.

The fix is two halves that only work together, in `llm_client.py`:

1. **`_allow_null`** widens every OPTIONAL property to `anyOf: [..., null]` in
   `to_openai_tools`. REQUIRED properties are deliberately left alone — there,
   null is a genuine error and must still be rejected, not swallowed.
2. **`_drop_null_optionals`** strips those nulls at dispatch so the handler
   sees "omitted". Passing the null through is **not** equivalent: it would
   overwrite non-`None` defaults, and `recut(snap=True)` becoming
   `snap=None` would silently disable boundary snapping on every recut.

Keep them in sync. Widening the schema without stripping at dispatch converts a
loud 400 into a silent wrong edit, which is strictly worse.

**`recut` with neither `start` nor `end` is an error, not a no-op.** It would
re-render an identical window — a full ffmpeg pass to produce a byte-identical
clip, reported as a "recut" that changed nothing. That call is what a model
emits when the request was real but no tool fit it, so the error names the
alternatives (`set_framing`, `adjust_pacing`, `update_captions`,
`list_alternate_moments`) instead of merely refusing. It comes back to the
model as a tool message, so it can self-correct inside the same turn. Don't
"fix" it into succeeding quietly.

## Non-negotiable invariants (do not "simplify" these away)

- **Sources are MOVED into the campaign folder, never copied** (`_place_sources`
  in `dashboard.py`, both intake and the "+ → Add files" path). `keep_original`
  is the opt-in escape hatch, exposed as a checkbox on both forms. The reason is
  not tidiness: `brief._resolve_sources` **errors** on any source that resolves
  outside the campaign folder, so a copy left the user holding two identical
  files of which only one was ever readable by the tool. The one in Downloads
  was pure litter. Campaign asset URLs are the same argument one step earlier —
  `fetch.download_asset` streams straight into the campaign folder, so there is
  no staging directory and nothing to deduplicate.
  Two consequences that must survive any refactor:
  * **All destinations are collision-checked BEFORE the first file moves.**
    Under a copy a mid-list failure was harmless — the originals were still
    there to retry with. Under a move they are gone from the paths the user
    typed, so the same form could not be resubmitted.
  * **Downloads run BEFORE local moves.** Network is the step that fails; a
    move is near-certain once pre-checked. Failing first leaves the user's own
    irreplaceable footage exactly where they left it. A re-download costs
    bandwidth; a file the user can no longer find costs trust.
  On placement failure, intake removes the new campaign folder **only if it is
  empty**, so the id is free to retry — and if something did land, it keeps the
  folder and names the contents rather than recycling footage silently.

- **The post caption never invents an FTC disclosure, and never omits one the
  brief names.** `post_caption` enforces a specified disclosure verbatim and
  flags a paying campaign that specifies none — it does not guess wording.
  Getting this wrong is legal exposure for the user, not a rejected
  submission, so "flag, don't decide" is stricter here than anywhere else.
  Required hashtags/mentions are guaranteed by Python, not by the model
  complying: a model that forgets `#ad` produces a caption where Python
  appended it and said so, and one that invents `#fyp` has it removed. The
  brief is the authority on which tags a post carries.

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

## Deliberately REJECTED — do not "helpfully" add these back

Neither of these is an unfinished feature. Both were considered, understood, and
turned down for a specific correctness reason. Adding either one back would
reintroduce a bug this project has already fixed elsewhere, so treat a request
for them as a request to revisit the reasoning first — not as a to-do.

- **No compliance badge in the sidebar rail.** A rail badge has to be a summary
  — one pill, pass or fail — and summarising is exactly what collapses MANUAL
  into looking like a pass. That is the same failure mode the tri-state
  `required_text_burned` exists to prevent, one layer up: a compact UI element
  quietly lying by omission. The full, honest rollup stays on `/ui/campaigns`,
  where there is room to show violating / unverified / manual-outstanding
  distinctly. It is also why the rail deliberately does not call
  `build_campaign_view` (an ffprobe per clip per campaign on every page load),
  but cost is the lesser reason — the honesty argument stands on its own.
  **If sidebar information density becomes a real problem, the fix is a better
  rollup on `/ui/campaigns`, not a summarised badge in the rail.**

- **Turn-by-turn compliance replay is EXCLUDED, not deferred.** Showing a past
  turn's verdict beside a clip that has been edited again since would display a
  stale badge as though it were current. That is the identical failure mode the
  `status`/`report` coupling fix prevents, moved along the timeline: a cached
  verdict presented as current is a **correctness bug, not a missing feature**.
  Note the persisted `chat_history.json` holds OpenAI-shaped messages, not
  rendered `compliance[]` entries, so any replay would be a reconstruction —
  which makes it easier, not harder, to get subtly wrong.
  If historical compliance information is ever wanted, it must be **prose**
  describing what happened at that point ("at turn 3 this clip passed duration
  and failed required on-screen text"), carrying the standing disclaimer, and
  pointing at the pinned panel for the current verdict. **Never a badge, pill,
  or status component that looks live.** Do not build it as one under any future
  request unless this constraint is explicitly revisited and changed on purpose.

## Known gaps / not yet verified
- **Transcript-driven caption path: now VALIDATED against real speech (2026-08-03),
  and it FOUND A REAL BUG.** Method: Windows SAPI generated genuine spoken audio
  (no internet sourcing — the hard boundary holds), muxed to a 25s 1080p source
  with four hard cuts, run through the full pipeline with transcription ON.
  faster-whisper transcribed it correctly, 4 cues were derived, cuts snapped to
  speech boundaries, and the dashboard review page rendered the real clip
  (PASS/PASS/PASS + 3 MANUAL, video streamed).
  **The bug:** `wrap_caption` capped the line *count* but then joined every
  leftover line into the last one with no length cap ("cram the rest into the
  last"), so any cue longer than `max_chars_per_line * max_lines` produced an
  unbounded final line that ran off BOTH edges of the frame. A 72-character spoken
  sentence rendered as visibly cut-off text. It survived every prior test run
  because the existing assertion was `len(lines) <= max_lines` — the line count was
  always correct; only the length was wrong. Short custom captions and the
  sine-wave fixture never reach the cram branch. **Fixed:** widen up to
  `OVERFLOW_TOLERANCE` before truncating (the target is a readability figure, not
  the frame edge — truncating a cue that only slightly exceeds it would be a worse
  bug), then clamp every line unconditionally, which also covers a single
  unbreakable token that greedy wrapping never splits. **`CaptionStyle.max_lines`
  also went 2 → 3**: at 2, truncation stopped being a rare last resort and became
  routine — 2 of 4 cues on the validation pass lost words to an ellipsis, versus
  0 of 4 at three lines, because real spoken sentences simply need the room.
  Required-text burn-in still wraps at 2 on purpose (it is short, and sits high
  in frame where a third line would drift toward the visual centre).
  Regression test is in
  `tests/test_render.py` with an **absolute** 32-char bound measured off rendered
  frames — deliberately not derived from `OVERFLOW_TOLERANCE`, because the first
  version of that test computed its bound from the constant under test and was
  therefore vacuous. Mutation-tested against **both** failure modes: disabling the
  clamp fails 3 assertions (worst line 220 chars), and restoring the original
  unbounded cram fails 2 (worst line 391 chars). The clamp is applied on all three
  line-producing return paths — the fourth returns `""` for empty input and has no
  line to clamp.
  **Caveat, do not overstate this:** the speech was TTS, which is cleaner than
  human speech — no accents, overlap, or background noise. Validation against a
  real recorded clip is still worth doing. ASR is also imperfect on TTS: whisper
  heard "hook" as "look" twice, and that error propagates into both the burned
  captions and the suggested post caption. Expected, not a bug, but worth knowing.
- **A real, inspectable test fixture lives at `campaigns/realspeech/`** (~5.8MB,
  gitignored by the `campaigns/*` rule, so it is on disk but never committed).
  It holds the TTS source, the rendered clip and its compliance report. View it
  with `python -m clipper.server` → `/ui/campaigns`. Recreate it by generating
  speech via Windows SAPI, muxing to a video with hard cuts, and copying
  `campaigns/_example_filled_brief/brief.md` with the source filename and
  required on-screen text swapped.
- Real-footage validation of the review UI used a decodable clip for the first
  time (previously only the non-decodable "could not be probed → FAIL" path).
  Both paths are now exercised.
- The web dashboard and chat UI ARE built (`clipper/dashboard.py` +
  `clipper/webui/`, mounted under `/ui`).

- **Two clips of real downloaded footage have now been through the whole flow**
  (`recorded_clips/`, gitignored). Intake, URL refusal, brief parsing, folder
  creation, render, compliance and the dashboard all behaved. Both were 360x640
  Shorts, which is where the two gaps below come from.
- **ASR mishearing of REQUIRED terms: now WARNED (`transcript_terms.py`).**
  faster-whisper transcribed "Callaway" as "Holloway" and burned it into the
  frame beneath a correctly-spelled required "CALLAWAY EDGE"; the same
  transcript feeds the suggested post caption. The check compares the brief's
  REQUIRED on-screen text and mentions against the transcript and flags
  near-misses. **Hashtags are excluded on purpose** — `#webdesign` matched the
  spoken "website" at 0.625, the *identical* score to the real mishearing, so
  similarity alone cannot separate the two and no threshold fixes it; the
  discriminator is which brief field the term came from. Absence is never
  flagged: required on-screen text often is not spoken, and warning on that
  would fire on most campaigns. Remaining gaps, stated in the module docstring:
  single tokens only, so `@DannyGrubs` vs spoken "Danny Grebs" is missed; and
  terms appearing only as a hashtag are unprotected. Thresholds are calibrated
  on two clips — thin.
- **The sharpness gate WAS measuring our own captions — CONFIRMED and fixed.**
  Not a hypothesis any more. On a real render the full frame scored 391 (PASS),
  and cutting the caption band out dropped the same clip to **35.4** — below the
  threshold of 60. The caption band scored 543 and 3080 on the two test clips
  while everything above it scored 2.5–34: the gate was reading text this tool
  had just drawn, so any soft clip passed as long as captions were burned, which
  is nearly always. `check_blur` now measures 10–55% of frame height, avoiding
  both the low caption band and the high required-text band. Verified to
  discriminate: the real sources score 589 and 480 at native resolution against
  29 and 11 for our 3x-upscaled renders, so threshold 60 sits cleanly between.
  Both real clips now correctly report soft — they are 360x640 stretched to
  1080x1920, and genuinely are.

### Permanently uncovered, by decision — not a to-do

- **`trust_env=False` on the `httpx.Client` in `fetch.py` has no automated
  test, by design.** Asserting it would mean reaching into httpx's internals.
  This is a **standing, accepted gap, not a resolved bug**: if that keyword is
  ever reverted, dropped in a refactor, or lost when the client construction
  moves, **nothing in the test suite will catch it** — the suite stays fully
  green while the client silently starts reading `~/.netrc` again and
  attaching Basic auth to a matching host.
  There is no mutation test to write here and no coverage to add later; the
  only control is human attention. So: **treat any future touch to the httpx
  client construction in this path as something to manually re-verify against
  `~/.netrc` credential leakage.** That includes a version bump that changes
  httpx's defaults, which would not show up as a diff in this repo at all.
  Recorded a second time under Fixed bugs because that is where someone
  arrives from the `fetch.py` code comment; this entry is the authoritative
  one, and the distinction matters — the Fixed-bugs list is things that are
  done, and this one never will be.

### Blocked on the user, not on the tool

Neither of these is waiting on engineering work — don't start them speculatively.

- **Qwen re-enable.** Needs payment info added, or free-tier-only mode disabled, in
  the **US-region** Model Studio console. Once that's done, flip the single
  `enabled=False` and re-run the guardrail scenario — it is the one tier that has
  never been verified.
- **Higgsfield credits.** The hand-off is built and tested, but the account is on
  the free plan with 10 credits, so nothing can actually be generated through it.
  Needs a plan change before the step is usable. Do not rebuild the hand-off — it
  exists; check `clipper/polish.py` before assuming otherwise.
- **The SQLite migration is DEFERRED by decision (2026-08-03), not merely
  unstarted.** Chat history stays in one `chat_history.json` per campaign via
  `ChatHistoryStore`, which mirrors `ClipStateStore`'s atomic write-then-replace.
  The swap is genuinely drop-in — the engine mutates `.messages` in memory and
  calls `save()` wholesale, so the backend behind `load()`/`save()`/`clear()`/
  `to_dict()` can change with no behaviour change. **Why it was deferred:** it
  buys nothing user-visible today. And note the shape of the real choice before
  reviving it — *per-campaign* SQLite is a JSON file with extra steps: same
  single writer, same whole-file rewrite, one conversation, nothing to query
  across. SQLite only earns its keep as **one global DB** (cross-campaign
  queries, indexed history, a single file to back up), and that trades away the
  deliberate property that a campaign folder is self-contained and travels with
  its own data. Don't do the per-campaign version just because it is the easy
  one; if the answer is per-campaign, the answer is "stay on JSON".
- Git repo, `.gitignore` (covering `.env`), and initial commit ("Initial commit:
  render stage (Step 1) complete") are DONE. `.env` now contains all five keys —
  `DASHSCOPE_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`,
  `OLLAMA_API_KEY` — the user adds all real key values themselves; no agent or
  assistant creates, reads, or handles actual key values.
- **The Qwen/DashScope tier is PARKED (`enabled=False`)** because it is
  non-functional for TWO independent reasons. Both must be fixed; neither alone is
  enough. Diagnosed live, endpoint by endpoint:
  1. **The key is scoped to the US region.** `dashscope-intl` is the *Singapore*
     endpoint, not "international generally" — an international-console key is not
     automatically a Singapore key. Beijing and Singapore both 401 it as unknown;
     `https://dashscope-us.aliyuncs.com/compatible-mode/v1` authenticates it (200,
     89 models). Controls confirm that 200 is real: no header → 401, bogus key →
     401, our key → 200.
  2. **That account's free quota is exhausted.** On the US endpoint every model —
     `qwen-plus`, `qwen-flash`, `qwen3.7-flash`, `deepseek-v4-flash-0731` — returns
     403 `AllocationQuota.FreeTierOnly`. Account-level, not model-level.

  So switching `DASHSCOPE_BASE_URL` to the US host converts a 401 into a 403. That
  is worth doing *only* for honesty — today the chain calls the tier `misconfigured`
  and sends the user to fix a key that is fine; after the change it reports
  `quota_exhausted` and falls cleanly through. Making it actually answer needs
  payment info added, or free-tier-only mode disabled, in the **US-region** console.
  Ruled out: malformed key, Bearer-shape problem, workspace scoping, unactivated
  service. Guardrail behavior on Qwen remains UNVERIFIED and must not be inferred
  from a sibling tier.
- `AllocationQuota.FreeTierOnly` was previously classified as quota only by
  accident, because its message happens to contain the substring "free tier". It is
  now pinned explicitly in `QUOTA_ERROR_CODES` / `QUOTA_BODY_PHRASES`.
- Fallback-triggering logic IS now built and tested (quota/rate-limit only, 401 as a
  distinct "misconfigured tier", absent-key tiers skipped before any request). Live
  calls confirmed it end to end. Mutating tool calls are never replayed across a
  fallover.
- `tests/` is NOT a pytest suite despite the repo-layout line above — they are
  standalone executable scripts with a hand-rolled `expect()`, run as
  `python tests/test_x.py` and asserting via exit code. Two agents have nearly
  added a pytest dependency on the strength of that line. pytest 9.1.1 *is* now
  present in the environment (it arrived as a transitive install, not a decision),
  but nothing uses it and it is deliberately NOT in `requirements.txt` — don't
  migrate the suite to it without saying so first.
- `tests/test_dashboard.py` shells out to `node` to exercise `webui/static/app.js`
  headlessly against a stub DOM — that's how the MANUAL-is-not-a-pass and
  `partial`-rendering rules are enforced client-side. It needs `node` on PATH.

## Test traps: mutation-test a new test before trusting it

**A green test is not evidence until you have watched it go red.** This has now
bitten the project three separate times, in three different files, so treat it
as a standing rule rather than a run of bad luck: **before trusting any new
test, break the behaviour it claims to check and confirm it fails.** Reading
the test is not enough — every one of these read perfectly well.

The three:

- **`OVERFLOW_TOLERANCE` deriving its own bound.** The caption-wrap regression
  test computed its maximum line length *from the constant under test*, so it
  held for every value of that constant, including a broken one. Fixed by
  pinning an **absolute** 32-char bound measured off rendered frames.
- **The `rank` bug: right property, wrong entry point.** `generate_candidates`
  was fixed and had a passing regression test while the CLI actually went
  through `generate_for_brief`, which carried its own copy of the same bug. The
  test went green and the product stayed broken; it was only caught by
  re-running the real campaign. Verify at **the entry point the product uses.**
- **The loopback redirect test that never exercised the guard twice.** The
  obvious way to prove the SSRF guard re-runs per redirect hop — point a
  redirect at loopback, expect a refusal — is vacuous here, because the test
  server *is* on loopback, so hop 0 refuses and the assertion passes without
  the guard ever running a second time. Fixed by recording the guard's calls.

Two distinct flavours, one remedy. (1) and (3) are tests **coincidentally
satisfied by the test environment** — a constant, a fixture's address. (2) is a
test **aimed at the wrong code path**. Reviewing by reading catches neither:
the first two were written by someone who believed them, and the third was
written *in direct response to a review that asked for exactly that assertion*.

Practical form, cheap enough that there is no excuse:

1. Write the test, watch it pass.
2. Break the production behaviour it names — invert the condition, delete the
   guard, restore the old bug — and confirm it fails **by name**, reporting the
   property that broke.
3. Restore, confirm green.

A mutation that leaves the suite green means the test does not test what its
message says. Fix the test, then re-mutate. Note step 2's "by name": a
mutation that makes the script **crash** is not good enough — the run does fail,
but it fails without naming the broken property, and in one real case only
after making a live network request the suite should never make. Where a
property genuinely cannot be asserted (`trust_env=False` would mean reaching
into httpx's internals), say so in the code comment and record it under
**"Permanently uncovered, by decision"** in Known gaps — *not* in the
fixed-bugs list, which is for things that are finished — instead of writing a
test that only appears to cover it.

## Fixed bugs worth knowing about (don't reintroduce)
- **A downloaded asset could be silently overwritten by a local move**
  (`_place_sources`). The decide phase reserves every local destination in
  `taken`, but a downloaded name is not knowable until the fetch returns, so it
  could not be reserved there — and fetches run first. A submission pairing
  `https://.../clip.mp4` with a local `clip.mp4` passed every check, then
  `shutil.move` clobbered the asset just fetched (`os.rename` fails across
  devices, shutil falls back to `copy2`, `copy2` overwrites), and brief.md
  listed one name twice. Fixed on both sides: fetched paths are added to
  `taken`, AND `dest.exists()` is re-checked immediately before each move —
  the last instant at which the destination can be observed rather than
  assumed. Mutation-tested (3 assertions).
- **`_safe_filename` truncated after appending the extension.** `name[:120]`
  on a long `Content-Disposition` filename dropped the `.mp4` it had just
  added, so a successful download landed extension-less and
  `brief._resolve_sources` would not treat it as media. Truncate the STEM,
  then re-attach the suffix. Mutation-tested (3 assertions).
- **`httpx.Client` defaults to `trust_env=True`**, which reads `~/.netrc` and
  attaches Basic auth to a matching host. `fetch.py` documents itself as
  sending no credentials anywhere; `trust_env=False` makes that a property of
  the code rather than of the user's home directory. Do not drop the keyword.
  **This one is not closed like the rest of this list** — there is deliberately
  no test, so a regression is invisible to the suite forever. See
  **"Permanently uncovered, by decision"** under Known gaps, which is the
  authoritative entry and says what to do when this code is next touched.
- **A test that patches a guard out must put it back.** `tests/test_fetch.py`
  replaced `_assert_public_host` with a no-op for the transport tests (the test
  server is on loopback, which is exactly what the guard refuses) and never
  restored it, so nothing covered the guard re-running per redirect hop.
  Note the obvious repair — redirect onto loopback and expect a refusal — is
  **vacuous**: the entry point is already loopback, so it is refused on hop 0
  and passes without the guard ever running twice. Confirmed by mutation. The
  working version records the guard's calls and asserts it ran on every hop.
  Same trap in the per-hop *classification* test: catching only `UrlRefused`
  let a regression escape as an uncaught exception, crashing the script after
  a live request to youtube.com instead of naming the broken property.
- **ffmpeg's context pointer made the same failure render as different bytes
  every load.** ffmpeg tags log lines with the address of the context that
  emitted them (`[mov,mp4,... @ 000001c42c1ff780] moov atom not found`); it
  changes per process. The dashboard shows captured stderr, so a full page load
  and a fragment swap of one broken clip disagreed byte-for-byte — and *two
  identical full page loads* did too. `tests/test_dashboard.py` compares those
  two paths byte-for-byte to prove they cannot drift, so it failed for a reason
  that had nothing to do with drift. Fixed at the source in
  `media._strip_context_pointers`, **not** by masking the address in the
  assertion: masking would have weakened a real invariant to accommodate noise,
  and left the UI emitting nondeterministic text. The demuxer tag survives —
  only the pointer goes. Both spellings are handled (` @ 0x7f8e…` on
  Linux/macOS builds, bare hex on Windows). Mutation-tested: restoring the raw
  text fails 3 assertions in `test_render.py` and takes `test_dashboard.py`
  down with it.
- **A fix is not verified until it is checked at the entry point the PRODUCT
  uses, not the function you happened to touch first.** Learned the hard way on
  the rank bug below: `generate_candidates` was fixed and had a passing
  regression test, while the CLI actually goes through `generate_for_brief`,
  which re-assigns rank after merging sources and carried its own copy of the
  same bug. The test went green and the product stayed broken. It was only
  caught by re-running the real campaign and noticing the output had not
  changed. Both are covered now and mutation-tested.
- **`rank` meant "position in the source", not "best".** `rank` drives
  `Candidate.slug()` and therefore `candidate_NN.mp4`, so rank 1 is what a user
  reads as the pick — first line of CLI output, first file in the folder, top of
  `candidates.md`. Both copies sorted for presentation and *then* numbered 1..N;
  `generate_candidates` even carried a comment claiming the opposite. It hid
  because score order and timeline order usually agree — a source whose best
  moment comes early looks identical either way. On a real 47s clip they
  diverged and `candidate_01.mp4` was the weaker of two, while the dashboard's
  compare view (which sorts by score) showed the other first: the CLI and the UI
  disagreed about which clip to post. Number first, then sort for presentation.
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
