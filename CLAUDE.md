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
- `tests/` — pytest suite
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
2. **`llm_client.py` + `/chat/{campaign_id}` endpoint** — IN PROGRESS (next step).
   Claude Haiku (`claude-haiku-4-5`, kept as one swappable constant), key from `.env`.
   Requires `anthropic` + `fastapi` in requirements; `.gitignore` with `.env` created
   BEFORE the `.env` file exists.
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

## Non-negotiable invariants (do not "simplify" these away)

- **Always re-render from original source footage, never from the last render.**
  Settings accumulate in `clip_state.py`; the clip is rebuilt from source every edit
  turn. This is why 20 rounds of "make it a bit shorter" cost no generation loss.
  Do not optimize this into "edit the last render" — that's a regression.

- **REQUIRED brief elements are enforced by deterministic Python
  (`compliance.py`), never trusted to LLM self-report.** The chat AI (Haiku or any
  future provider) can still make a change that breaks a REQUIRED element if the user
  insists, but `check_requirement_compliance` must run in Python after every edit and
  surface the violation — flag, don't silently block, don't silently comply-and-hide.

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
- No `.gitignore` and no `.env` exist yet, and the project is not yet a git repo.
  `.gitignore` must exist and cover `.env` before any `.env` file is created.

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
- LLM for chat refinement: Anthropic API directly, Claude Haiku, one constant in
  `llm_client.py` — not a multi-provider abstraction (cheaper providers like
  DeepSeek/Qwen were considered and explicitly deferred to "maybe later," not built)
- No OmniRoute, no proxy layer for LLM calls — direct API only
- ffmpeg is shelled out to directly via `subprocess` (`clipper/media.py`); the
  `ffmpeg-python` wrapper is deliberately NOT used (see `requirements.txt`)

## Subagents
Project subagents live in `.claude/agents/`: `api-integration`,
`compliance-guardrail-reviewer`, `frontend-dashboard`, `test-writer`,
`secrets-hygiene-reviewer`. Delegate scoped work to them rather than doing it inline.
