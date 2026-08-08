# Doc-to-campaign intake agent — scope

Status: **SCOPED, NOT BUILT.** Nothing in this document exists in the repo yet.
Written 2026-08-08 after the campaign-asset download boundary was amended (see
CLAUDE.md and `clipper/fetch.py`), which was the prerequisite that unblocked it.

What *does* exist and is the foundation this builds on:

- `llm_client.extract_brief_fields` — one-shot, tool-free extraction of the 17
  `EXTRACTION_KEYS` from **pasted text**, returning a `BriefExtraction`. Never
  writes anything; the caller merges `fields` into the same values dict the
  hand-typed form produces.
- `POST /ui/campaigns/new/parse` — re-renders the intake form pre-filled with
  that proposal.
- `clipper/fetch.py` — downloads campaign-provided assets straight into a
  campaign folder, with the platform deny list as the boundary.
- `_validate_sources` / `_place_sources` — placement, move-by-default.

So the gap is: **doc links instead of pasted text, a second opinion on the
extraction, a per-field confidence state, and a batch runner.**

---

## 0. The constraint that shapes everything else

**A standalone or scheduled process cannot call MCP tools.** This is the same
architectural fact that forced the Higgsfield manifest hand-off, and it decides
the design here rather than being a detail to work around.

That rules out the Google Drive MCP connector for fetching Doc text in any
unattended run. It leaves two honest options:

1. **Firecrawl's HTTP API directly** (`FIRECRAWL_API_KEY`, a plain `httpx` call
   from `clipper/`), which works in a scheduled process, a CLI run, and an
   agent session alike. **Recommended.**
2. An agent-session-only step with a manifest hand-off, exactly like
   `polish.py`. Rejected: it makes batch mode unable to run unattended, which
   is the entire point of batch mode.

There is no `FIRECRAWL_API_KEY` in `.env.example` yet. Adding it is step one,
and it is a **sixth** key for `secrets-hygiene-reviewer` to cover — note it has
its own prefix shape (`fc-`), which is exactly the class of bug that review
already caught once when a redaction check only matched `sk-`.

**Google Docs caveat, worth knowing before building:** Firecrawl can only read
a Doc that is link-shared. A Doc shared only with the user's account returns a
login page, not content. That is not a bug to fix — it is the same
`NotDirectlyDownloadable` situation as a MediaSilo review link, and it gets the
same treatment: red-flag it, show the link, ask the user to paste the text.
Expect this to be common; design the flow so it is a normal outcome rather than
an error path.

---

## 1. `clipper/doc_intake.py` — the extractor/double-checker pair

### Why two passes at all

A single extractor produces a value and no way to tell a confident read from a
guess. `_EXTRACTION_SYSTEM_PROMPT` already forbids inventing values, and rule 1
("a field left empty is correct; a guessed field is not") does most of the
work — but a free-tier model that misreads `15-60s` as `15-90s` reports that
with exactly the same confidence as a correct read. The point of the second
pass is to make disagreement **visible**, not to be right more often.

### Two properties that make it worth the tokens

- **The double-checker must not see the extractor's answer.** Show it, and it
  agrees — anchoring turns the check into a rubber stamp and you have paid
  double for nothing. Both passes see only the doc text.
- **The two passes should run on different tiers where the chain allows it.**
  A single model's systematic misreading confirms itself. `chain_for_choice`
  already exists to put a named tier first while keeping the rest behind it, so
  this is wiring, not new machinery. Where only one tier is reachable, say so
  in the result rather than pretending the check was independent.

### Comparison, per field

Exact string equality after whitespace normalisation. **Do not fuzzy-match.**
For `on_screen_text`, `hashtags` and every line of `other_required` the
extraction prompt already demands verbatim, character-for-character wording
because those strings are later checked against the rendered clip exactly as
written — a comparison that tolerates near-misses would silently bless the one
difference that actually breaks compliance.

Result per field, one of:

| state | meaning |
|---|---|
| `agreed` | both passes returned the same value. Renders normally, unmarked. |
| `both_empty` | neither found it. Renders as "not found in source Doc" if the field is REQUIRED, unmarked otherwise. |
| `disagreed` | different values. Red, **shows both readings**, user picks. |
| `one_empty` | one found a value, one did not. Red, shows the value and says only one pass found it. |
| `unavailable` | the doc could not be read at all. |

`disagreed` and `one_empty` are deliberately distinct. "The two readings differ"
and "one pass found nothing" call for different user actions, and collapsing
them into one "needs review" state is the same summarising-into-a-lie failure
the tri-state `required_text_burned` exists to prevent.

---

## 2. Red-flag review state

Extends the existing vocabulary, with one hard rule.

