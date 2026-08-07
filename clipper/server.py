"""Local HTTP surface for the chat refinement loop.

Localhost only, no auth, no streaming. Step 2 deliberately ships the smallest
thing the dashboard can be built against; Step 3 adds SQLite, campaign intake,
and the review UI behind the same contract.

Run it with:

    python -m clipper.server            # binds 127.0.0.1:8756

===========================================================================
FROZEN CONTRACT -- POST /chat/{campaign_id}
===========================================================================

`campaign_id` is a single folder name directly under `campaigns/`. It is
validated strictly: letters, digits, dot, dash, underscore, starting with a
letter or digit, max 64 chars. Path separators, `..`, and leading `.` or `_`
are rejected, and the resolved path must sit directly inside the campaigns
directory. Anything else is 422 before any file is touched.

Request body (JSON)
-------------------
    {
      "message": "make candidate_01 a bit tighter",   # required, non-empty
      "reset_chat_history": false,                     # optional, default false
      "model": "groq:openai/gpt-oss-120b"              # optional, default ""
    }

`model` picks which tier and model answer this turn. It is a KEY from
`GET /chat/models`, never a raw model id: the endpoint validates it against an
allow-list, so no caller-supplied string reaches a provider. An unknown key is
a 422 rather than a silent fall back to the default -- a user who chose a model
and got a different one without being told has been misinformed about who
answered. Omit it (or send "") to use the configured chain unchanged.

The chosen tier leads the chain and the remaining tiers stay behind it, so
picking a model keeps the fallback. `provider`/`provider_fallback` still
describe who ACTUALLY answered, compared against the head of the chain in use.

    GET /chat/models -> {"models": [{"key", "provider", "model", "label",
    "note"}], "default": ""} -- the allow-list the picker renders, derived from
    the active provider chain, so a parked tier never appears.

`reset_chat_history: true` clears THIS CAMPAIGN'S CONVERSATION -- the
`chat_history.json` written by `ChatHistoryStore` -- before the turn runs. It
does not touch clips, renders, `clip_state.json`, or the cached faster-whisper
SPEECH transcript. Nothing in this endpoint can delete a speech transcript.

    DEPRECATED: this field was called `reset`, and was documented as clearing
    "this campaign's transcript" -- and "transcript" means the faster-whisper
    speech transcript everywhere else in this codebase. `reset` is still
    accepted as an alias so no client breaks mid-rename, and a turn that uses
    it comes back with a deprecation line in `warnings[]`. Sending both with
    conflicting values is a 422 rather than a guess: resolving that guess wrong
    silently destroys a conversation.

Success response -- 200 (JSON)
------------------------------
    {
      "campaign_id":   "acme-launch",
      "reply":         "...the model's prose...",
      "tool_calls": [
        {
          "id":        "call_abc123",
          "name":      "adjust_pacing",
          "arguments": {"clip_id": "candidate_01", "cut_frequency": "tighter"},
          "ok":        true,
          "message":   "Adjusted candidate_01 pacing ...",
          "clip_id":   "candidate_01",
          "mutating":  true,
          "error":     null,
          "warnings":  ["..."]
        }
      ],
      "compliance": [
        {
          "clip_id":    "candidate_01",
          "status":     "clean" | "violations" | "unverified",
          "after_tool": "adjust_pacing",
          "violations": ["Required on-screen text"],
          "report":     { ...verbatim ComplianceReport.to_dict()... },
          "error":      null,
          "after_tool_ok": true
        }
      ],
      "clips_changed": ["candidate_01"],
      "warnings":      ["..."],
      "usage":   {"prompt_tokens": 0, "completion_tokens": 0,
                  "total_tokens": 0, "requests": 1},
      "truncated": false,
      "model":     "qwen-plus",

      # --- added with the provider fallback chain; nothing above changed ---
      "provider":          "qwen",
      "provider_label":    "Qwen / DashScope",
      "provider_fallback": false,
      "provider_chain": [
        {
          "provider": "qwen",
          "label":    "Qwen / DashScope",
          "model":    "qwen-plus",
          "outcome":  "answered" | "quota_exhausted" | "upstream_unavailable"
                     | "misconfigured" | "skipped_no_key",
          "detail":   "",
          "attempts": 1
        }
      ],

      # --- added after the dashboard build; nothing above changed ----------
      "compliance_ran":      false,
      "edits_executed":      0,
      "compliance_complete": true,
      "partial":             false
    }

Notes the dashboard must rely on:

* `compliance[]` is produced by deterministic Python (`compliance.py`, reached
  through the `tools.py` wrapper), never parsed out of `reply`. Render it
  yourself; do not let the model's prose stand in for it.
* `status` is a closed set: exactly `clean`, `violations`, or `unverified`.
  `unverified` means the check could not run -- treat it as "unknown", never
  as a pass.
* `report` and `status` are formally coupled and the coupling is enforced when
  the entry is constructed, so these two are not merely unlikely, they cannot
  be built: `clean`/`violations` ALWAYS carries a `report`; `unverified` NEVER
  does (it carries `error` instead). A badge and its detail block therefore
  cannot disagree. Render `report == null` as "unverified", not as "empty".
* Do NOT infer "was the guardrail run?" by correlating `compliance[]` against
  `tool_calls[].mutating` -- the response answers it directly:
    - `compliance_ran`      the Python check produced at least one verdict.
    - `edits_executed`      mutating tool calls that actually executed. Calls
                            rejected before dispatch (bad JSON arguments,
                            unknown tool) never touched a clip and are not
                            counted.
    - `compliance_complete` false means an edit ran and its verdict is MISSING.
                            That is an alarm state; show it loudly. An empty
                            `compliance[]` with `edits_executed: 0` is the
                            ordinary "no clip was modified" case and is clean.
* Entries are chronological. If one clip is edited twice in a turn it appears
  twice; the **last** entry for a clip is its current state.
* `violations` being non-empty is a flag, not a block. The edit happened and
  was not rolled back. That is intentional.
* `after_tool_ok: false` means the tool this verdict followed reported
  FAILURE. The verdict is still real -- the renderer swaps the clip file
  before its final bookkeeping, so a failed edit does NOT guarantee the clip
  is unchanged, and we check rather than assume. Show it as "edit failed;
  clip currently reads as X".
* `report.results[]` carries per-element `status` of `PASS` / `FAIL` /
  `MANUAL`. `MANUAL` is not a pass -- show it unticked.
* `truncated: true` means the model hit the round-trip cap. Tool calls listed
  still really ran.
* `provider_fallback: true` means a NON-PRIMARY tier answered, because the
  ones above it were out of quota, misconfigured, or unconfigured. Show it.
  The same notice is also prepended to `reply` so it is visible even to a
  client that ignores the field -- a silent downgrade is not possible.
  Guardrail behaviour in conversation varies by model; `compliance[]` does
  not, because it is produced by Python either way.
* `provider_chain[]` is the per-turn attempt log, in chain order. `outcome`
  is a closed set of five, and the four failures are deliberately NOT merged,
  because each asks something different of the user:
    - `quota_exhausted`      that tier's free quota or rate limit is spent.
    - `upstream_unavailable` the provider returned 5xx on every attempt. This
                             one is nobody's fault and has NO user action --
                             do not tell them to check a key or a bill. It was
                             already retried with backoff before the chain
                             moved on; `attempts` says how many times.
    - `misconfigured`        that tier's key was REJECTED. Distinct from spent
                             quota, and worth surfacing as an action item.
    - `skipped_no_key`       no key set; the tier was skipped without a request.
* `attempts` is how many HTTP attempts that tier got. It is >1 only when a 5xx
  was retried. Retries never re-run a tool -- only the model round-trip is
  repeated, and no tool has executed at that point.
* `model` is now the model of the tier that actually answered, not a constant.

Error responses
---------------
All errors share one shape and never contain key material:

    {"error": {"code": "...", "message": "..."}}

An error body MAY additionally carry a `partial` sibling (added alongside the
provider chain; `error` itself is unchanged):

    {
      "error":   {"code": "provider_chain_exhausted", "message": "..."},
      "partial": { ...a full ChatTurnResult body, with "partial": true... }
    }

The attached body is shape-identical to a 200 except for one field: it carries
`"partial": true` inside itself, where a 200 body always carries
`"partial": false`. The field is always present on both, so it is safe to
branch on and impossible to be ambiguously absent. This matters once a body is
detached from the error that carried it -- cached, logged, replayed, forwarded
-- because at that point nothing else in it says the turn did not finish.

`partial` appears when a turn failed AFTER it had already executed tool calls
-- typically an edit that rendered on the first round-trip, followed by the
chain running out of quota on a later one. Those clips are mutated on disk and
were NOT rolled back. The dashboard must render `partial.compliance` on this
path exactly as it does on 200: a 502/503 does not mean nothing happened, and
an absent verdict must never read as a pass. `error.message` is also prefixed
with a plain-text summary naming the edited clip and any violation, so a client
that only shows `error.message` still learns about it.

    400  bad_json                 body was not valid JSON
    500  internal_error           an unexpected server-side fault (never a traceback)
    404  campaign_not_found       no such campaign folder
    409  campaign_not_runnable    campaign exists but has no candidates.json, or
                                  brief.md has blocking errors -- run the CLI first
    422  invalid_request          bad campaign_id or bad body fields
    429  upstream_rate_limited    a provider rate limit surfaced directly
    502  upstream_failure         a provider errored in a way that is NEITHER
                                  quota NOR a retryable 5xx (e.g. a 400) --
                                  deliberately not masked by falling through to
                                  the next tier
    503  llm_not_configured       no provider key is set at all
    503  provider_chain_exhausted no tier answered: each was skipped, spent,
                                  rejected, or still 5xx-ing after its retries.
                                  The message names each tier and which it was

Other endpoints
---------------
    GET /health     -> {"ok": true, "model": ..., "llm_configured": bool,
                        "provider": ..., "providers": [...]}
    GET /campaigns  -> {"campaigns": ["acme-launch", ...]}
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from . import llm_client
from .llm_client import (
    CHAT_MODEL,
    DEFAULT_CAMPAIGNS_DIR,
    PRIMARY_PROVIDER,
    PROVIDER_CHAIN,
    ChatError,
    InvalidRequest,
    api_key_configured,
    configured_providers,
    error_body,
    error_body_from,
    load_env_file,
    provider_key_present,
    redact_payload,
    run_chat_turn,
)

HOST = "127.0.0.1"
PORT = 8756

# Populates the environment from .env if python-dotenv is available. The key's
# value is never read into this process's own variables -- the client reads it
# straight out of os.environ.
load_env_file()

app = FastAPI(
    title="Clipper Agent chat API",
    version="0.2.0",
    description=(
        "Local-only chat refinement for clip candidates. Nothing here posts, "
        "submits, or uploads anything."
    ),
)


# The bodies themselves are built in llm_client, with no web framework in
# scope, so they stay unit-testable on a machine that has no fastapi
# installed. Everything below is transport: status code plus JSON encoding.


def _error(
    status: int, code: str, message: str, partial: Any = None
) -> JSONResponse:
    """The one error shape. `error` keeps its documented two keys exactly."""
    return JSONResponse(
        status_code=status, content=error_body(code, message, partial)
    )


def _error_from(exc: Exception, status: int, code: str, message: str) -> JSONResponse:
    """Error response for an exception, folding in any partial turn it carries.

    `partial` is present only when a turn failed *after* it had already
    executed tool calls: those clips are mutated on disk and their Python
    compliance verdicts have to reach the caller even though the turn is being
    reported as a failure.
    """
    return JSONResponse(
        status_code=status, content=error_body_from(exc, code, message)
    )


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Keep FastAPI's own body-validation failures in the frozen error shape."""
    return _error(422, "invalid_request", f"Request could not be validated: {exc.errors()}")


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    """Last line of defence: never return a traceback, never return raw text."""
    return _error(
        500, "internal_error", f"Unexpected {type(exc).__name__}: {exc}"
    )


