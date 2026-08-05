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

The render stage, the chat refinement loop and the web dashboard are all built.

| Stage | Status |
|---|---|
| `brief.md` parsing + validation | done |
| Scene / audio-energy / transcript analysis | done |
| Candidate segment selection + ranking | done |
| Final render: aspect-ratio crop, burned captions, required audio | done |
| Quality gate: blur / loudness / clipping / black frames | done |
| Deterministic REQUIRED-element compliance check | done |
| Per-clip README with copy-paste captions | done |
| Chat layer 1: backend tool functions | done |
| Chat layer 2: `llm_client.py` + `/chat/{campaign_id}` | done |
| Chat layer 3: web dashboard, review UI, chat panel | done |
| Candidate comparison view + signal documentation | done |
| Higgsfield hand-off: manifest, verification, usage log | done, **never actually run** |

Known gaps, stated plainly rather than buried:

| Gap | Why |
|---|---|
| Qwen/DashScope tier is **parked** | its key is US-region-scoped *and* that account's free quota is spent. One `enabled=False` re-enables it. Its guardrail behaviour has never been verified. |
| Higgsfield has **never made a real call** | account is on the free plan with 10 credits. The hand-off is built and unit-tested; nothing has gone through it. |
| Validated against **TTS speech, not a real recording** | a synthetic pass found a real caption bug, but TTS has no accents, overlap or background noise. |

`campaigns/_example_filled_brief/` holds a filled-in `brief.md` for reference
(underscore prefix means `run-all` skips it).

Output per campaign is `output/clips/candidate_NN.mp4` plus a
`candidate_NN_README.md` beside each one, and a `candidates.md` run report.
`candidate_01` is the highest-scoring clip; the report lists candidates in
timeline order, so it will not always be first.

Verified end to end against ffmpeg 8.1.2, including two real downloaded Shorts
run through the intake form: correct 1080x1920 output, duration inside the brief
window, required on-screen text burned in, and all four quality checks running.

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

## Web dashboard

```bash
python -m clipper.server        # binds 127.0.0.1:8756
```

Then open <http://127.0.0.1:8756/ui/campaigns>. Localhost only, no auth — it is
a local tool.

- **Campaign list** — every campaign with its compliance rollup. This is the
  only page that rolls compliance up, deliberately: a compact badge in the
  sidebar would have to summarise, and summarising is what turns MANUAL into
  something that looks like a pass.
- **Workspace** — refine-by-chat as the main panel, with the compliance verdict
  pinned beside it. The verdict is never behind a tab and never collapsed.
- **Compare candidates** — every candidate ranked by score with its full signal
  breakdown, and a glossary explaining what each signal actually measures, read
  off the scoring code rather than paraphrased. It is a ranked comparison, not
  a decision tree: scoring is a flat weighted sum, and nothing is eliminated in
  rounds.

Nothing in the UI posts, submits, uploads or schedules — there is no such
control, not even a disabled one. Approve/reject writes a local
`review_marks.json` for your own tracking only.

Visual direction and the reasoning behind it are in [DESIGN-NOTES.md](DESIGN-NOTES.md).

## LLM provider chain

The chat loop tries providers in order and falls through, so one exhausted free
tier does not end the session. All of them speak the OpenAI-compatible API via
the `openai` package.

Active order: **Groq → OpenRouter → Gemini → Ollama Cloud.** Qwen/DashScope is
first in the list but parked behind `enabled=False`.

Keys live in `.env` (gitignored; copy `.env.example`). A tier with no key is
skipped before any request. Fallover happens on quota/rate-limit immediately,
and on a 5xx only after three retries with backoff — an overloaded provider is
not an exhausted one. When a non-primary tier answers, the reply says so; a
silent downgrade is not possible.

Model ids are discovered from each provider's `/models` at runtime rather than
hardcoded. That is not premature: a hand-copied Gemini id turned out not to
exist, and discovery corrected it live.

**The compliance check runs in Python after every edit regardless of which
model is talking.** The model can make a change that breaks a REQUIRED element
if you insist; it cannot make the verdict say otherwise.

## Chat refinement tools

[tools.py](clipper/tools.py) exposes the six functions the chat model may call:
`recut`, `list_alternate_moments`, `update_captions`, `update_audio`,
`adjust_pacing`, `check_requirement_compliance`. The schemas live in the same
file as `TOOL_SCHEMAS`, so the declarations cannot drift from the
implementations, and `llm_client.py` translates them into OpenAI-style function
schemas at import time rather than keeping a second hand-maintained copy.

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
python tests/test_llm_client.py     # provider chain, tool dispatch, the chat contract
python tests/test_dashboard.py      # the UI's honesty properties; needs `node` on PATH
python tests/test_source_captions.py  # burned-caption detection on the source
python tests/test_transcript_terms.py  # ASR mishearing REQUIRED brand terms
```

Standalone scripts with a hand-rolled `expect()`, asserting via exit code —
**not pytest**, despite pytest being present in the environment. Roughly 1,400
assertions in total.

`test_dashboard.py` shells out to `node` to run the real `app.js` headlessly
against a stub DOM. That is how the client-side rules are enforced: MANUAL is
never styled as a pass, an unknown status never becomes PASS, and a 502/503
carrying `partial` still renders its verdicts.

These run without ffmpeg or any media. The candidate generator is driven with
synthetic signals containing planted highlights; the compliance checker takes an
injected `MediaInfo` so its rules can be exercised against fabricated clip
properties. That verifies the logic independently of decoding — it does **not**
verify that the ffmpeg commands themselves work.
