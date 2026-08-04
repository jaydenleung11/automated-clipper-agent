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
  else. No gradients, no soft shadows, no translucency. The one shadow in the
  file is a hard 5px offset with **zero blur** on card hover — print, not glow.
  A test asserts every `box-shadow` has a `0` blur term.

## Information hierarchy

Borrowed from Claude/ChatGPT, and **only** the hierarchy — not the theme. The
mono display face, the hard ink rules and the zero radius all stayed; a serif,
a soft palette or a rounded card would be a different product.

```
+--------+----------------------------+------------------+
|  rail  |   refine by chat           |  context column  |
| 206px  |   1.3fr, dominant          |  1fr             |
|        |   full viewport height,    |  compliance      |
| names  |   own scroll, composer     |  (PINNED),       |
| only   |   anchored at the bottom   |  then tabs       |
+--------+----------------------------+------------------+
```

- **The rail is narrow** (`--rail-w: 206px`) because it is a list of names and
  one button. Every pixel it does not take belongs to the chat column.
- **The chat column is the dominant element**: the larger grid share, and it is
  `position: sticky` at full viewport height with its own scroll, so the
  composer is always reachable instead of sitting at the bottom of a 3000px
  document. Content inside it stops widening at `--chat-measure`; past that the
  extra width becomes margin rather than longer lines.
- **The divider between the two columns is drawn on the context column's LEFT
  edge**, not the chat column's right edge. A sticky column stops at the fold;
  the rule has to run the full height of the document.
- Nothing was hidden to buy the space. The compliance panel is still pinned
  above the tab strip, the rollup counts are still in the head, and the
  comparison table is still pinned on its own page. See "Deliberately REJECTED"
  in `CLAUDE.md` — the rail still carries no compliance badge.

## Gutters: the column owns its inset

Every child of a column used to carry its own horizontal padding. Any child
that did not — the standing boundary sentence at the foot of the chat panel,
the panel's intro paragraph — therefore sat flush against the column's 2px
border. Two instances were visible in a screenshot; fixing those two would have
left the next one to be found the same way.

So the gutter is declared **once per column** and children set vertical
spacing only:

- chat column: `padding`, so the composer's top rule still runs edge to edge.
- context column: `margin`, because its children are bordered cards and padding
  would put the inset *inside* the border.

`tests/test_dashboard.py` fails if any rule matching
`.workspace .chat-panel > …` sets a horizontal `padding`/`margin` — including a
shorthand, since `margin: 0` resets the horizontal axis too.

Two other edge bugs shared a cause worth remembering:

- `input, textarea, select { width: 100% }` also hit **checkboxes and radios**.
  A checkbox stretched to the width of its form pushes its own label past the
  column edge (a measured 7px overflow on the "Clear chat history" row). Sized
  controls only now.
- `.rail-item a` styled a descendant that the markup never emits —
  `campaign_rail_html` writes `<a class="rail-item">`. Padding, hover and the
  active highlight were all dropped silently, and the campaign name sat 1px
  from the rail's border. **A selector that matches nothing fails quietly;
  assert the selector against the markup.**

## Fragment navigation, and why two `data-` attributes are load-bearing

Moving between a campaign, its comparison table and its clips swaps only the
context column; the chat panel is never unmounted, so a half-typed message and
the provider banner both survive. Rail links are deliberately **outside** the
enhanced region — a different campaign is a different conversation, and it gets
a full navigation.

The divergence risk is closed structurally, not by discipline.
`_workspace_response()` builds the context column **once**: a full load
interpolates that string into `workspace.html`, and `?fragment=1` returns the
same string with nothing around it. There is no second rendering that could
drift, and tests assert byte-identity for all three views plus the isolated
compliance panel.

- **`data-workspace-class`** exists because of a bug that no test could have
  found. The grid variant (`compare-workspace`, which is wider) lives on the
  `.workspace` div — *outside* the context column — so a fragment could not
  carry it structurally. Swapping into compare kept the clip view's narrower
  grid and clipped the signal table at `SCENE_DENSIT…`. The same URL rendered
  differently depending on how you arrived, which is exactly what pushing the
  real URL promises will not happen. The fragment now declares its grid variant
  and the swap applies it; a test asserts the declared class is the one the
  full page actually puts on `.workspace`.
