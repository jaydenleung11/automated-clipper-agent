# Dashboard design notes

The visual direction for `clipper/webui/`. Written down so a later pass builds on
it instead of restarting from defaults.

## Direction

**Swiss industrial print on an acid substrate.** The brief was a reference
screenshot: lime field, black monospace display type, hard black rules, zero
border-radius, solid black buttons.

Grounded in the subject rather than copied from the reference wholesale. This is
a *verification instrument*, not a marketing page — its world is timecodes,
briefs, REQUIRED elements, ffprobe output and PASS/FAIL/MANUAL verdicts. So:

- **Monospace is the display face**, not just the code face. Headings, labels,
  pills, buttons, table headers, the verdict block. The grotesque carries body
  prose only. The tool's own material is machine output; the type should say so.
- **Acid is chrome, not substrate.** Topbar and footer are lime bands; the rail
  is recessed grey; content sits on paper. An early pass made the rail lime and
  it was wrong — a mostly-empty field shouted louder than the verdicts beside
  it. In the reference, the sidebar is the quiet grey and the accent belongs to
  the data panels; that reading is the correct one.
- **One accent, one alert.** Acid for affirmative, hazard red for FAIL. Nothing
  else. No gradients, no soft shadows, no translucency.

## Tokens

| token | value | role |
|---|---|---|
| `--acid` | `#d6f84c` | signature. Chrome + PASS + the top-ranked row. |
| `--ink` | `#0b0b0b` | carbon. All text, all rules. |
| `--paper` | `#f4f3ee` | matte documentation stock. Working substrate. |
| `--paper-2` | `#e8e7e0` | recessed: rail, context column, code blocks. |
| `--hazard` | `#e01b1b` | the ONE alert colour. FAIL only. |
| `--slate` | `#b8b6ae` | unknown / not reported. |

Type: `--mono` = Cascadia Mono → JetBrains Mono → IBM Plex Mono → Consolas.
`--sans` = Segoe UI Variable Text → system-ui. **No web fonts** — the tool runs
offline and stays self-contained, which is worth more here than an exact face.

Geometry: zero `border-radius` anywhere. `--rule` 2px ink, `--hair` 1px ink.

## Signature element

**The verdict as a stamped inspection record** — a hard-ruled row where the
badge and the `3 verified, 0 violated, 3 manual` summary are separate cells.
It is the signature *because* it encodes the project's core invariant: manual
always occupies a cell of its own and cannot be rounded up into a pass.

The same reasoning drives `.st-manual`: it is drawn as **hatched paper**, not as
a colour on the pass/fail axis. MANUAL is unresolved — neither good nor broken —
and someone skimming the page for the accent colour must not find it there. See
the "Deliberately REJECTED" section in `CLAUDE.md` for why no summarised badge
appears in the rail.

## Reference skills

Cloned to `.claude/skills/` and **gitignored** (~87MB, ~3.5k files, each with its
own upstream repo and licence). Re-clone with:

```bash
git clone --depth 1 https://github.com/Leonxlnx/taste-skill.git .claude/skills/taste-skill
git clone --depth 1 https://github.com/pbakaus/impeccable.git .claude/skills/impeccable
git clone --depth 1 https://github.com/nextlevelbuilder/ui-ux-pro-max-skill.git .claude/skills/ui-ux-pro-max-skill
```

Most directly used: `taste-skill/skills/brutalist-skill/SKILL.md` (Swiss
industrial print vs tactical telemetry; the "pick ONE substrate and commit"
rule, and the ban on gradients/shadows/radius). Also `npx ui-skills get
zeke/swiss-design` and `pbakaus/typeset`.

## Verifying a change

CSS cannot be reviewed by reading it. Screenshot before claiming it works:

```bash
npx playwright install chromium && node scratch/shot.mjs
```

Two bugs in the first pass were only visible in a screenshot — the footer
stranded mid-viewport on short pages (fixed with a flex-column body), and the
lime rail problem above. Both passed every test.
