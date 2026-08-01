# Higgsfield polish protocol

The optional restyle / virality-scoring step. Everything here is **optional
polish**. The ffmpeg pipeline is the source of truth for every REQUIRED brief
element, and nothing in this document may change that.

## Status: not yet connected

As of the last session, **no Higgsfield MCP server is connected**, and the MCP
registry returns no matching connector. That means:

- `balance`, `shorts_studio_create` and `virality_predictor` cannot be called.
- Their **parameter schemas are unknown**. The field names in the
  `polish_results.json` shape below are this project's own contract, chosen by
  us — they are *not* copied from Higgsfield's API, because that API has not
  been inspected. When the MCP is connected, whoever wires it up maps the real
  tool outputs onto this shape.
- `clipper.py polish-plan` still works and produces a manifest. It just has no
  consumer yet.

Do not treat any part of this file as verified against Higgsfield's actual API.

## Why a manifest instead of a direct call

MCP tools run in the **agent's** session, not in your Python process.
`clipper.py` therefore cannot call `shorts_studio_create` itself. The flow is a
three-step handoff:

```
python clipper.py run <campaign>           # ffmpeg cuts -- source of truth
python clipper.py polish-plan <campaign>   # -> output/polish_manifest.json
   [agent: balance -> Higgsfield tools]    # -> output/polish_results.json
python clipper.py polish-apply <campaign>  # verifies results, logs usage
```

The last step is the important one. A restyle is not trusted to preserve exact
duration, aspect ratio or audio, so every returned file is re-probed and checked
against the brief before it is allowed to be called a submission candidate.

## Agent obligations

These are requirements, not suggestions.

1. **Call `balance` first, every run, before any other Higgsfield tool.**
   The manifest sets `gate.must_call_balance_first: true`.
2. **Stop if the plan is not an active free trial.** If `balance` shows the
   trial expired, or shows a paid/metered plan, do not call the other tools.
   Report it and let the user decide. The user is on a $0 14-day trial and has
   asked explicitly not to be billed without warning.
3. **Record what `balance` returned** into `polish_results.json` as
   `plan_at_run_time` and `balance_reported`. `polish-apply` warns when these
   are missing, because their absence means the gate may have been skipped.
4. **Never overwrite a base cut.** Restyled output is an *alternate* version
   written alongside it. `polish-apply` hashes every base cut and rejects the
   result set if one changed.
5. **Skip silently on unavailability.** If the MCP is not connected, the
   pipeline must proceed with plain ffmpeg cuts. This step never blocks a run.
6. **Report per campaign what was used and why.** `polish-apply` appends this
   to `output/higgsfield_usage.md` automatically.

## When restyle is offered

Only when the brief's **Style reference** asks for a visual *treatment* — a
different look, medium or grade. Detection lives in `clipper/style.py`
(`_RESTYLE_CUES`).

| Style note | Restyle? | Why |
|---|---|---|
| "fast cuts, subtitle burns on every line" | no | Pacing and captions. ffmpeg does this exactly. |
| "zoom punch on jokes" | no | Edit rhythm, not a look. |
| "anime style, neon cyberpunk grade" | **yes** | A different visual medium. |
| "VHS retro film grain" | **yes** | A treatment over the footage. |
| "black and white" | **yes** | A grade. |

Pacing language deliberately does not trigger a restyle: ffmpeg already meets
those requirements precisely, and a restyle would only put them at risk.

Virality scoring is offered on every candidate regardless of restyle
eligibility, since it does not modify the file.

## `polish_manifest.json` (written by `polish-plan`)

```json
{
  "campaign": "Acme Energy Drink Q3",
  "eligible_for_restyle": true,
  "eligibility_reason": "Style notes call for a specific visual treatment.",
  "restyle_prompt": "anime look, neon/glitch treatment, funny high energy",
  "gate": {
    "must_call_balance_first": true,
    "local_plan_record": "trial",
    "trial_end": "2026-08-11",
    "days_remaining": 10,
    "warnings": []
  },
  "hard_requirements_to_preserve": {
    "aspect_ratio": "9:16",
    "duration_min_s": 15.0,
    "duration_max_s": 45.0,
    "on_screen_text": "\"ACME ENERGY\" in first 3 seconds",
    "audio_file": null,
    "use_source_audio": true
  },
  "clips": [
    {
      "rank": 1,
      "slug": "candidate_01",
      "base_cut": "…/output/previews/candidate_01_src.mp4",
      "base_cut_sha256": "…",
      "expected_duration_s": 20.0
    }
  ]
}
```

## `polish_results.json` (written by the agent)

This project's contract — map the real Higgsfield responses onto it.

```json
{
  "plan_at_run_time": "trial",
  "balance_reported": "unlimited (trial), 10 days remaining",
  "clips": [
    {
      "slug": "candidate_01",
      "restyled_path": "output/polished/candidate_01_anime.mp4",
      "virality_score": 0.77
    }
  ]
}
```

- `restyled_path` — relative paths resolve against the campaign folder. Omit
  entirely if no restyle was produced; the clip still passes verification and
  the base cut stands.
- `virality_score` — advisory only. It is recorded in the per-clip output as
  one input among several. It is **not** a gate, and it never reorders or
  filters candidates.

## What `polish-apply` checks

| Check | On failure |
|---|---|
| Base cut hash unchanged | Reject — ffmpeg output must be immutable |
| Restyled file exists and probes cleanly | Reject |
| Duration within 0.30s of the base cut | Reject — brief fixes exact duration |
| Duration inside the brief's min/max window | Reject |
| Aspect ratio within 0.02 of required | Reject |
| Audio track present | Reject |
| Brief requires on-screen text | Flag for manual visual check — a restyle can cover or distort burned text, and that cannot be verified automatically |

Rejected files are left on disk but never marked submission-ready. The ffmpeg
cut remains the version that provably meets the REQUIRED elements.

## Trial safety

`config/higgsfield.yaml` holds a local, advisory record of the plan:

```yaml
plan: trial
trial_start:        # YYYY-MM-DD -- fill this in
trial_days: 14
warn_within_days: 3
block_when_trial_expired: true
```

With `trial_start` set, `polish-plan` refuses to emit a manifest once the trial
has lapsed (override with `--no-block-expired`). Left blank, it says it cannot
check expiry locally rather than assuming the trial is fine.

This is a backstop, not the real check. **`balance` is authoritative** — the
local file cannot know if billing changed.