- **`data-chat-ready`** lets the swap detect a chat-availability mismatch and
  fall back to a full navigation rather than leaving a stale panel.

Every failure path — non-2xx, network error, non-HTML body, missing container,
chat mismatch — ends in `window.location.href = href`. `preventDefault` fires
only *after* the target is recognised, so an unrecognised link is never
swallowed. `replaceState` is banned by test: history is only ever pushed, since
a replaced entry is a back button that does not go back.

## The wordmark

Inline SVG, `fill="currentColor"`, 5×7 pixel-brick letterforms drawn for this
tool. Each brick is 3.5 units in a 4-unit cell, so there is a mortar gap that
opens up as the mark scales. `viewBox="0 0 296 28"`, rendered at 22px in the
topbar.

The alternatives were both ruled out by constraints this project already had:
a pixel web font (Press Start 2P and friends) is a network fetch and the tool
is deliberately offline; a raster logo could not be recoloured, and every other
bit of ink here is a token. Inline rather than `<img src=…>` because an SVG
loaded as an image cannot inherit `currentColor` from its host. The SVG is
`aria-hidden`; the link's accessible name is a `.visually-hidden` span.

## Motion

170ms, one easing curve, on the things you press: buttons, tabs, rail items,
candidate cards. Buttons/tabs/rail items take a 1–2px press travel.

**Compliance state never animates.** Verdict pills, the report table, the
pinned panel and the rollup counts change instantly. A verdict that fades in is
a verdict that arrives late, and anything that softens a FAIL is the one thing
this UI must not do. There is an unconditional freeze rule naming every one of
those selectors, placed after every transition in the file, and a test that
fails if any animated rule's selector touches one of them.

Note what the cards get: candidate and campaign cards **carry** compliance
badges, so they never move. They take the hard offset shadow only — the text
you are reading stays exactly where it was. The existing
`prefers-reduced-motion` block still sits last and turns all of it off.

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

Layout and motion:

| token | value | role |
|---|---|---|
| `--gutter` | `24px` | the ONE horizontal inset inside a column |
| `--rail-w` | `206px` | narrow campaign rail |
| `--topbar-h` | `44px` | sticky offset for the chat column |
| `--chrome-h` | `88px` | topbar + footer; the chat column's height budget |
| `--chat-measure` | `700px` | chat content stops widening past this |
| `--speed` | `170ms` | one interaction duration, 150–250ms band |
| `--ease` | `cubic-bezier(.2,.7,.3,1)` | one curve |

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

CSS cannot be reviewed by reading it. Screenshot before claiming it works.
Playwright against the running dev server, with two throwaway scripts:

```bash
npx playwright install chromium
node shot.mjs ./after      # every page, plus hover/press states and each tab
node overflow.mjs          # edge/overflow check; exits non-zero on any hit
```

`overflow.mjs` measures two things and **exits non-zero**, so it is a check and
not a report:

1. horizontal overflow of anything that is not a scroll container;
2. any text run sitting within 5px of the edge of its enclosing panel — where
   "panel" is the nearest ancestor with a border *or* an opaque background.

Both halves of that were wrong on the first attempt and both were caught by
mutation-testing the checker (re-introduce each fixed bug via injected CSS,
confirm it still reports):

- measuring `el.getClientRects()` instead of a `Range` over the text nodes
  compares an element's border box against itself — 116 false positives, zero
  real ones;
- looking only for a **border** walked straight past the chat column, whose
  divider is drawn on its neighbour. Hence "border *or* opaque background".

Bugs that were only ever visible in a screenshot, and passed every test:
the footer stranded mid-viewport on short pages (fixed with a flex-column
body), the lime rail above, the boundary sentence running into the chat
column's border, and the rail's lost padding.
