# Automated Clipper Agent

Local tool for processing daily UGC clipping campaigns. It reads footage and a
brief that **you** put in a campaign folder, finds candidate highlight
segments, and writes them out for your review.

## What it does not do

By design, and not by accident:

- No scraping, no logging in to Whop/Vyro/TikTok/IG, no fetching anything from
  the internet. It reads only local files you placed in the folder yourself.
- No auto-posting, no auto-submitting, no filling in web forms.
- No downloading audio. If the brief requires a specific track, you put that
  file in the campaign folder or the run fails with an error.

Your review and manual submission is always the final step.

## Status

Phase 1 of the build: **scaffold, brief parser, and candidate generator.**

| Stage | Status |
|---|---|
| `brief.md` parsing + validation | done |
| Scene / audio-energy / transcript analysis | done |
| Candidate segment selection + ranking | done |
| Final render: aspect-ratio crop, burned captions, required audio | done, smoke-tested end to end |
| Quality gate: blur / loudness / clipping / black frames | done, smoke-tested end to end |
| Deterministic REQUIRED-element compliance check | done (tested with injected media info) |
| Per-clip README with copy-paste captions | done |
| Higgsfield handoff: eligibility, manifest, result verification, usage log | done |
| Higgsfield MCP calls themselves | **blocked — no connector available** |
| Chat layer step 1: backend tool functions | done, driven end to end |
| Chat layer step 2: `llm_client.py` + `/chat/{campaign_id}` | not started |
| Chat layer step 3: side-by-side player + chat UI | not started |

Output per campaign is now `output/clips/candidate_NN.mp4` plus a
`candidate_NN_README.md` beside each one, and a `candidates.md` run report.

Verified end to end against ffmpeg 8.1.2 on a generated 1920x1080 source:
correct 1080x1920 output, duration inside the brief window, required on-screen
text burned in and legible, and all four quality checks running.

`campaigns/_example_filled_brief/` holds a filled-in `brief.md` for reference
(underscore prefix means `run-all` skips it).

## Install

```bash
pip install -r requirements.txt
```

ffmpeg and ffprobe must also be on PATH — they are not pip-installable:

```bash
winget install Gyan.FFmpeg
```

Restart your shell afterwards, then confirm with `ffmpeg -version`. Alternatively
set `FFMPEG_BIN` / `FFPROBE_BIN` to the executables.

## Folder layout

```
campaigns/
  _template/            copy this to start a new campaign
    brief.md
    platform.txt
  my_campaign/
    brief.md            filled-in brief (required)
    platform.txt        optional; merged into the brief's target platforms
    source_footage.mp4  files you downloaded yourself
    output/             everything the tool writes
      candidates.md     the report to read
      candidates.json   machine-readable candidate list
      signals.json      cached analysis, so re-cuts keep their captions
      clip_state.json   per-clip chat edit state + history
      clips/            rendered clips + per-clip READMEs
        .versions/      superseded renders, newest 3 per clip
```

Folders starting with `_` or `.` are skipped by `run-all`.

## Usage

Validate a brief without processing anything:

```bash
python clipper.py check campaigns/my_campaign
```

Process one campaign:

```bash
python clipper.py run campaigns/my_campaign
```

Process every campaign for the day:

```bash
python clipper.py run-all
```

Optional Higgsfield polish step (see `docs/higgsfield-protocol.md`):

```bash
python clipper.py polish-plan campaigns/my_campaign
```

```bash
python clipper.py polish-apply campaigns/my_campaign
```

`polish-plan` writes a manifest of what *may* be sent to Higgsfield;
`polish-apply` verifies whatever came back against the brief. Neither one calls
Higgsfield — MCP tools live in the agent session, not in this process. The
polish step is always skippable and never blocks a run.

Useful flags on `run` / `run-all`:

| Flag | Effect |
|---|---|
| `--no-transcript` | Skip local transcription. Much faster, weaker picks. |
| `--whisper-model small` | Model size: `tiny`/`base`/`small`/`medium`/`large-v3`. Default `base`. |
| `--language en` | Force transcription language instead of auto-detect. |
| `--no-render` | Find candidates only; skip rendering, quality checks, per-clip READMEs. |
| `--reframe pad` | Fit the whole frame over a blurred background instead of centre-cropping. |
| `--no-quality-check` | Skip blur / loudness / black-frame inspection. |
| `--traceback` | Full stack traces on unexpected errors. |

## How candidates are chosen

Three signals are blended into a per-timestep interest curve:

1. **Audio energy** — windowed RMS, percentile-normalised so one loud spike
   cannot flatten everything else.
2. **Speech punchiness** — from a local `faster-whisper` transcript. Rewards
   tight phrasing, questions, emphatic language, laughter and concrete
   numbers; penalises filler ("um", "you know", "sort of").
3. **Shot-change density** — from PySceneDetect, falling back to ffmpeg's
   scene filter.