@app.get("/health")
def health() -> dict:
    """Chain status. Reports which tiers have a key -- never any key value.

    `provider` is the head of the ACTIVE chain, so it changes when a tier is
    parked. `providers` lists only tiers that will actually be tried;
    `parked_providers` lists the switched-off ones with the reason, because a
    tier that silently vanished from /health would look like a bug and send
    someone hunting for a key problem that is not one.
    """
    return {
        "ok": True,
        "model": CHAT_MODEL,
        "llm_configured": api_key_configured(),
        "campaigns_dir": str(DEFAULT_CAMPAIGNS_DIR),
        "provider": PRIMARY_PROVIDER.name,
        "providers": [
            dict(p.to_dict(), configured=provider_key_present(p))
            for p in PROVIDER_CHAIN
        ],
        "parked_providers": [
            dict(p.to_dict(), configured=provider_key_present(p), enabled=False,
                 parked_reason=p.parked_reason)
            for p in llm_client.PARKED_PROVIDERS
        ],
        "configured_providers": configured_providers(),
    }


@app.post("/chat/{campaign_id}/stream")
async def chat_stream(campaign_id: str, request: Request) -> Any:
    """The same turn as POST /chat/{campaign_id}, narrated while it happens.

    Exists BESIDE the frozen contract, never instead of it. The final `done`
    frame carries a byte-identical `ChatTurnResult.to_dict()` payload, so a
    client that ignores every progress frame sees exactly what the blocking
    endpoint returns. Nothing about the JSON contract changes.

    Progress frames are OBSERVATIONAL. They carry which tool is running on
    which clip -- never a status, a verdict, or compliance text. The verdict
    still arrives once, in the `done` frame, and the client still renders it
    through the single renderer. A progress line claiming "passed" would be a
    second, unpoliced verdict path, which is the one thing this project keeps
    refusing to build.

    `run_chat_turn` is blocking and holds a per-campaign lock, so it runs on a
    worker thread and its events are pumped through a queue. A client that
    disconnects mid-turn does NOT cancel it: an ffmpeg render may already be
    running and its compliance verdict must still be written to disk. The turn
    finishes; only the narration stops being read.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _error(400, "bad_json", "Request body must be valid JSON.")
    if not isinstance(body, dict):
        return _error(422, "invalid_request", "Request body must be a JSON object.")

    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        return _error(
            422, "invalid_request", "'message' is required and must be a non-empty string."
        )
    reset_chat_history = body.get("reset_chat_history", False)
    if not isinstance(reset_chat_history, bool):
        return _error(422, "invalid_request", "'reset_chat_history' must be a boolean.")
    selected_model = body.get("model", None)
    if selected_model is not None and not isinstance(selected_model, str):
        return _error(
            422, "invalid_request", "'model' must be a string key from /chat/models."
        )

    events: "queue.Queue[tuple]" = queue.Queue()
    _SENTINEL = object()

    def work() -> None:
        try:
            result = run_chat_turn(
                campaign_id,
                message,
                campaigns_dir=DEFAULT_CAMPAIGNS_DIR,
                reset_chat_history=reset_chat_history,
                model=selected_model,
                on_event=lambda ev: events.put(("progress", ev)),
            )
            events.put(("done", redact_payload(result.to_dict())))
        # Both paths build the body with `error_body_from`, the same helper the
        # blocking endpoint uses. That is what folds in the PARTIAL turn a
        # failure may be carrying: a turn can die on a later round-trip after
        # an edit already rendered, and those clips are mutated on disk with
        # real Python compliance verdicts attached. Building a bare
        # {"error": ...} here instead threw that away, so a user whose turn
        # failed at step 2 saw only "the model returned no choices" and never
        # learned a clip had been re-rendered and checked. Caught live.
        except ChatError as exc:
            events.put((
                "error",
                dict(redact_payload(error_body_from(exc, exc.code, str(exc))),
                     status=exc.status_code),
            ))
        except Exception as exc:  # noqa: BLE001 - never leak a traceback
            events.put((
                "error",
                dict(
                    redact_payload(error_body_from(
                        exc, "internal_error",
                        f"Unexpected {type(exc).__name__} while handling the "
                        f"turn: {exc}",
                    )),
                    status=500,
                ),
            ))
        finally:
            events.put((_SENTINEL, None))

    threading.Thread(target=work, daemon=True, name=f"chat-{campaign_id}").start()

    async def frames():
        while True:
            kind, data = await asyncio.to_thread(events.get)
            if kind is _SENTINEL:
                return
            yield f"event: {kind}\ndata: {json.dumps(data, default=str)}\n\n"

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        # No-store matches the rest of this server; `X-Accel-Buffering` stops a
        # reverse proxy holding frames back, which would silently turn a live
        # narration into the after-the-fact replay it replaces.
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/chat/models")
def chat_models() -> dict:
    """The allow-list the chat model picker renders.

    Declared BEFORE `/chat/{campaign_id}` so the literal path wins: registered
    after it, "models" would be captured as a campaign id and 422 on
    validation.

    `configured` says whether that tier has a key. Unconfigured tiers are still
    listed rather than hidden, so a user who picks one gets told what to fix
    instead of wondering why an option vanished.
    """
    keyed = {
        p.name: provider_key_present(p) for p in PROVIDER_CHAIN
    }
    return {
        "default": llm_client.AUTO_MODEL_KEY,
        "models": [
            dict(c.to_dict(), configured=keyed.get(c.provider, False))
            for c in llm_client.CHAT_MODEL_CHOICES
        ],
    }


@app.get("/campaigns")
def campaigns() -> dict:
    root = DEFAULT_CAMPAIGNS_DIR
    if not root.is_dir():
        return {"campaigns": []}
    found = [
        child.name
        for child in sorted(root.iterdir())
        if child.is_dir()
        and not child.name.startswith((".", "_"))
        and (child / "brief.md").is_file()
    ]
    return {"campaigns": found}


@app.post("/chat/{campaign_id}")
async def chat(campaign_id: str, request: Request) -> Any:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - malformed JSON body
        return _error(400, "bad_json", "Request body must be valid JSON.")

    if not isinstance(body, dict):
        return _error(422, "invalid_request", "Request body must be a JSON object.")

    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        return _error(
            422, "invalid_request", "'message' is required and must be a non-empty string."
        )

    # `reset_chat_history` is the field; `reset` is its deprecated alias, kept
    # accepted so an older client does not break mid-rename. Both are read, both
    # are type-checked, and a disagreement between them is refused rather than
    # resolved -- guessing wrong here silently destroys a conversation.
    reset_chat_history = body.get("reset_chat_history", False)
    if not isinstance(reset_chat_history, bool):
        return _error(
            422, "invalid_request", "'reset_chat_history' must be a boolean."
        )

    # Validated by run_chat_turn against the allow-list; only the type is
    # checked here so a non-string fails with the same vocabulary as the rest
    # of this endpoint rather than deeper in the chain.
    selected_model = body.get("model", None)
    if selected_model is not None and not isinstance(selected_model, str):
        return _error(
            422, "invalid_request", "'model' must be a string key from /chat/models."
        )

    legacy_reset = body.get("reset", None)
    if legacy_reset is not None and not isinstance(legacy_reset, bool):
        return _error(422, "invalid_request", "'reset' must be a boolean.")
    if (
        legacy_reset is not None
        and "reset_chat_history" in body
        and legacy_reset != reset_chat_history
    ):
        return _error(
            422,
            "invalid_request",
            "'reset' and 'reset_chat_history' disagree. 'reset' is the "
            "deprecated alias of 'reset_chat_history'; send only "
            "'reset_chat_history'.",
        )

    try:
        result = run_chat_turn(
            campaign_id,
            message,
            campaigns_dir=DEFAULT_CAMPAIGNS_DIR,
            reset_chat_history=reset_chat_history,
            reset=legacy_reset,
            model=selected_model,
        )
    except ChatError as exc:
        return _error_from(exc, exc.status_code, exc.code, str(exc))
    except Exception as exc:  # noqa: BLE001 - never leak a traceback to the client
        return _error_from(
            exc,
            500,
            "internal_error",
            f"Unexpected {type(exc).__name__} while handling the turn: {exc}",
        )

    if legacy_reset is not None:
        # Visible, not silent: a deprecated field that keeps working forever
        # without ever saying so is how a rename never finishes.
        result.warnings.append(
            "DEPRECATED REQUEST FIELD: 'reset' has been renamed to "
            "'reset_chat_history' -- it clears this campaign's CHAT HISTORY, "
            "never the faster-whisper speech transcript. 'reset' still works "
            "but will not forever."
        )

    # `run_turn` already swept this (ChatTurnResult.redact_in_place), so every
    # caller is covered, not just HTTP ones. Kept here as belt-and-braces --
    # redundant by design, not load-bearing.
    return JSONResponse(status_code=200, content=redact_payload(result.to_dict()))


# The Step 3 web UI. Mounted last so it cannot shadow the frozen JSON contract
# above: every dashboard page lives under /ui, and its only root-level route is
# GET / redirecting to /ui/campaigns.
from .dashboard import router as dashboard_router  # noqa: E402

app.include_router(dashboard_router)


def main(host: str = HOST, port: int = PORT) -> int:
    import uvicorn  # imported here so importing this module needs no server

    load_env_file()
    ready = configured_providers()
    if not ready:
        print(
            f"WARNING: none of {', '.join(llm_client.PROVIDER_ENV_VARS)} is set, "
            f"so /chat will return 503 until at least one is. Add one to "
            f"{llm_client.ENV_FILE_NAME}."
        )
    else:
        # Names only. No key value is read, printed, or held anywhere here.
        missing = [p.name for p in PROVIDER_CHAIN if p.name not in ready]
        print(f"Provider chain ready: {' -> '.join(ready)}")
        print(f"  primary (answers first): {PRIMARY_PROVIDER.label} "
              f"[{PRIMARY_PROVIDER.model}]")
        if missing:
            print(f"  (not configured, will be skipped: {', '.join(missing)})")
        # Parked tiers are announced, not hidden. Silence here would leave the
        # operator wondering why a provider they configured is never used.
        for p in llm_client.PARKED_PROVIDERS:
            print(f"  (PARKED, will not be tried: {p.label} -- "
                  f"{llm_client.parked_summary(p)})")
    # Bound to loopback deliberately: there is no auth layer in Step 2.
    uvicorn.run(app, host=host, port=port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
