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
      "reset":   false                                 # optional, default false
                                                       # true clears this
                                                       # campaign's transcript
                                                       # before the turn
    }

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
          "outcome":  "answered" | "quota_exhausted" | "misconfigured"
                     | "skipped_no_key",
          "detail":   ""
        }
      ]
    }

Notes the dashboard must rely on:

* `compliance[]` is produced by deterministic Python (`compliance.py`, reached
  through the `tools.py` wrapper), never parsed out of `reply`. Render it
  yourself; do not let the model's prose stand in for it.
* `status` is a closed set: exactly `clean`, `violations`, or `unverified`.
  `unverified` means the check could not run -- treat it as "unknown", never
  as a pass. An empty `compliance[]` means no clip was modified this turn.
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
  is a closed set: `answered`, `quota_exhausted`, `misconfigured`,
  `skipped_no_key`. `misconfigured` means that tier's key was REJECTED --
  distinct from spent quota, and worth surfacing as an action item.
* `model` is now the model of the tier that actually answered, not a constant.

Error responses
---------------
All errors share one shape and never contain key material:

    {"error": {"code": "...", "message": "..."}}

An error body MAY additionally carry a `partial` sibling (added alongside the
provider chain; `error` itself is unchanged):

    {
      "error":   {"code": "provider_chain_exhausted", "message": "..."},
      "partial": { ...a full ChatTurnResult body... }
    }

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
    502  upstream_failure         a provider was unreachable or errored in a way
                                  that is NOT quota -- deliberately not masked by
                                  falling through to the next tier
    503  llm_not_configured       no provider key is set at all
    503  provider_chain_exhausted every tier in the chain was skipped or spent;
                                  the message names each tier and why

Other endpoints
---------------
    GET /health     -> {"ok": true, "model": ..., "llm_configured": bool,
                        "provider": ..., "providers": [...]}
    GET /campaigns  -> {"campaigns": ["acme-launch", ...]}
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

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
    """Chain status. Reports which tiers have a key -- never any key value."""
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
        "configured_providers": configured_providers(),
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

    reset = body.get("reset", False)
    if not isinstance(reset, bool):
        return _error(422, "invalid_request", "'reset' must be a boolean.")

    try:
        result = run_chat_turn(
            campaign_id,
            message,
            campaigns_dir=DEFAULT_CAMPAIGNS_DIR,
            reset=reset,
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

    # `run_turn` already swept this (ChatTurnResult.redact_in_place), so every
    # caller is covered, not just HTTP ones. Kept here as belt-and-braces --
    # redundant by design, not load-bearing.
    return JSONResponse(status_code=200, content=redact_payload(result.to_dict()))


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
        if missing:
            print(f"  (not configured, will be skipped: {', '.join(missing)})")
    # Bound to loopback deliberately: there is no auth layer in Step 2.
    uvicorn.run(app, host=host, port=port)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