**Do not reuse `.st-fail` / `.es-violations`.** Those are the compliance fail
colour, and `/ui/campaigns` already renders compliance status. An intake gap
sharing those classes would make "not found in source Doc" skim as "this clip
violates the brief" — two unrelated axes collapsed into one red pill on the
same page. Intake completeness needs its own class (`.intake-flag`) drawn
differently enough to read as a different kind of thing. `DESIGN-NOTES.md`
governs how; read it before picking anything.

Reasons render inline, verbatim from the addendum:

- "Not found in source Doc"
- "Self-source required — see candidate links"
- "Asset link not directly downloadable — download manually"
- "Extractor and double-checker disagree — see both readings"

Fields both passes filled cleanly render **unmarked**. The whole value is that
red means "this needs you"; marking everything is the same as marking nothing.

---

## 3. Asset handling

Assets named in the Doc go through `fetch.classify_url` unchanged. Three
outcomes, and they map exactly onto types that already exist:

- **`asset`** → `fetch.download_asset` straight into the campaign folder. No
  staging directory, nothing to deduplicate.
- **`platform`** → never downloaded. If the Doc explicitly permits
  self-sourcing, this is where the Firecrawl **search-and-surface** shortlist
  goes: title, source, one-line relevance note, presented as clickable links
  with "download this yourself and drop it in the campaign folder". Surfacing
  is fine; downloading is not, and no campaign brief changes that.
- **`unknown` / `NotDirectlyDownloadable`** → red-flag with the link inline, so
  the user does not have to dig it back out of the Doc.

### The manual-download continue flow

When the user says "continue" after fetching something by hand: scan the
Downloads folder for files added since the flag was raised, filtered by
plausible media type.

- Exactly one match → **confirm which file with the user before touching it.**
- Multiple matches → list them and ask. Never guess.
- Nothing new → say so plainly and ask them to point at the file. Do not loop,
  do not re-scan on a timer.

Then **move** it into the campaign folder via the existing `_place_sources`
path, so it inherits move-by-default and the collision pre-check for free.

---

## 4. Batch mode — build (a), the unattended-once-started runner

(b), the overnight scheduled version, is (a) plus a scheduler. Build (a) first;
(b) then becomes a thin wrapper over something already proven, instead of a
scheduler wrapped around untested code that fails at 3am with nobody watching.

### Shape

A CLI subcommand — `python clipper.py intake-batch links.txt` — not a web
request. Same reasoning as candidate generation being CLI-only: this is a long
job and it does not belong in the request path. The dashboard reads the results
off the filesystem afterwards, which it already does for everything else
(`dashboard.discover()` has no cache).

### Per-link isolation

One bad link must not stop the run. Every link gets its own try/except and its
own result row. **But per-link try/except alone is not enough**, and this is the
part most likely to be got wrong:

**Groq's free tier is tokens-per-minute limited** (8k for gpt-oss, 12k for
llama-3.3-70b). 20 docs × 2 passes = 40 calls, and the earlier live A/B had 4
of 9 runs 429 purely on pacing with far fewer calls. Wrapped in a plain
try/except, a rate-limit burst becomes 15 cleanly-failed campaigns and a
report that looks like 15 bad documents.

So the runner needs:

- **Deliberate pacing between docs**, not a tight loop.
- **Rate-limit retry that is distinct from failure.** The chain already
  classifies this correctly — `quota_exhausted` vs `upstream_unavailable` vs
  `misconfigured` are five distinct outcomes precisely so they are not
  conflated. Surface which one each failed doc hit; "rate-limited, retry later"
  and "this document was unreadable" are different problems with different
  fixes.
- **A resumable queue.** A run that dies at doc 14 of 20 should resume, not
  restart. Write each result as it completes.

### Output

A campaign list where completeness is visible at a glance — `N clean / M
flagged` per draft, sortable, so triage by "needs the least work first" is one
click. This is the rollup that `/ui/campaigns` is already the right home for.

---

## 5. Build order

1. `FIRECRAWL_API_KEY` into `.env.example` + `.gitignore` check + hygiene review.
2. Doc fetch → text, with the link-shared caveat handled as a normal outcome.
3. `doc_intake.py`: two-pass extraction + per-field comparison. **Pure and
   testable without network** — take doc *text* as input, exactly as
   `source_captions.find_caption_band` takes an array rather than a path.
4. Per-field states surfaced on the intake form (`.intake-flag`).
5. Asset classification + download wired to `fetch.py`.
6. Batch runner (a), with pacing and a resumable queue.
7. Completeness rollup on `/ui/campaigns`.
8. Only then consider (b).

Steps 3 and 6 are where the real risk is. Steps 1–2 are plumbing.