Windows are proposed from real structural boundaries (shot changes, speech
starts) rather than a blind grid, snapped to the nearest boundary within
1.2s, scored with a hook bonus for opening strong and penalties for cutting
mid-sentence, then de-overlapped.

Every candidate in the report carries its score breakdown and a plain-English
"why", so you can tell whether a pick is real or an artefact.

### Style reference drives pacing

The **Style reference** section of `brief.md` is not decoration. Phrases there
are matched against a keyword model that shifts target duration and signal
weights. For example:

- "fast cuts, punchy one-liners" → biases toward the short end of the allowed
  duration and weights speech higher
- "slow burn story payoff" → biases longer and penalises mid-sentence cuts harder
- "subtitle burns on every line" / "zoom punch" → sets render hints for the
  render stage

Which phrases matched is printed in the run output and the report. Leaving the
section blank gives a neutral profile, and the tool says so.

### Graceful degradation

If PySceneDetect or faster-whisper is missing, or a source has no audio track,
the run continues with fewer signals and **reports exactly which analyses ran**.
If no signals are available at all, it falls back to evenly spaced windows and
labels them as positions rather than highlights.

## Error handling

The parser collects every problem rather than failing on the first, and
distinguishes blocking errors from warnings:

- **Errors** (run refuses to proceed): missing/unreadable source files, missing
  or unparseable min/max duration, a REQUIRED audio track that is not in the
  folder.
- **Warnings** (run proceeds): missing campaign name (falls back to folder
  name), missing aspect ratio (defaults to 9:16), blank style reference.

Unfilled template placeholders are detected — a value still wrapped in its
parenthesised hint counts as missing, not as data. The tool will not guess a
REQUIRED value.

## Compliance model

Every rendered clip is re-probed and checked against the brief by
[compliance.py](clipper/compliance.py). Three outcomes, and the difference is
the whole point:

| Status | Meaning |
|---|---|
| `PASS` | Verified from the file itself (duration, aspect ratio, audio present) |
| `FAIL` | Verified from the file, and it violates the brief |
| `MANUAL` | Cannot be determined from a video file at all |

**`MANUAL` is not a soft pass.** Hashtags live in the post caption, not the
clip. Burned on-screen text is pixels the tool does not OCR. Engagement and
likes-visibility happen after publishing. Those stay unticked and stay yours to
confirm.

The check is a plain deterministic function — it re-probes the file rather than
trusting any caller's claim about what a clip contains. That property matters
for the planned chat-refinement layer: the guardrail runs in Python after every
edit, never as something a model self-reports.

A run exits `6` when any rendered clip violates a REQUIRED element.

## Chat refinement tools

[tools.py](clipper/tools.py) exposes the six functions the chat model may call:
`recut`, `list_alternate_moments`, `update_captions`, `update_audio`,
`adjust_pacing`, `check_requirement_compliance`. Anthropic tool schemas live in
the same file as `TOOL_SCHEMAS`, so the declarations cannot drift from the
implementations.

Three properties hold for every mutating tool:

- **Re-render from source, never from the last render.** Settings accumulate in
  `output/clip_state.json` and the clip is rebuilt from the original footage
  each turn, so twenty rounds of "a bit shorter" cost no generation loss.
- **The guardrail is deterministic and runs after the fact.** Every mutation
  ends in `check_compliance()` against the *original* brief — never the
  possibly-overridden one used for rendering, and never a model's self-report.
- **Flag, never silently comply or silently block.** A request that breaks a
  REQUIRED element is carried out, then reported in the tool result *and*
  written into the clip's README, naming the element and the edit that caused
  it. Shipping it is your call.

Superseded renders are archived under `output/clips/.versions/` (last three per
clip), so an edit is always undoable.

`recut` needs `output/signals.json`, written by `run`, to rebuild captions for a
new window without re-running transcription. If it is missing, re-cuts still
work and say what they could not do.

## Global campaign requirements

`config/global_requirements.yaml` holds the seven campaign-wide rules. The
important field is `auto_verifiable`:

- `true` — checkable from the clip file (brief compliance, visual/audio quality)
- `false` — depends on your account and on what happens after you post
  (engagement rate, likes visibility, 30-day liveness, audience geography,
  safety judgement)

The `auto_verifiable: false` items are emitted as an unticked manual checklist
in every report and are **never** auto-approved. A clip file cannot prove any
of them.

## Tests

```bash
python tests/test_parsers.py
python tests/test_candidates.py
python tests/test_e2e.py
python tests/test_polish.py
python tests/test_render.py
python tests/test_tools.py
```

These run without ffmpeg or any media. The candidate generator is driven with
synthetic signals containing planted highlights; the compliance checker takes an
injected `MediaInfo` so its rules can be exercised against fabricated clip
properties. That verifies the logic independently of decoding — it does **not**
verify that the ffmpeg commands themselves work.
