"""Server-rendered web dashboard: campaign list, intake, clip review, chat.

Mounted into `clipper/server.py` as an `APIRouter` so the frozen chat contract
and the UI stay in separate files:

    from .dashboard import router as dashboard_router
    app.include_router(dashboard_router)

Everything the UI shows about compliance is a **read-only pass-through** of what
`tools.check_requirement_compliance` (which wraps `compliance.check_compliance`)
returned. Per-element status is rendered verbatim as PASS / FAIL / MANUAL, and
MANUAL is never styled, grouped or summarised as a pass -- that conflation is
the exact bug the tri-state exists to prevent.

What this module deliberately does NOT have, permanently:

* no post / submit / upload / schedule affordance of any kind, not even a
  disabled stub. Posting happens off this tool, by hand, after the user has
  watched the clip.
* no fetching, scraping or sourcing of footage. Intake takes a path to a file
  that is already on this machine and nothing else; anything that looks like a
  URL is refused.
* no auto-ticking of the Global Campaign Requirements checklist. Those boxes
  are plain, always start unticked, and are never inferred from a compliance
  result.

Layout: a persistent left rail of campaigns, a centre column that is the CHAT
panel, and a right context column holding everything else. Two structural rules
hold the safety properties in place across that layout:

* the chat panel is `_chat_sidebar_html()` re-placed, not rewritten. It keeps
  `class="sidebar"` and `data-campaign-id` (app.js's bootstrap selector) and it
  keeps `#provider-banner` INSIDE itself. `renderProvider()` returns silently
  when that element is missing, so moving the banner into shared chrome would
  turn provider-fallback reporting off with no error anywhere -- a silent
  downgrade inside the mechanism built to make downgrades visible.
* anything that can carry a FAIL / MANUAL / UNVERIFIED state is PINNED above
  the tab strip, never tabbed: the compliance panel on a clip, and the rollup
  counts on both workspaces. Tabs only ever hold panels that cannot express a
  failing verdict. Every tab panel is server-rendered into the same response;
  switching tabs is a class swap, never a fetch, so no verdict is ever
  re-rendered client-side from anything but what the server sent.

Design notes:

* No Jinja2 and no python-multipart, so the UI adds zero dependencies. Page
  shells are `string.Template` files under `webui/templates/`; the dynamic
  fragments are built here with `html.escape`. Forms post
  `application/x-www-form-urlencoded`, which Starlette parses natively.
* The rail is names only. It deliberately does NOT call
  `campaign_view_cached`: that runs `check_requirement_compliance` (an ffprobe
  per clip), and putting it in chrome would make every page load pay the list
  page's cost. The cross-campaign rollup stays on `/ui/campaigns`.
* `candidates.json` is only ever read through `report.read_candidates_json`,
  reached via `tools.CampaignSession`. There is no second reader here.
* Compliance verdicts on the *list* page are memoised against a stat
  fingerprint of the campaign (brief, candidates, clip state, every clip file)
  because each verdict re-probes a file with ffprobe. Any change to any of
  those inputs invalidates the entry, and `?refresh=1` bypasses it entirely.
  The clip review page never uses the cache.
"""

from __future__ import annotations

import html
import json
import re
import shutil
import string
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from . import fetch, llm_client, post_caption, recycle, research
from .brief import parse_brief
from .compliance import Status
from .errors import BriefError
from .media import ffprobe_path
from .requirements_config import load_global_requirements, manual_checklist
from .tools import CampaignSession, ToolError, ToolResult

router = APIRouter()

_WEBUI = Path(__file__).resolve().parent / "webui"
_TEMPLATES = _WEBUI / "templates"
_STATIC = _WEBUI / "static"

# Tests point this at a temp tree. None means "whatever llm_client resolved",
# so the UI and the chat endpoint can never disagree about where campaigns are.
CAMPAIGNS_DIR_OVERRIDE: Optional[Path] = None

REVIEW_MARKS_NAME = "review_marks.json"
_MARKS_FORMAT_VERSION = 1
_VALID_MARKS = {"none", "approved", "rejected"}

_CLIP_ID_RE = re.compile(r"^candidate_[0-9]{2,3}$")
_STATIC_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_URLISH_RE = re.compile(r"^[a-z][a-z0-9+.-]*://|^www\.", re.IGNORECASE)
# The exact label _field("Source footage file(s)", ...) writes in _brief_markdown.
# Used by _add_sources_to_brief for a TARGETED line edit -- see that function's
# docstring for why the whole file is never regenerated.
_SOURCE_LINE_RE = re.compile(r"^- \*\*Source footage file\(s\):\*\* .*$", re.MULTILINE)

_MEDIA_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}

# --------------------------------------------------------------------------
# Wording. These strings are duplicated verbatim in webui/static/app.js, which
# renders the same verdicts for chat responses client-side. tests/test_dashboard.py
# asserts the two copies match -- if you edit one, edit the other.
# --------------------------------------------------------------------------

ENTRY_STATUS_LABELS = {
    "clean": "No verified violations",
    "violations": "VIOLATES the brief",
    "unverified": "UNVERIFIED - not a pass",
}
ELEMENT_STATUS_LABELS = {
    "PASS": "PASS",
    "FAIL": "FAIL",
    "MANUAL": "MANUAL",
}
MANUAL_LEGEND = (
    "MANUAL is not a pass. It means the file cannot answer this and you have to "
    "confirm it yourself before you post."
)
AFTER_TOOL_FAILED_LABEL = (
    "EDIT REPORTED FAILURE - the clip file may have changed anyway. Needs your eyes."
)
PARTIAL_NOTICE = (
    "This turn failed AFTER edits had already been written to disk. Nothing was "
    "rolled back. The verdicts below are real."
)
UNVERIFIED_NOTICE = (
    "Compliance could NOT be checked for this clip. Treat it as unknown, never "
    "as a pass."
)
# The chat contract's alarm state: `compliance_complete: false` means an edit
# EXECUTED and its Python verdict is missing. Read from the response, never
# inferred by correlating compliance[] against tool_calls[].mutating.
COMPLIANCE_INCOMPLETE_NOTICE = (
    "An edit ran but no compliance verdict came back. Treat this clip as "
    "unchecked, not as a pass."
)
PROSE_DISCLAIMER = (
    "Model prose. Not a compliance verdict - the verdicts below come from the "
    "deterministic Python check."
)


# --------------------------------------------------------------------------
# Plumbing
# --------------------------------------------------------------------------


def campaigns_dir() -> Path:
    """Where campaigns live. Resolved late so a test override is honoured."""
    if CAMPAIGNS_DIR_OVERRIDE is not None:
        return Path(CAMPAIGNS_DIR_OVERRIDE)
    return llm_client.DEFAULT_CAMPAIGNS_DIR


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


_template_cache: dict[str, string.Template] = {}


def render(template_name: str, /, **values: Any) -> str:
    # Positional-only: templates have a `${name}` placeholder of their own.
    tpl = _template_cache.get(template_name)
    if tpl is None:
        tpl = string.Template((_TEMPLATES / template_name).read_text(encoding="utf-8"))
        _template_cache[template_name] = tpl
    return tpl.safe_substitute(values)


def page(
    title: str,
    body: str,
    *,
    banners: str = "",
    nav: str = "",
    status: int = 200,
    wide: bool = False,
    rail: Optional[str] = None,
) -> HTMLResponse:
    """Wrap a body in the shell.

    `rail=None` means "build the default rail with nothing marked active".
    Deliberately not `rail=""`: a call site that forgets the argument then still
    gets a working rail, and `${rail}` can never survive `safe_substitute` as a
    literal on a served page.
    """
    if rail is None:
        rail = campaign_rail_html("")
    html_text = render(
        "base.html",
        title=esc(title),
        body=body,
        banners=banners,
        nav=nav,
        rail=rail,
        main_class="main wide" if wide else "main",
    )
    # This tool has changed its own JS/HTML repeatedly across a single dev
    # session, and a browser that heuristically caches a page or (worse) an
    # old app.js against fresh markup produces exactly the failure mode that
    # is hardest to diagnose: links render correctly but clicks do nothing,
    # because the JS handling them is stale. A single-user local tool has
    # nothing to gain from caching and everything to lose from staleness bugs
    # that look like broken functionality.
    return HTMLResponse(
        html_text, status_code=status, headers={"Cache-Control": "no-store"}
    )


def error_page(status: int, heading: str, detail: str, *, hint: str = "") -> HTMLResponse:
    body = (
        f'<section class="card error-card"><h1>{esc(heading)}</h1>'
        f"<p>{esc(detail)}</p>"
        + (f'<p class="hint">{esc(hint)}</p>' if hint else "")
        + '<p><a class="btn" href="/ui/campaigns">Back to campaigns</a></p></section>'
    )
    return page(heading, body, status=status)


def _env_banners() -> str:
    """Environment problems that would otherwise show up as confusing verdicts."""
    out = []
    if ffprobe_path() is None:
        out.append(
            _banner(
                "warn",
                "ffprobe is not on PATH, so clips cannot be probed. Every compliance "
                "check will report the clip file as unreadable until you install "
                "ffmpeg. That is the checker being honest, not a passing clip.",
            )
        )
    return "".join(out)


def _banner(kind: str, text: str) -> str:
    return f'<div class="banner banner-{esc(kind)}">{esc(text)}</div>'


async def form_values(request: Request) -> dict[str, str]:
    """Parse an urlencoded form body.

    Deliberately hand-rolled: Starlette's `request.form()` asserts that
    `python-multipart` is installed even for `application/x-www-form-urlencoded`,
    and the UI is not worth a new dependency. There are no file uploads here --
    intake takes a *path* to footage that is already on this machine, so there
    is nothing multipart to parse.
    """
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype and ctype != "application/x-www-form-urlencoded":
        return {}
    raw = await request.body()
    pairs = urllib.parse.parse_qsl(
        raw.decode("utf-8", errors="replace"), keep_blank_values=True
    )
    return {key: value for key, value in pairs}


# --------------------------------------------------------------------------
# Campaign resolution
# --------------------------------------------------------------------------


def resolve_campaign(campaign_id: str) -> Path:
    """Validate an id with the same rules the frozen chat contract uses."""
    return llm_client.resolve_campaign_dir(campaign_id, campaigns_dir=campaigns_dir())


def discover() -> list[Path]:
    root = campaigns_dir()
    if not root.is_dir():
        return []
    return [
        child
        for child in sorted(root.iterdir())
        if child.is_dir()
        and not child.name.startswith((".", "_"))
        and (child / "brief.md").is_file()
    ]


def open_session(campaign_dir: Path) -> tuple[Optional[CampaignSession], str]:
    """(session, why_not). A campaign with a broken brief has no session."""
    try:
        return CampaignSession(campaign_dir), ""
    except ToolError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - a broken campaign must not 500 the list
        return None, f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------
# The left rail -- persistent chrome on every page
# --------------------------------------------------------------------------

# Display names only, keyed on brief.md's own stat fingerprint. This exists
# because nothing else gives a campaign's NAME without paying for its verdicts:
# build_campaign_view runs check_requirement_compliance (ffprobe) per clip, and
# the rail is rendered on every single page.
_rail_name_cache: dict[str, tuple[Any, str]] = {}


def _campaign_display_name(campaign_dir: Path) -> str:
    brief_path = campaign_dir / "brief.md"
    try:
        st = brief_path.stat()
        stamp: Any = (st.st_mtime_ns, st.st_size)
    except OSError:
        return campaign_dir.name

    key = str(campaign_dir)
    cached = _rail_name_cache.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]

    name = campaign_dir.name
    try:
        brief, _ = parse_brief(campaign_dir)
        if brief is not None and brief.campaign_name:
            name = brief.campaign_name
    except Exception:  # noqa: BLE001 - a broken brief must not 500 every page
        name = campaign_dir.name
    _rail_name_cache[key] = (stamp, name)
    return name


def campaign_rail_html(active_id: str = "") -> str:
    """The campaign list that sits beside every page.

    Names only, on purpose. No compliance badge appears here: a rolled-up badge
    in permanent chrome is how MANUAL ends up reading as a pass, and each real
    verdict costs an ffprobe per clip. The cross-campaign rollup lives on
    `/ui/campaigns`, which says so.

    Never raises. This renders inside error pages too, including ones whose
    campaign id does not resolve, so a broken campaign folder must not be able
    to turn a clean 404 into a 500.
    """
    try:
        dirs = discover()
    except Exception:  # noqa: BLE001
        dirs = []

    items = []
    for child in dirs:
        campaign_id = child.name
        try:
            name = _campaign_display_name(child)
            # One stat, and a statement about FILES -- not a compliance claim.
            has_candidates = (child / "output" / "candidates.json").is_file()
        except Exception:  # noqa: BLE001
            name, has_candidates = campaign_id, True
        active = campaign_id == active_id
        items.append(
            f'<a class="rail-item{" active" if active else ""}" '
            + ('aria-current="page" ' if active else "")
            + f'href="/ui/campaigns/{esc(campaign_id)}">'
            f'<span class="rail-name">{esc(name)}</span>'
            f'<span class="rail-id mono">{esc(campaign_id)}</span>'
            + (
                ""
                if has_candidates
                else '<span class="rail-note">no candidates yet</span>'
            )
            + "</a>"
        )

    listing = "".join(items) or '<p class="empty rail-empty">No campaigns yet.</p>'
    return (
        '<div class="rail-head">'
        '<a class="btn rail-new" href="/ui/campaigns/new">+ New campaign</a>'
        '<a class="rail-all" href="/ui/campaigns">All campaigns &amp; status</a>'
        "</div>"
        f'<nav class="rail-list">{listing}</nav>'
        '<p class="rail-foot hint">Names only. Compliance is not summarised here '
        "&mdash; open a campaign, or use &ldquo;All campaigns &amp; status&rdquo;, "
        "so a badge in the chrome can never stand in for a real verdict. "
        "&ldquo;no candidates yet&rdquo; is a fact about files on disk, not a "
        "compliance result.</p>"
    )


# --------------------------------------------------------------------------
# Review marks -- the user's own tracking, and nothing more
# --------------------------------------------------------------------------


def marks_path(campaign_dir: Path) -> Path:
    return campaign_dir / "output" / REVIEW_MARKS_NAME


def load_marks(campaign_dir: Path) -> dict[str, dict]:
    path = marks_path(campaign_dir)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if payload.get("format_version") != _MARKS_FORMAT_VERSION:
        return {}
    marks = payload.get("marks")
    return marks if isinstance(marks, dict) else {}


def save_mark(campaign_dir: Path, clip_id: str, mark: str, note: str = "") -> None:
    """Record the user's own review note. Local file; notifies nobody."""
    if mark not in _VALID_MARKS:
        raise ValueError(f"unknown mark {mark!r}")
    marks = load_marks(campaign_dir)
    if mark == "none":
        marks.pop(clip_id, None)
    else:
        marks[clip_id] = {
            "mark": mark,
            "note": note[:500],
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
    path = marks_path(campaign_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(
            {
                "format_version": _MARKS_FORMAT_VERSION,
                "note": (
                    "Your own review tracking. Nothing here is submitted, posted or "
                    "sent anywhere."
                ),
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "marks": marks,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    tmp.replace(path)


# --------------------------------------------------------------------------
# Views over a campaign
# --------------------------------------------------------------------------


@dataclass
class ClipView:
    clip_id: str
    rendered: bool
    clip_path: Path
    # Straight from check_requirement_compliance. `report` is None when the
    # check could not run at all -- unknown, never a pass.
    check_ok: bool
    check_message: str
    # The verdict, minted through the CHAT CONTRACT'S OWN type. `status` and
    # `report` are formally coupled -- clean/violations always carries a report,
    # unverified never does -- and ComplianceEntry.__post_init__ refuses to
    # build either half of that disagreement. Holding the entry (rather than a
    # loose report dict plus a separately-computed status) is what stops this
    # module drifting back into emitting a "VIOLATES" badge with a null report.
    compliance: llm_client.ComplianceEntry
    manual_items: list[str] = field(default_factory=list)
    quality: Optional[dict] = None
    revision: int = 0
    settings: str = ""
    # Accumulated edit state (clip_state.json), verbatim.
    edit: Optional[dict] = None
    history: list[dict] = field(default_factory=list)
    # Candidate provenance, via report.read_candidates_json.
    start: float = 0.0
    end: float = 0.0
    source: str = ""
    score: float = 0.0
    signal_scores: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    adjustments: list[str] = field(default_factory=list)
    transcript_text: str = ""
    mark: Optional[dict] = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    # `report`, `violations` and `entry_status` are READ OFF the one entry
    # rather than stored beside it, so no render path (list page, review page,
    # or the live-refresh JSON) can show a badge that disagrees with its own
    # detail block. They are properties, not fields: there is no way to set one
    # of the three and leave the others behind.

    @property
    def report(self) -> Optional[dict]:
        """Verbatim ComplianceReport dict, or None when the check produced none."""
        return self.compliance.report

    @property
    def violations(self) -> list[str]:
        return list(self.compliance.violations)

    @property
    def entry_status(self) -> str:
        """Same closed set the chat contract uses for `compliance[].status`."""
        return self.compliance.status


@dataclass
class CampaignView:
    campaign_id: str
    campaign_dir: Path
    name: str
    ready: bool
    problem: str = ""
    target_platforms: list[str] = field(default_factory=list)
    required: dict = field(default_factory=dict)
    issues: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    clips: list[ClipView] = field(default_factory=list)

    @property
    def rendered_count(self) -> int:
        return sum(1 for c in self.clips if c.rendered)

    @property
    def violating(self) -> list[ClipView]:
        return [c for c in self.clips if c.entry_status == "violations"]

    @property
    def unverified(self) -> list[ClipView]:
        return [c for c in self.clips if c.entry_status == "unverified"]

    @property
    def manual_outstanding(self) -> int:
        return sum(len(c.manual_items) for c in self.clips)


def _brief_summary(session: CampaignSession) -> dict:
    req = session.brief.required
    return {
        "Aspect ratio": str(req.aspect_ratio),
        "Duration": str(req.duration),
        "Audio": (
            "source audio"
            if req.use_source_audio
            else (req.audio_file.name if req.audio_file else "REQUIRED, unresolved")
        ),
        "On-screen text": req.on_screen_text or "(none specified)",
        "Hashtags / mentions": " ".join(req.hashtags + req.mentions) or "(none specified)",
        "Other REQUIRED items": "; ".join(req.other) or "(none)",
    }


def _compliance_entry(result: ToolResult, clip_id: str) -> llm_client.ComplianceEntry:
    """One clip's verdict, built by the chat contract's own factory.

    Deliberately not hand-constructed here. `ComplianceEntry.from_tool_result`
    is the single place a clean/violations entry is minted, and it degrades a
    missing report to `unverified` instead of raising -- so a check that came
    back without a report reads as UNKNOWN, never as clean, on this path too.
    """
    entry = llm_client.ComplianceEntry.from_tool_result(
        result, after_tool="", fallback_clip_id=clip_id
    )
    # The tool failing (an unrendered clip, an ffprobe that blew up) does not
    # make the verdict fake, and it does not make it a pass either -- it is
    # already `unverified` above, because a failed check returns no report.
    entry.after_tool_ok = result.ok
    if entry.status == "unverified" and not result.ok and result.message:
        # The real reason ("has not been rendered yet") beats the factory's
        # generic wording. Still unverified either way.
        entry.error = result.message
    return entry


def _clip_view(session: CampaignSession, clip_id: str, marks: dict) -> ClipView:
    candidate = session.candidates[clip_id]
    clip_path = session.clip_path(clip_id)
    edit = session.state.get(clip_id)

    # The tools.py wrapper, not compliance.check_compliance directly, so the
    # renderer's claims are threaded in the same way every other caller gets.
    result: ToolResult = session.check_requirement_compliance(clip_id)

    data = result.data or {}
    return ClipView(
        clip_id=clip_id,
        rendered=clip_path.is_file(),
        clip_path=clip_path,
        check_ok=result.ok,
        check_message=result.message,
        compliance=_compliance_entry(result, clip_id),
        manual_items=list(data.get("manual_items") or []),
        quality=data.get("quality"),
        revision=int(data.get("revision") or (edit.revision if edit else 0)),
        settings=data.get("settings")
        or (edit.describe() if edit else "unedited (as generated)"),
        edit=edit.to_dict() if edit else None,
        history=[h.to_dict() for h in edit.history] if edit else [],
        start=edit.start if edit else candidate.segment.start,
        end=edit.end if edit else candidate.segment.end,
        source=Path(candidate.source).name,
        score=candidate.score,
        signal_scores=dict(candidate.signal_scores),
        reasons=list(candidate.reasons),
        adjustments=list(candidate.adjustments),
        transcript_text=candidate.transcript_text,
        mark=marks.get(clip_id),
    )


def build_campaign_view(campaign_dir: Path, *, clip_ids: Optional[list[str]] = None) -> CampaignView:
    campaign_id = campaign_dir.name
    session, problem = open_session(campaign_dir)
    if session is None:
        name = campaign_id
        try:
            brief, _ = parse_brief(campaign_dir)
            if brief is not None:
                name = brief.campaign_name
        except Exception:  # noqa: BLE001 - the name is cosmetic; the problem is above
            pass
        return CampaignView(
            campaign_id=campaign_id,
            campaign_dir=campaign_dir,
            name=name,
            ready=False,
            problem=problem,
        )

    marks = load_marks(campaign_dir)
    wanted = clip_ids if clip_ids is not None else sorted(session.candidates)
    clips = [_clip_view(session, cid, marks) for cid in wanted if cid in session.candidates]

    return CampaignView(
        campaign_id=campaign_id,
        campaign_dir=campaign_dir,
        name=session.brief.campaign_name,
        ready=True,
        target_platforms=list(session.brief.target_platforms),
        required=_brief_summary(session),
        issues=[
            {"level": i.level, "field": i.field, "message": i.message, "hint": i.hint}
            for i in session.issues
        ],
        notes=list(session.notes),
        clips=clips,
    )


# --------------------------------------------------------------------------
# List-page memoisation
# --------------------------------------------------------------------------

_rollup_cache: dict[str, tuple[Any, CampaignView]] = {}


def _fingerprint(campaign_dir: Path) -> tuple:
    """Every input that can change a verdict, as cheap stat calls."""
    parts: list[Any] = []
    watched = [
        campaign_dir / "brief.md",
        campaign_dir / "platform.txt",
        campaign_dir / "output" / "candidates.json",
        campaign_dir / "output" / "clip_state.json",
        campaign_dir / "output" / REVIEW_MARKS_NAME,
    ]
    clips_dir = campaign_dir / "output" / "clips"
    if clips_dir.is_dir():
        watched.extend(sorted(clips_dir.glob("*.mp4")))
    for path in watched:
        try:
            st = path.stat()
            parts.append((path.name, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append((path.name, None, None))
    return tuple(parts)


def campaign_view_cached(campaign_dir: Path, *, refresh: bool = False) -> CampaignView:
    key = str(campaign_dir)
    fingerprint = _fingerprint(campaign_dir)
    if not refresh:
        cached = _rollup_cache.get(key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    view = build_campaign_view(campaign_dir)
    _rollup_cache[key] = (fingerprint, view)
    return view


# --------------------------------------------------------------------------
# Compliance HTML. Mirrored in webui/static/app.js for chat responses.
# --------------------------------------------------------------------------


def element_status_class(status: str) -> str:
    return {
        "PASS": "st-pass",
        "FAIL": "st-fail",
        "MANUAL": "st-manual",
    }.get(str(status), "st-unknown")


def entry_status_class(status: str) -> str:
    return {
        "clean": "es-clean",
        "violations": "es-violations",
        "unverified": "es-unverified",
    }.get(str(status), "es-unverified")


def render_report(report: Optional[dict], *, error: str = "") -> str:
    """The compliance report, verbatim. MANUAL rows are never dressed as passes."""
    if not report:
        return (
            '<div class="report report-unverified">'
            f'<p class="unverified">{esc(UNVERIFIED_NOTICE)}</p>'
            + (f'<p class="mono">{esc(error)}</p>' if error else "")
            + "</div>"
        )

    results = report.get("results") or []
    rows = []
    for item in results:
        status = str(item.get("status", ""))
        rows.append(
            "<tr>"
            f'<td><span class="pill {element_status_class(status)}">'
            f"{esc(ELEMENT_STATUS_LABELS.get(status, status))}</span></td>"
            f'<td class="element">{esc(item.get("element", ""))}</td>'
            f'<td class="detail">{esc(item.get("detail", ""))}'
            + (
                f'<div class="action">&rarr; {esc(item.get("action"))}</div>'
                if item.get("action")
                else ""
            )
            + "</td></tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="3">No elements were checked.</td></tr>')

    compliant = report.get("compliant")
    verdict = (
        "No verified violations"
        if compliant
        else "VIOLATES at least one REQUIRED element"
    )
    verdict_class = "es-clean" if compliant else "es-violations"

    return (
        '<div class="report">'
        f'<p class="verdict"><span class="pill {verdict_class}">{esc(verdict)}</span>'
        f'<span class="summary">{esc(report.get("summary", ""))}</span></p>'
        '<table class="report-table">'
        "<thead><tr><th>Status</th><th>Element</th><th>Detail</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        f'<p class="legend">{esc(MANUAL_LEGEND)}</p>'
        f'<p class="clip-path mono">{esc(report.get("clip", ""))}</p>'
        "</div>"
    )


def render_clip_compliance(clip: ClipView) -> str:
    status = clip.entry_status
    head = (
        f'<p class="entry-status"><span class="pill {entry_status_class(status)}">'
        f"{esc(ENTRY_STATUS_LABELS[status])}</span></p>"
    )
    failed = (
        f'<p class="banner banner-danger">{esc(AFTER_TOOL_FAILED_LABEL)}</p>'
        if not clip.check_ok and clip.rendered
        else ""
    )
    message = f'<p class="check-message">{esc(clip.check_message)}</p>'
    return head + failed + message + render_report(
        clip.report, error="" if clip.check_ok else clip.check_message
    )


# --------------------------------------------------------------------------
# Fragments
# --------------------------------------------------------------------------


def _manual_checklist_html() -> str:
    reqs, _warnings = load_global_requirements()
    items = []
    for req in manual_checklist(reqs):
        # No `checked` attribute, ever. Not from compliance, not from storage.
        items.append(
            '<li><label><input type="checkbox">'
            f"<span><strong>{esc(req.title)}</strong> &mdash; {esc(req.detail)}"
            + (f'<em class="note"> {esc(req.manual_note)}</em>' if req.manual_note else "")
            + (
                f' <a href="{esc(req.reference_url)}" rel="noreferrer">reference</a>'
                if req.reference_url
                else ""
            )
            + "</span></label></li>"
        )
    return (
        '<section class="card checklist">'
        "<h2>Global Campaign Requirements &mdash; pre-submission checklist</h2>"
        '<p class="hint">These are yours to confirm by hand. Nothing here is ever '
        "ticked for you, inferred from a compliance result, or remembered between "
        "page loads &mdash; confirming each one yourself is the point.</p>"
        f"<ul>{''.join(items)}</ul></section>"
    )


def _tabs_html(group: str, items: list[tuple[str, str, str]]) -> tuple[str, str]:
    """(tab strip, panels) for a context column. First live item is active.

    `items` is (slug, label, panel_html); an empty panel_html drops the tab
    entirely rather than offering an empty one.

    NOTHING that can express a FAIL / MANUAL / UNVERIFIED verdict is ever passed
    in here. Those panels are pinned above the strip by the caller, because a
    tab is a collapsed panel by another name and hiding a failing element behind
    one by default is exactly what this UI must not do.
    """
    live = [(slug, label, body) for slug, label, body in items if body]
    if not live:
        return "", ""

    buttons, panels = [], []
    for index, (slug, label, body) in enumerate(live):
        panel_id = f"panel-{group}-{slug}"
        active = " active" if index == 0 else ""
        buttons.append(
            f'<button type="button" class="tab{active}" role="tab" '
            f'aria-selected="{"true" if index == 0 else "false"}" '
            f'aria-controls="{panel_id}" data-tab-target="{panel_id}">'
            f"{esc(label)}</button>"
        )
        panels.append(
            f'<section class="tab-panel{active}" id="{panel_id}" role="tabpanel">'
            f"{body}</section>"
        )
    return (
        f'<div class="tabs" data-tabs="{esc(group)}" role="tablist">'
        f'{"".join(buttons)}</div>',
        f'<div class="tab-panels">{"".join(panels)}</div>',
    )


def _workspace_response(
    *,
    title: str,
    head: str,
    chat: str,
    rail: str,
    pinned: str = "",
    tabs: str = "",
    panels: str = "",
    chat_ready: bool = True,
    workspace_class: str = "",
    fragment: bool = False,
    banners: str = "",
) -> HTMLResponse:
    """A workspace, whole or as just its context column.

    The context column is built exactly ONCE here. A full page load
    interpolates that string into `workspace.html`; a `?fragment=1` request
    returns the very same string with nothing around it. There is therefore no
    second rendering that could disagree about the compliance HTML it carries
    -- building the fragment a separate way is precisely how a MANUAL row would
    end up drawn differently on the swapped-in copy.

    The fragment path deliberately skips `page()`: no shell, no rail, no chat
    column. What the browser already has for those stays exactly as it is,
    which is the point -- the chat panel is never unmounted, so
    `#provider-banner` and everything `initChat()` wired to it survive.

    Three data attributes carry what the fragment cannot carry structurally,
    because they belong to elements OUTSIDE the context column:

    * `data-page-title`  -- the document title, so a swap does not leave a
      stale one beside a URL that has moved on.
    * `data-chat-ready`  -- whether a composer belongs on this page at all. A
      swap that finds a mismatch falls back to a full navigation rather than
      leaving a chat box over a campaign that answers 409.
    * `data-workspace-class` -- the grid variant, which lives on the .workspace
      element. Without it a swap into the comparison view kept the clip view's
      narrower column and clipped the signal table, so the same URL rendered
      differently depending on how you arrived. Found in a screenshot, not by
      a test.
    """
    context = (
        f'<header class="context-head" data-page-title="{esc(title)} - Clipper Agent" '
        f'data-chat-ready="{"1" if chat_ready else "0"}" '
        f'data-workspace-class="{esc(workspace_class)}">{head}</header>'
        + pinned
        + tabs
        + panels
    )
    if fragment:
        return HTMLResponse(context, headers={"Cache-Control": "no-store"})
    body = render(
        "workspace.html", workspace_class=workspace_class, chat=chat, context=context
    )
    return page(
        title, body, banners=banners + _env_banners(), nav=_nav("list"), rail=rail, wide=True
    )


def _campaign_badges_html(view: "CampaignView") -> str:
    """Campaign-level rollup pills. One source, used by the list page and the
    workspace head, so the two can never quote different numbers."""
    badges = [
        f'<span class="pill">{len(view.clips)} clip'
        f'{"" if len(view.clips) == 1 else "s"}</span>',
        f'<span class="pill">{view.rendered_count} rendered</span>',
    ]
    if view.violating:
        badges.append(f'<span class="pill st-fail">{len(view.violating)} violating</span>')
    if view.unverified:
        badges.append(
            f'<span class="pill st-unknown">{len(view.unverified)} unverified</span>'
        )
    if view.manual_outstanding:
        badges.append(
            f'<span class="pill st-manual">{view.manual_outstanding} manual '
            "to confirm</span>"
        )
    if view.clips and not view.violating and not view.unverified:
        badges.append('<span class="pill st-pass">no verified violations</span>')
    return "".join(badges)


def _clip_badges_html(clip: ClipView) -> str:
    """Clip-level pills. One source, used by the clip card and the clip
    workspace head -- the head copy is what keeps a failing state on screen
    whichever tab is open."""
    status = clip.entry_status
    badges = [
        f'<span class="pill {entry_status_class(status)}">'
        f"{esc(ENTRY_STATUS_LABELS[status])}</span>"
    ]
    if clip.violations:
        badges.append(f'<span class="pill st-fail">{len(clip.violations)} violated</span>')
    if clip.manual_items:
        badges.append(f'<span class="pill st-manual">{len(clip.manual_items)} manual</span>')
    if not clip.check_ok and clip.rendered:
        badges.append('<span class="pill st-fail">needs your eyes</span>')
    if not clip.rendered:
        badges.append('<span class="pill st-unknown">not rendered</span>')
    if clip.mark:
        badges.append(
            f'<span class="pill mark-{esc(clip.mark.get("mark", ""))}">'
            f'your note: {esc(clip.mark.get("mark", ""))}</span>'
        )
    return "".join(badges)


def _not_runnable_chat_html(campaign_dir: Path) -> str:
    """What sits where the composer would, on a campaign with no candidates.

    Deliberately NOT a disabled chat box: `/chat/{campaign_id}` answers 409
    campaign_not_runnable for this campaign, so a composer here could only ever
    fail on send. The step that actually comes next takes its place instead.
    """
    return (
        '<section class="card chat-placeholder">'
        "<h2>Refine by chat</h2>"
        '<p><span class="pill st-unknown">not ready</span></p>'
        "<p>There are no candidate clips in this campaign yet, so there is nothing "
        "to refine and nothing to check. This is the step that comes first.</p>"
        "<p>Candidate generation runs from the command line, deliberately &mdash; it "
        "is a long ffmpeg job and this server stays simple. Run:</p>"
        f'<pre class="cmd">python clipper.py run {esc(campaign_dir)}</pre>'
        "<p>then reload this page.</p>"
        '<p class="hint boundary">This tool never posts, submits, uploads or schedules '
        "anything. When a clip is right, you download it and post it yourself.</p>"
        "</section>"
    )


# Inline SVGs, `fill`/`stroke="currentColor"` -- same reasoning as the wordmark
# in base.html (see DESIGN-NOTES.md "The wordmark"): no web font, no raster
# image that could not be recoloured from CSS, inline rather than an <img> so
# it inherits currentColor from its host. A plain "+", drawn as one path so it
# reads clearly at 14px; a paperclip for "Add files", built from stroke
# segments rather than filled shapes because a clip is a bent wire, not a
# solid glyph.
_ICON_PLUS = (
    '<svg class="icon-plus" viewBox="0 0 16 16" aria-hidden="true" focusable="false">'
    '<path fill="currentColor" d="M7 0h2v7h7v2h-7v7h-2v-7h-7v-2h7z"/></svg>'
)
_ICON_PAPERCLIP = (
    '<svg class="icon-paperclip" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
    '<path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
    'stroke-linejoin="round" d="M21.44 11.05 12.25 20.24a6 6 0 0 1-8.49-8.49l9.19-9.19a4 '
    '4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>'
)


def _add_menu_html(campaign_id: str) -> str:
    """The "+" -> "Add files" entry point that adds REAL source footage to an
    EXISTING campaign, from inside the chat panel.

    This adds files to the CAMPAIGN (copied into its folder, and its brief.md's
    source list updated), not a reference attached to one chat turn -- see
    `_add_sources_to_brief`. It deliberately does not trigger candidate
    generation; the panel says so, and so does the redirect that follows a
    successful submit.

    Works with JavaScript OFF: the <form> here is a real form posting a real
    urlencoded body to a real `/ui/...` path, and nothing about its submission
    is intercepted anywhere in this codebase. The two-step reveal ("+" opens a
    menu; "Add files" opens the panel) is pure progressive disclosure -- the
    `<noscript>` override in base.html (same technique already used for the tab
    strip) forces both open, so with scripting off this collapses to a plain,
    always-visible "add files" section instead of becoming unreachable.
    """
    return (
        '<div class="add-menu" id="add-menu">'
        '<button type="button" class="add-toggle" id="add-toggle" '
        'aria-haspopup="true" aria-expanded="false" aria-controls="add-menu-panel">'
        f"{_ICON_PLUS}"
        '<span class="visually-hidden">Add to this campaign</span>'
        "</button>"
        '<div class="add-menu-panel" id="add-menu-panel">'
        '<button type="button" class="add-menu-item" id="add-files-toggle" '
        'aria-expanded="false" aria-controls="add-files-panel">'
        f'{_ICON_PAPERCLIP}<span>Add files</span></button>'
        '<div class="add-files-panel" id="add-files-panel">'
        '<p class="hint">Add source footage to this campaign &mdash; a local file '
        "is <strong>moved</strong> into this folder and a campaign asset link "
        "downloads into it, exactly like intake, so you are never left with a "
        "duplicate in Downloads. Video-platform links are refused. "
        "This does NOT run candidate generation: "
        f'run <code>python clipper.py run {esc(campaign_id)}</code> yourself '
        "afterward to have this new footage considered.</p>"
        f'<form class="add-files-form" method="post" '
        f'action="/ui/campaigns/{esc(campaign_id)}/sources">'
        '<label for="add-files-input">Local file path(s), or campaign asset '
        "link(s), one per line</label>"
        '<textarea id="add-files-input" name="source_files" rows="3" required '
        'placeholder="C:\\path\\to\\new_clip.mp4"></textarea>'
        '<label class="keep-original"><input type="checkbox" name="keep_original" '
        'value="yes"> Keep the file where it is (copy instead of move)</label>'
        '<button type="submit">Add to campaign</button>'
        "</form></div></div></div>"
    )


def _chat_sidebar_html(campaign_id: str, clip_id: str = "") -> str:
    # NAME AND INNER MARKUP ARE LOAD-BEARING. `class="sidebar"` +
    # `data-campaign-id` is app.js's bootstrap selector, and every id below is
    # read by initChat()/renderProvider(). In particular #provider-banner must
    # stay INSIDE this element: renderProvider() returns silently if it cannot
    # find it, so hoisting the banner into shared chrome would switch
    # provider-fallback reporting off without erroring anywhere.
    return (
        f'<aside class="sidebar chat-panel" id="chat" '
        f'data-campaign-id="{esc(campaign_id)}" '
        f'data-clip-id="{esc(clip_id)}">'
        "<h2>Refine by chat</h2>"
        '<p class="hint">Ask for an edit in plain language. Every edit is re-rendered '
        "from the original source footage, then re-checked by deterministic Python. "
        "The verdicts below come from that check, not from what the model says.</p>"
        f"{_add_menu_html(campaign_id)}"
        '<div class="provider-banner" id="provider-banner"></div>'
        '<div class="turns" id="turns"></div>'
        '<form class="chat-form" id="chat-form">'
        '<textarea id="chat-message" rows="3" placeholder="e.g. make candidate_01 a '
        'bit tighter" required></textarea>'
        # "Clear chat history", never "reset": the endpoint clears this
        # campaign's CHAT HISTORY and nothing else. "transcript" means the
        # faster-whisper SPEECH transcript everywhere else in this codebase, and
        # nothing behind this box can delete one -- so the box must not imply it
        # might. The id is read by app.js as "#chat-reset-history".
        '<label class="reset"><input type="checkbox" id="chat-reset-history"> '
        "Clear chat history &mdash; starts a fresh conversation for this "
        "campaign. Does not touch your clips, renders or speech transcripts."
        "</label>"
        # Model picker and Send share one right-aligned footer row: the choice
        # applies to the turn you are about to send, so it belongs beside the
        # button that sends it, not up in the panel header.
        '<div class="chat-actions">'
        f"{_model_picker_html()}"
        '<button type="submit" id="chat-send">Send</button>'
        "</div>"
        "</form>"
        '<p class="hint boundary">This tool never posts, submits, uploads or schedules '
        "anything. When a clip is right, you download it and post it yourself.</p>"
        "</aside>"
    )


def _folder_summary(root: Path) -> tuple[int, int]:
    """(file count, total bytes) under `root`. Symlinks are counted, not followed."""
    count = 0
    total = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        count += 1
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return count, total


def _human_size(n: int) -> str:
    step = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if step < 1024 or unit == "GB":
            return f"{step:.0f} {unit}" if unit == "B" else f"{step:.1f} {unit}"
        step /= 1024
    return f"{step:.1f} GB"


def _source_files(campaign_dir: Path) -> list[Path]:
    """Media the USER put here, i.e. everything that is not generated output.

    Deliberately errs toward listing too much: this drives the "you are about
    to delete these" warning, where naming a file that turns out to be
    disposable is harmless and omitting one the user cannot replace is not.
    """
    skip = {"brief.md", "platform.txt", "notes.md"}
    return sorted(
        p
        for p in campaign_dir.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name not in skip
    )


def _danger_zone_html(campaign_id: str, campaign_dir: Path) -> str:
    """Two separate delete actions, because they carry different risk.

    "Delete generated output" removes only `output/` -- clips, reports, chat
    history. Everything there is reproducible by re-running the CLI, so it asks
    for one checkbox.

    "Delete entire campaign" removes the folder, INCLUDING source footage the
    user supplied, which may be the only copy of something they downloaded by
    hand. That one names the files by name, shows the total size, and requires
    typing the campaign id -- a checkbox is too easy to tick past.

    Both route through the Recycle Bin (`clipper.recycle`). The panel says so,
    and says plainly where that guarantee does not hold, rather than promising
    an undo Windows may not actually provide.
    """
    out_dir = campaign_dir / "output"
    out_bits = ""
    if out_dir.is_dir():
        n, size = _folder_summary(out_dir)
        out_bits = f" &mdash; currently {n} file(s), {esc(_human_size(size))}"

    sources = _source_files(campaign_dir)
    if sources:
        listed = "".join(
            f"<li><code>{esc(p.name)}</code> "
            f'<span class="hint">{esc(_human_size(p.stat().st_size))}</span></li>'
            for p in sources[:8]
        )
        if len(sources) > 8:
            listed += f'<li class="hint">&hellip; and {len(sources) - 8} more</li>'
        source_warning = (
            "<p>This also deletes the source footage you supplied, which this "
            "tool cannot get back for you &mdash; it never downloads anything:</p>"
            f'<ul class="source-list">{listed}</ul>'
        )
    else:
        source_warning = "<p>No source files found directly in this folder.</p>"

    total_n, total_size = _folder_summary(campaign_dir)

    return (
        '<section class="card danger-zone" id="danger-zone">'
        "<h2>Delete this campaign</h2>"
        '<form method="post" class="danger-form" '
        f'action="/ui/campaigns/{esc(campaign_id)}/delete">'
        '<input type="hidden" name="scope" value="output">'
        f"<h3>Delete generated output{out_bits}</h3>"
        "<p>Removes <code>output/</code> &mdash; rendered clips, "
        "<code>candidates.json</code>, reports and this campaign's chat "
        "history. Keeps <code>brief.md</code> and your source footage, so you "
        f"can regenerate with <code>python clipper.py run {esc(campaign_dir)}"
        "</code>.</p>"
        '<label class="danger-confirm"><input type="checkbox" name="confirm_output" '
        'value="yes" required> Yes, delete the generated output</label>'
        '<button type="submit" class="btn-danger">Delete generated output</button>'
        "</form>"
        '<form method="post" class="danger-form danger-form-hard" '
        f'action="/ui/campaigns/{esc(campaign_id)}/delete">'
        '<input type="hidden" name="scope" value="campaign">'
        f"<h3>Delete the entire campaign &mdash; {total_n} file(s), "
        f"{esc(_human_size(total_size))}</h3>"
        f"{source_warning}"
        f'<label for="confirm-id">Type <code>{esc(campaign_id)}</code> to confirm'
        "</label>"
        '<input type="text" id="confirm-id" name="confirm_id" required '
        'autocomplete="off" spellcheck="false" placeholder="campaign id">'
        '<button type="submit" class="btn-danger">Delete entire campaign</button>'
        "</form>"
        '<p class="hint">Both actions move files to the <strong>Recycle Bin</strong>, '
        "so you can restore them. Windows deletes permanently instead if the "
        "Recycle Bin is turned off for the drive, or the folder sits on a "
        "network or removable drive &mdash; that is Windows' behaviour and this "
        "tool cannot override it.</p>"
        "</section>"
    )


def _model_picker_html() -> str:
    """The "who answers" control, bottom-right under the composer.

    Rendered SERVER-SIDE from `llm_client.CHAT_MODEL_CHOICES` rather than
    fetched, for two reasons: the option list is static per process, and
    `tests/test_dashboard.py` vets every fetch target in `app.js` by its source
    text -- adding a request here would buy nothing and cost that guarantee.

    A plain <select> because it needs no JavaScript to be usable or readable.
    The value is a KEY from the allow-list, never a model id, so nothing a user
    can type reaches a provider; `/chat` re-validates it server-side regardless
    of what this control sends.

    Tiers with no key are listed but DISABLED rather than hidden: an option
    that silently vanishes looks like a bug, while a greyed one with a reason
    tells the user what to fix.
    """
    keyed = {
        p.name: llm_client.provider_key_present(p)
        for p in llm_client.PROVIDER_CHAIN
    }
    options = [
        '<option value="">Automatic &mdash; use the configured chain</option>'
    ]
    for choice in llm_client.CHAT_MODEL_CHOICES:
        configured = keyed.get(choice.provider, False)
        label = choice.label if configured else f"{choice.label} (no API key set)"
        options.append(
            f'<option value="{esc(choice.key)}"'
            f'{"" if configured else " disabled"}>{esc(label)}</option>'
        )
    return (
        '<div class="model-picker">'
        '<label for="chat-model">Model</label>'
        f'<select id="chat-model" name="model">{"".join(options)}</select>'
        "</div>"
    )


def _issues_html(issues: list[dict]) -> str:
    if not issues:
        return ""
    rows = []
    for issue in issues:
        rows.append(
            f'<li class="issue-{esc(issue["level"])}"><strong>{esc(issue["level"].upper())}</strong> '
            f"{esc(issue['field'])}: {esc(issue['message'])}"
            + (f'<div class="hint">{esc(issue["hint"])}</div>' if issue.get("hint") else "")
            + "</li>"
        )
    return (
        '<section class="card"><h2>Brief parse notes</h2>'
        f'<ul class="issues">{"".join(rows)}</ul></section>'
    )


def _clip_card_html(campaign_id: str, clip: ClipView) -> str:
    violations = (
        '<p class="violations">Violates: ' + esc(", ".join(clip.violations)) + "</p>"
        if clip.violations
        else ""
    )
    return (
        '<article class="card clip-card">'
        f'<h3><a href="/ui/campaigns/{esc(campaign_id)}/clips/{esc(clip.clip_id)}">'
        f"{esc(clip.clip_id)}</a></h3>"
        f'<p class="badges">{_clip_badges_html(clip)}</p>'
        f'<p class="mono">{clip.start:.2f}s &rarr; {clip.end:.2f}s '
        f"({clip.duration:.2f}s) &middot; rev {clip.revision}</p>"
        f'<p class="settings mono">{esc(clip.settings)}</p>'
        f"{violations}"
        f'<p><a class="btn" href="/ui/campaigns/{esc(campaign_id)}/clips/'
        f'{esc(clip.clip_id)}">Review</a></p>'
        "</article>"
    )


# --------------------------------------------------------------------------
# Candidate comparison
# --------------------------------------------------------------------------

# Preferred left-to-right order. Anything the scorer emits that is not listed
# here still gets a column, appended in sorted order -- the table is built from
# the keys actually present in candidates.json, never from a hardcoded list, so
# a new signal shows up instead of being silently dropped.
_SIGNAL_ORDER = ("audio_energy", "speech", "scene_density", "hook_bonus", "penalty")


# What each signal actually is, read off clipper/candidates.py rather than
# inferred from the name. Where the implementation is thinner than the name
# suggests, `caveat` says so -- presenting a keyword regex as "understands
# speech" would be the kind of overclaim this tool exists to avoid.
#
# Final score is `base + hook_bonus - penalty`, where
# `base = mean(audio_energy, speech, scene_density) + 0.15`. A flat weighted
# sum -- no stages, no elimination.
SIGNAL_DOCS: dict[str, dict[str, str]] = {
    "audio_energy": {
        "driven_by": "Loudness. Per-100ms peak RMS from the audio track, "
                     "forward-filled, then scaled 0-1 against this file's own "
                     "5th-95th percentiles, averaged over the candidate window "
                     "and multiplied by the style's audio weight.",
        "range": "0 to 1 before weighting, so typically 0-1 but higher if the "
                 "style profile weights audio above 1.0. Exactly 0 when the "
                 "source has no audio track.",
        "high_means": "This window is louder than most of the rest of this "
                      "same file -- reactions, emphasis, music swells.",
        "caveat": "Relative, not absolute. Normalisation is per-source-file, so "
                  "the same number from two different sources does not mean the "
                  "same loudness, and a uniformly loud file still produces a "
                  "full 0-1 spread.",
    },
    "speech": {
        "driven_by": "The transcript WORDS in the window, scored by "
                     "score_transcript_text(). Starts at 0.3, then: +0.15 for "
                     "4-18 words, +0.15 ending in '?', +0.12 ending in '!', "
                     "+0.18 for laughter, up to +0.20 for emphasis words "
                     "(never/always/nobody/secret/biggest/stop/must...), +0.08 "
                     "for a number; minus up to 0.22 for filler (um, uh, you "
                     "know, I mean, sort of, like). Clamped to 0-1, then "
                     "multiplied by the style's speech weight.",
        "range": "0 to 1 before weighting. A window with no transcript scores 0.",
        "high_means": "The words look quotable -- short, punchy, emphatic, "
                      "ending on a question or exclamation, low on filler.",
        "caveat": "A keyword-and-punctuation heuristic, not comprehension. Its "
                  "own docstring calls it \"Heuristic 'is this a quotable "
                  "moment' score in roughly 0..1\". It reads the transcript "
                  "text only -- it cannot hear delivery, tone or timing, and it "
                  "does not know whether the sentence is actually interesting. "
                  "It is 0 whenever transcription was skipped or failed, which "
                  "is not the same as 'nobody spoke'.",
    },
    "scene_density": {
        "driven_by": "Shot changes. Every detected cut adds 1 to a +/-2.5s "
                     "window around it (so, cuts per 5 seconds), scaled 0-1 "
                     "across the file, averaged over the candidate window and "
                     "multiplied by the style's scene weight.",
        "range": "0 to 1 before weighting. Exactly 0 when no scene cuts were "
                 "detected at all.",
        "high_means": "Visually busy -- lots of cutting, so it already looks "
                      "like fast-paced short-form rather than a static talking "
                      "head.",
        "caveat": "Counts cuts, nothing else. A rapidly cut but dull sequence "
                  "scores as high as a rapidly cut compelling one, and a single "
                  "unbroken take of something remarkable scores 0.",
    },
    "hook_bonus": {
        "driven_by": "The same three signals above, re-measured over ONLY the "
                     "first 3 seconds of the window, averaged, then multiplied "
                     "by 0.35 and the style's hook weight.",
        "range": "0 to about 0.35 x hook_weight. With the default weight that "
                 "is roughly 0-0.35; a style asking for a strong hook raises "
                 "the ceiling proportionally.",
        "high_means": "The clip's opening is as lively as its body -- it does "
                      "not take several seconds to get going.",
        "caveat": "Despite the name, nothing here detects a 'hook'. It is not a "
                  "fourth independent signal: it is audio_energy, speech and "
                  "scene_density measured again on the first 3 seconds. A "
                  "window can score well simply by opening loud, and the number "
                  "is therefore correlated with the three columns beside it "
                  "rather than adding new evidence.",
    },
    "penalty": {
        "driven_by": "Structural problems, added up: +0.18 x the sentence-"
                     "boundary weight if the window starts mid-sentence, +0.22 "
                     "if it ends mid-sentence (ending badly is punished harder "
                     "than starting badly), plus 0.10 x how far the duration "
                     "drifts from the style's target, as a fraction of the "
                     "allowed duration range.",
        "range": "0 upward; in practice under about 0.5. 0 means the window "
                 "starts and ends on sentence boundaries at the target length.",
        "high_means": "Something is structurally wrong with where this window "
                      "starts, where it ends, or how long it is.",
        "caveat": "LOWER IS BETTER -- this is the one column where a big number "
                  "is bad. It is SUBTRACTED from the score, unlike every other "
                  "column here. Mid-sentence detection depends on the "
                  "transcript, so with no transcript only the duration-drift "
                  "part can ever fire.",
    },
}


def signal_glossary_html(columns: list[str]) -> str:
    """The 'what does this mean' block. Same content everywhere it appears."""
    known = [c for c in columns if c in SIGNAL_DOCS]
    unknown = [c for c in columns if c not in SIGNAL_DOCS]
    if not known and not unknown:
        return ""

    items = []
    for key in known:
        doc = SIGNAL_DOCS[key]
        items.append(
            f'<details class="sig-doc"><summary><code>{esc(key)}</code> '
            f'<span class="sig-gloss">{esc(doc["high_means"])}</span></summary>'
            f'<dl><dt>What produces the number</dt><dd>{esc(doc["driven_by"])}</dd>'
            f"<dt>Range</dt><dd>{esc(doc['range'])}</dd>"
            f"<dt>A high value suggests</dt><dd>{esc(doc['high_means'])}</dd>"
            f'<dt class="caveat-dt">Read with care</dt>'
            f'<dd class="caveat">{esc(doc["caveat"])}</dd></dl></details>'
        )
    for key in unknown:
        items.append(
            f'<details class="sig-doc"><summary><code>{esc(key)}</code> '
            '<span class="sig-gloss">undocumented</span></summary>'
            "<p>This signal is present in <code>candidates.json</code> but has no "
            "entry in <code>SIGNAL_DOCS</code>. Rather than guess at what it "
            "measures, this page says nothing about it &mdash; read "
            "<code>clipper/candidates.py</code>.</p></details>"
        )

    return (
        '<section class="card sig-glossary"><h2>What do these numbers mean?</h2>'
        "<p>Read from <code>clipper/candidates.py</code>, not paraphrased. "
        "The final score is "
        "<code>base + hook_bonus &minus; penalty</code>, where <code>base</code> "
        "is the mean of the three signal columns plus a 0.15 baseline. "
        "Values shown in the table are already multiplied by the style "
        "profile's weights, so they are not raw measurements.</p>"
        + "".join(items)
        + "</section>"
    )


def signal_columns(clips: "list[ClipView]") -> list[str]:
    seen: set[str] = set()
    for clip in clips:
        seen.update(clip.signal_scores or {})
    known = [k for k in _SIGNAL_ORDER if k in seen]
    return known + sorted(seen - set(known))


def ranked_clips(clips: "list[ClipView]") -> "list[ClipView]":
    """Score descending. Ties keep their existing order, which is candidate rank."""
    return sorted(clips, key=lambda c: c.score, reverse=True)


def _compare_row_html(campaign_id: str, rank: int, clip: ClipView, columns: list[str]) -> str:
    status = clip.entry_status
    badges = [
        f'<span class="pill {entry_status_class(status)}">'
        f"{esc(ENTRY_STATUS_LABELS[status])}</span>"
    ]
    if clip.violations:
        badges.append(f'<span class="pill st-fail">{len(clip.violations)} violated</span>')
    if clip.manual_items:
        badges.append(f'<span class="pill st-manual">{len(clip.manual_items)} manual</span>')
    if not clip.rendered:
        badges.append('<span class="pill st-unknown">not rendered</span>')

    cells = []
    for key in columns:
        raw = (clip.signal_scores or {}).get(key)
        if raw is None:
            cells.append('<td class="num absent" title="not reported for this candidate">&mdash;</td>')
        else:
            try:
                cells.append(f'<td class="num">{float(raw):.4f}</td>')
            except (TypeError, ValueError):
                cells.append(f'<td class="num">{esc(raw)}</td>')

    why = "; ".join(clip.reasons) if clip.reasons else "no reason recorded"
    link = f"/ui/campaigns/{esc(campaign_id)}/clips/{esc(clip.clip_id)}"
    return (
        "<tr>"
        f'<td class="num rank">{rank}</td>'
        f'<td class="clip"><a href="{link}">{esc(clip.clip_id)}</a>'
        f'<span class="mono window">{clip.start:.2f}s &rarr; {clip.end:.2f}s '
        f"({clip.duration:.2f}s)</span></td>"
        f'<td class="num score">{clip.score:.3f}</td>'
        + "".join(cells)
        + f'<td class="why">{esc(why)}</td>'
        f'<td class="status">{"".join(badges)}</td>'
        f'<td><a class="btn btn-small" href="{link}">Review</a></td>'
        "</tr>"
    )


def compare_table_html(campaign_id: str, clips: "list[ClipView]") -> str:
    if not clips:
        return '<p class="empty">No candidates in this campaign.</p>'
    columns = signal_columns(clips)
    head = (
        "<tr><th>#</th><th>Candidate</th><th>Score</th>"
        + "".join(f'<th class="sig">{esc(c)}</th>' for c in columns)
        + "<th>Why this moment</th><th>Compliance</th><th></th></tr>"
    )
    rows = "".join(
        _compare_row_html(campaign_id, i, clip, columns)
        for i, clip in enumerate(ranked_clips(clips), start=1)
    )
    return (
        '<div class="table-scroll"><table class="compare">'
        f"<thead>{head}</thead><tbody>{rows}</tbody></table></div>"
    )


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@router.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse("/ui/campaigns", status_code=307)


@router.get("/ui", include_in_schema=False)
def ui_root() -> RedirectResponse:
    return RedirectResponse("/ui/campaigns", status_code=307)


@router.get("/ui/static/{name}", include_in_schema=False)
def static_file(name: str) -> Response:
    if not _STATIC_NAME_RE.match(name):
        return Response(status_code=404)
    path = (_STATIC / name).resolve()
    if path.parent != _STATIC.resolve() or not path.is_file():
        return Response(status_code=404)
    return FileResponse(
        path,
        media_type=_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        # No-store, same reasoning as page() above: app.js in particular has
        # changed shape (most recently gaining the fragment-navigation click
        # handling) many times across one dev session, and a stale cached copy
        # running against current server-rendered HTML is a real, previously
        # unguarded failure mode -- not a hypothetical one.
        headers={"Cache-Control": "no-store"},
    )


@router.get("/ui/campaigns", response_class=HTMLResponse, include_in_schema=False)
def campaign_list(refresh: int = 0) -> HTMLResponse:
    dirs = discover()
    views = [campaign_view_cached(d, refresh=bool(refresh)) for d in dirs]

    if not views:
        rows = (
            '<p class="empty">No campaigns yet. A campaign is a folder under '
            f'<code>{esc(campaigns_dir())}</code> containing a <code>brief.md</code> '
            "and the source footage you supplied yourself.</p>"
        )
    else:
        cards = []
        for view in views:
            if not view.ready:
                cards.append(
                    '<article class="card campaign-card not-ready">'
                    f'<h2><a href="/ui/campaigns/{esc(view.campaign_id)}">'
                    f"{esc(view.name)}</a></h2>"
                    f'<p class="mono">{esc(view.campaign_id)}</p>'
                    '<p class="pill st-unknown">not ready</p>'
                    f'<p class="problem mono">{esc(view.problem.splitlines()[0] if view.problem else "")}</p>'
                    "</article>"
                )
                continue
            cards.append(
                '<article class="card campaign-card">'
                f'<h2><a href="/ui/campaigns/{esc(view.campaign_id)}">'
                f"{esc(view.name)}</a></h2>"
                f'<p class="mono">{esc(view.campaign_id)}</p>'
                f'<p class="badges">{_campaign_badges_html(view)}</p>'
                f'<p class="mono">{esc(", ".join(view.target_platforms) or "no target platform set")}</p>'
                "</article>"
            )
        rows = f'<div class="grid">{"".join(cards)}</div>'

    body = render("campaigns.html", cards=rows, campaigns_dir=esc(campaigns_dir()))
    return page("Campaigns", body, banners=_env_banners(), nav=_nav("list"))


def _nav(active: str) -> str:
    items = [("list", "/ui/campaigns", "Campaigns"), ("new", "/ui/campaigns/new", "New campaign")]
    return "".join(
        f'<a class="{"active" if key == active else ""}" href="{href}">{esc(label)}</a>'
        for key, href, label in items
    )


# Every field the intake form's inputs/textareas carry, other than
# `campaign_id` (handled separately -- resubmitting a taken id is still an
# error, but the id itself is not part of the pre-fill/extraction surface) and
# `source_files`, which is EXCLUDED from this list on purpose: it must never be
# populated from anything but what the user typed into that one textarea, not
# from a validation-error redisplay and never from the paste-brief proposal.
# See `_render_new_campaign_form`'s docstring for why `source_files` is kept
# structurally apart from the rest of this list rather than merely omitted by
# convention.
_INTAKE_TEXT_FIELDS = (
    "campaign_id", "campaign_name", "source_platform", "target_platforms",
    "payout", "duration", "aspect_ratio", "required_audio", "on_screen_text",
    "hashtags", "disclosure", "other_required", "tone", "moment_type", "cta",
    "caption_guidelines",
    "reference_posts", "why_it_worked", "editing_patterns", "candidate_count",
    "avoid",
)
_INTAKE_FIELD_DEFAULTS = {"aspect_ratio": "9:16", "candidate_count": "4"}

# The disclaimer beside the paste-brief box. Kept as one constant so the route
# handler and any future test quote the same wording as the template.
PASTE_BRIEF_DISCLAIMER = (
    "This proposes a starting point from the pasted text -- review every field "
    "before creating the campaign. Nothing here is verified until you submit."
)


def _render_new_campaign_form(
    *,
    values: Optional[dict] = None,
    pasted_text: str = "",
    error: str = "",
    notice: str = "",
    status: int = 200,
    research_topic: str = "",
    research_panel: str = "",
) -> HTMLResponse:
    """The one place `new_campaign.html` is rendered.

    `values` pre-fills the intake fields -- either what the user just typed
    (redisplaying a validation error without wiping the form) or what
    `extract_brief_fields` proposed. Either way `source_files` is NEVER read
    from `values`: that key is not in `_INTAKE_TEXT_FIELDS`, so there is no
    code path here through which pasted-doc text, or a resubmitted value,
    could land in the one field that is supposed to be hand-typed local paths
    every time. Defaults (`aspect_ratio`, `candidate_count`) only apply on a
    fresh, values-less page load -- once `values` is supplied (error
    redisplay or an extraction result) the caller's dict wins even where a key
    is missing/blank, so a validation-error redisplay shows exactly what the
    user submitted rather than silently reintroducing a default they had
    cleared.
    """
    have_values = values is not None
    src = values or {}
    template_values = {}
    for key in _INTAKE_TEXT_FIELDS:
        raw = src.get(key)
        if raw is None and not have_values:
            raw = _INTAKE_FIELD_DEFAULTS.get(key, "")
        template_values[f"v_{key}"] = esc(raw or "")

    banner = _banner("danger", error) if error else ""
    paste_notice = _banner("warn", notice) if notice else ""
    # Not a `_INTAKE_TEXT_FIELDS` entry -- it is a checkbox, not a text value --
    # but it still has to survive an error redisplay. An unticked box on the
    # retry would quietly turn a "keep my original" submission into a move,
    # which is precisely the kind of silent substitution the user cannot see
    # until their file is gone from where they left it.
    keep_original = " checked" if src.get("keep_original") == "yes" else ""
    body = render(
        "new_campaign.html",
        campaigns_dir=esc(campaigns_dir()),
        pasted_text=esc(pasted_text),
        paste_notice=paste_notice,
        keep_original_checked=keep_original,
        research_topic=esc(research_topic),
        research_panel=research_panel,
        **template_values,
    )
    return page(
        "New campaign", body, banners=banner + _env_banners(), nav=_nav("new"), status=status
    )


@router.get("/ui/campaigns/new", response_class=HTMLResponse, include_in_schema=False)
def new_campaign_form(error: str = "") -> HTMLResponse:
    return _render_new_campaign_form(error=error)


@router.post("/ui/campaigns/new", include_in_schema=False)
async def new_campaign_submit(request: Request) -> Response:
    values = {k: v.strip() for k, v in (await form_values(request)).items()}

    try:
        campaign_id = _validate_new_campaign_id(values.get("campaign_id", ""))
        sources = _validate_sources(values.get("source_files", ""))
        duration = values.get("duration", "").strip()
        if not duration:
            raise ValueError(
                "Min/max duration is a REQUIRED brief element and the tool will not "
                "guess it. Write it as e.g. '15-60s'."
            )
    except ValueError as exc:
        return _new_campaign_error(str(exc), values)

    campaign_dir = campaigns_dir() / campaign_id
    try:
        campaign_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        return _new_campaign_error(f"Could not create the campaign folder: {exc}", values)

    try:
        names = _place_sources(
            sources, campaign_dir, keep_original=values.get("keep_original") == "yes"
        )
    except (OSError, ValueError) as exc:
        # The folder was created a moment ago and placement then failed. If
        # nothing landed in it, remove it so the same campaign id is free to
        # retry -- otherwise the user's second attempt fails on "already
        # exists" for a folder they never got to use. If something DID land
        # (a download that succeeded before a later one failed), keep it and
        # say so: silently recycling a folder that now holds the user's own
        # footage is the one outcome worse than a confusing error.
        try:
            leftovers = sorted(p.name for p in campaign_dir.iterdir())
        except OSError:
            leftovers = []
        if not leftovers:
            # Best-effort: failing to tidy up must not turn a 422 the user can
            # act on into a 500 that tells them nothing.
            try:
                campaign_dir.rmdir()
            except OSError:
                pass
            note = ""
        else:
            note = (
                f" The folder {campaign_id!r} was created and still holds: "
                f"{', '.join(leftovers)}. Delete it from the campaign list, or "
                "pick a different id, before retrying."
            )
        return _new_campaign_error(
            f"Could not place the source footage: {exc}{note}", values
        )

    (campaign_dir / "brief.md").write_text(
        _brief_markdown(values, names, duration), encoding="utf-8"
    )
    platforms = values.get("target_platforms", "").strip()
    if platforms:
        (campaign_dir / "platform.txt").write_text(platforms + "\n", encoding="utf-8")

    return RedirectResponse(f"/ui/campaigns/{campaign_id}", status_code=303)


def _new_campaign_error(message: str, values: Optional[dict] = None) -> HTMLResponse:
    """Redisplay the intake form with what the user typed still in it.

    `values` here is the raw submitted dict -- it still includes
    `source_files`, but `_render_new_campaign_form` never reads that key out
    of it, so the textarea is not re-populated from this either; the user
    retypes/re-pastes paths on a validation error, same as before this
    function started preserving the rest of the form.
    """
    return _render_new_campaign_form(values=values, error=message, status=422)


@router.post("/ui/campaigns/new/parse", include_in_schema=False)
async def new_campaign_parse(request: Request) -> Response:
    """Propose intake field values from a pasted campaign-brief document.

    Writes nothing. Calls `llm_client.extract_brief_fields`, which itself
    never raises for "the model found nothing" -- only for a genuinely
    unusable paste or a provider-chain failure, both `llm_client.ChatError`
    subclasses -- and re-renders the SAME intake form this module already
    serves, pre-filled with the proposal. The real "Create campaign folder"
    submit button, and every check `new_campaign_submit` runs, are completely
    unchanged: this only ever populates the values dict that flows into that
    existing form.
    """
    posted = await form_values(request)
    pasted_text = posted.get("pasted_text", "")

    try:
        result = llm_client.extract_brief_fields(pasted_text)
    except llm_client.ChatError as exc:
        return _render_new_campaign_form(
            pasted_text=pasted_text,
            error=(
                "Could not parse the pasted text, so nothing was pre-filled: "
                f"{exc} You can still fill in every field below by hand."
            ),
            status=exc.status_code,
        )

    notice = result.notice if result.provider_fallback else ""
    # Belt and suspenders on top of llm_client's own EXTRACTION_KEYS schema and
    # its _FORBIDDEN_EXTRACTION_KEYS strip: neither of those can currently let
    # `source_files` or `campaign_id` reach `result.fields`, but this route
    # should not depend on staying in sync with a guarantee made in a
    # different file to keep that true. Stripped again here, structurally,
    # rather than trusted -- the same reasoning `_render_new_campaign_form`'s
    # docstring already gives for why `source_files` has no template
    # placeholder at all, applied one layer earlier, at the merge itself.
    fields = {
        k: v for k, v in result.fields.items()
        if k not in ("source_files", "campaign_id")
    }
    return _render_new_campaign_form(
        values=fields, pasted_text=pasted_text, notice=notice
    )


def _research_link(finding: "research.Finding", note: str = "") -> str:
    """One result, as a plain outbound link and nothing else.

    `target=_blank` + `rel="noopener noreferrer"` because these are
    third-party pages we did not vet. There is deliberately NO form, button or
    checkbox on a result: nothing here posts a researched URL back into this
    app. A shortlisted link is something the user opens, and the only route by
    which one could ever become a file is the user downloading it themselves
    and typing the local path -- which is the whole point of the boundary.
    """
    label = esc(finding.title or finding.url)
    snippet = f'<span class="research-snippet">{esc(finding.snippet)}</span>' if (
        finding.snippet) else ""
    note_html = f'<span class="research-note">{esc(note)}</span>' if note else ""
    return (
        '<li class="research-result">'
        f'<a href="{esc(finding.url)}" target="_blank" rel="noopener noreferrer">'
        f"{label}</a>{note_html}{snippet}"
        f'<span class="mono">{esc(finding.url)}</span>'
        "</li>"
    )


def _style_research_panel(found: "research.StyleResearch", notice: str) -> str:
    """Render style research: per-source status, then the links.

    Deliberately does NOT use `.st-fail` / `.es-violations`. Those are the
    COMPLIANCE fail styles, and this page's siblings render compliance status
    with them -- an "this source returned nothing" marker sharing that class
    would make a research gap skim as "this clip violates the brief". Two
    unrelated axes, one red pill, and the reader cannot tell which they are
    looking at. `.intake-flag` is its own thing.
    """
    parts = [
        '<section class="card research-panel">',
        f"<h2>Style research — {esc(found.topic)}</h2>",
    ]
    if notice:
        parts.append(f'<p class="intake-flag">{esc(notice)}</p>')

    parts.append('<ul class="research-sources">')
    for result in found.results:
        state = "intake-flag" if result.flagged else "research-ok"
        detail = f" — {esc(result.reason)}" if result.reason else ""
        parts.append(
            f'<li class="{state}"><strong>{esc(result.source.label)}</strong>: '
            f"{len(result.findings)} result(s){detail}</li>"
        )
    parts.append("</ul>")

    if found.evidence:
        parts.append("<h3>What was found</h3><ul class='research-results'>")
        parts.extend(_research_link(f) for f in found.evidence)
        parts.append("</ul>")
    if found.browse_links:
        # Kept visually separate from evidence, with the reason inline. These
        # are useful -- they are the Top Ads pages the style-reference guidance
        # tells you to look at -- but they are not about this campaign, and
        # listing them beside real matches would imply they are.
        parts.append(
            "<h3>Browse surfaces</h3>"
            '<p class="hint">Not matched to your topic — these are entry points '
            "to open and look through yourself.</p><ul class='research-results'>")
        parts.extend(_research_link(f) for f in found.browse_links)
        parts.append("</ul>")
    parts.append(
        '<p class="hint">Creative-guidance fields below were pre-filled from this. '
        "REQUIRED brief elements were not touched and never are — those come from "
        "the campaign's own document.</p></section>"
    )
    return "".join(parts)


def _shortlist_panel(shortlist: "research.CandidateShortlist") -> str:
    """Render the self-source shortlist: links to open, never to fetch."""
    parts = [
        '<section class="card research-panel">',
        f"<h2>Candidate clips — {esc(shortlist.topic)}</h2>",
    ]
    if shortlist.error:
        parts.append(f'<p class="intake-flag">{esc(shortlist.error)}</p>')
    elif not shortlist.findings:
        parts.append(
            '<p class="intake-flag">No candidates found for that topic. Try '
            "different wording, or find footage yourself.</p>"
        )
    else:
        parts.append(
            '<p class="hint"><strong>These are links, not downloads.</strong> This '
            "tool never downloads third-party platform video — not even when a "
            "brief says you may source your own clips, because that permission is "
            "the campaign organiser's to give and the platform's terms are not. "
            "Open one, save it yourself, then put the local file path in "
            "<em>Source footage</em> below.</p>"
        )
        parts.append("<ul class='research-results'>")
        parts.extend(_research_link(f) for f in shortlist.findings)
        parts.append("</ul>")
    parts.append("</section>")
    return "".join(parts)


def _research_topic_from(values: dict) -> str:
    """What to search for. The campaign name is the best available handle."""
    for key in ("research_topic", "campaign_name", "campaign_id"):
        value = (values.get(key) or "").strip()
        if value:
            return value
    return ""


@router.post("/ui/campaigns/new/research", include_in_schema=False)
async def new_campaign_research(request: Request) -> Response:
    """Fill the CREATIVE-GUIDANCE fields from web research. Writes nothing.

    Merges only `research.CREATIVE_KEYS` over what the user has already typed,
    so a REQUIRED brief element can never be touched from here -- and
    `summarise_style` rebuilds its own output from that same tuple, so this is
    the second of two independent places that has to be wrong before a
    scraped value could reach a compliance-checked field.
    """
    values = {k: v.strip() for k, v in (await form_values(request)).items()}
    topic = _research_topic_from(values)
    pasted = values.get("pasted_text", "")

    if not topic:
        return _render_new_campaign_form(
            values=values, pasted_text=pasted, status=422,
            error="Give a topic (or fill in the campaign name) before researching.",
        )

    try:
        found = research.style_references(topic)
    except research.ResearchUnavailable as exc:
        # "Not set up" is not "failed": nothing is wrong, a key is missing, and
        # every other part of intake works without it.
        return _render_new_campaign_form(
            values=values, pasted_text=pasted, research_topic=topic,
            notice=str(exc),
        )
    except research.ResearchError as exc:
        return _render_new_campaign_form(
            values=values, pasted_text=pasted, research_topic=topic,
            error=f"Research failed, so nothing was pre-filled: {exc}",
            status=502,
        )

    fields, notice = research.summarise_style(found)
    merged = dict(values)
    for key in research.CREATIVE_KEYS:
        if fields.get(key):
            merged[key] = fields[key]

    return _render_new_campaign_form(
        values=merged, pasted_text=pasted, research_topic=topic,
        research_panel=_style_research_panel(found, notice),
    )


@router.post("/ui/campaigns/new/candidates", include_in_schema=False)
async def new_campaign_candidates(request: Request) -> Response:
    """Shortlist candidate clips for a brief that permits self-sourcing.

    Surfaces links. Downloads nothing, and cannot: the response is HTML with
    anchors in it, and every URL it lists is one `fetch.classify_url` refuses.
    """
    values = {k: v.strip() for k, v in (await form_values(request)).items()}
    topic = _research_topic_from(values)
    pasted = values.get("pasted_text", "")

    if not topic:
        return _render_new_campaign_form(
            values=values, pasted_text=pasted, status=422,
            error="Give a topic (or fill in the campaign name) before searching.",
        )

    try:
        shortlist = research.self_source_candidates(topic)
    except research.ResearchUnavailable as exc:
        return _render_new_campaign_form(
            values=values, pasted_text=pasted, research_topic=topic,
            notice=str(exc),
        )

    return _render_new_campaign_form(
        values=values, pasted_text=pasted, research_topic=topic,
        research_panel=_shortlist_panel(shortlist),
    )


def _validate_new_campaign_id(raw: str) -> str:
    """Reuse the frozen contract's validator so the UI and /chat cannot drift."""
    if not raw:
        raise ValueError("A campaign folder id is required.")
    try:
        resolve_campaign(raw)
    except llm_client.CampaignNotFound:
        return raw  # valid shape, does not exist yet -- exactly what we want
    except llm_client.InvalidRequest as exc:
        raise ValueError(str(exc)) from exc
    raise ValueError(f"A campaign folder named {raw!r} already exists.")


@dataclass(frozen=True)
class SourceRef:
    """One requested source: a local file, or a campaign-provided asset URL.

    Two fields rather than a bare `str` because the two are placed by
    completely different mechanisms (a filesystem move vs. a network fetch)
    and must not be told apart by re-parsing the string at each step.
    Exactly one of `path` / `url` is ever set.
    """

    path: Optional[Path] = None
    url: str = ""

    @property
    def is_url(self) -> bool:
        return bool(self.url)


def _validate_sources(raw: str) -> list[SourceRef]:
    """Local paths, plus CAMPAIGN-PROVIDED asset URLs.

    URLs are classified by `fetch.classify_url` and only campaign asset hosts
    (or a link straight at a media file) are accepted. A video-platform link is
    still refused here, permanently, and so is anything unrecognised -- see
    `clipper/fetch.py` for why the deny list, not the caller's word about where
    a link came from, is what enforces that.

    Nothing is fetched at this point: the campaign folder may not exist yet,
    and downloads go straight into it. This only decides what each entry IS.
    """
    entries = [line.strip().strip('"') for line in raw.splitlines() if line.strip()]
    if not entries:
        raise ValueError(
            "At least one source footage file is required. Give the path to a file "
            "already on this machine, or a link to an asset the campaign itself "
            "provided."
        )
    out: list[SourceRef] = []
    for entry in entries:
        if _URLISH_RE.match(entry):
            # `www.example.com/x.mp4` has no scheme, so classify_url would call
            # it an unsupported scheme rather than judge the host. The regex
            # already decided this is URL-shaped; give the classifier something
            # it can parse.
            candidate = entry if "://" in entry else "https://" + entry
            verdict = fetch.classify_url(candidate)
            if not verdict.allowed:
                raise ValueError(f"{entry!r} cannot be downloaded: {verdict.reason}")
            out.append(SourceRef(url=candidate))
            continue
        path = Path(entry).expanduser()
        path = path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()
        if not path.is_file():
            raise ValueError(f"No such file on this machine: {path}")
        if path.stat().st_size == 0:
            raise ValueError(f"Source file is empty (0 bytes): {path}")
        out.append(SourceRef(path=path))
    return out


def _place_sources(
    sources: list[SourceRef], campaign_dir: Path, keep_original: bool = False
) -> list[str]:
    """Put requested sources into the campaign folder.

    Local files MOVE by default rather than copying. `brief._resolve_sources`
    errors on any source that resolves outside the campaign folder, so the copy
    left the user holding two identical files of which only one was ever
    reachable -- the one in Downloads was pure litter. `keep_original=True`
    copies instead, for the rare case where the file has to stay where it is
    as well.

    Campaign asset URLs stream straight into the campaign folder via
    `fetch.download_asset`, which is the same dedup argument one step earlier:
    with no staging directory there is no second copy to reason about.
    `keep_original` does not apply to them -- there is no "original" on this
    machine to keep. The URL was already classified by `_validate_sources`;
    `download_asset` re-classifies anyway, on every redirect hop.

    Nothing outside this folder reads the original path after placement:
    brief.md records the destination BASENAME only (see `_brief_markdown` and
    `_add_sources_to_brief`), and the parser resolves it against the campaign
    folder. So the original location is not referenced anywhere once the file
    has been placed, which is what makes moving it safe.

    Every destination is checked for a collision BEFORE the first file is
    placed. Under a copy a mid-list failure was harmless -- the originals were
    all still sitting there to retry with. Under a move it is not: whatever
    already relocated is gone from the path the user typed, so resubmitting the
    same form would fail on "no such file". Pre-checking makes the one
    foreseeable failure happen while nothing has moved yet, and the error for
    an unforeseeable one (a permission error part-way down the list) names the
    files that did move so the user is not left guessing.
    """
    root = campaign_dir.resolve()

    # ---- decide what every entry is, writing nothing ----------------------
    names: list[str] = [""] * len(sources)
    moves: list[tuple[int, Path, Path]] = []
    fetches: list[tuple[int, str]] = []
    taken: set[Path] = set()
    for index, ref in enumerate(sources):
        if ref.is_url:
            fetches.append((index, ref.url))
            continue
        path = ref.path
        if path is None:
            # Not reachable through `_validate_sources`, which always sets one
            # of the two. Raised rather than asserted so it survives `-O` and
            # arrives as the same ValueError every other refusal here uses.
            raise ValueError("A source entry had neither a local path nor a URL.")
        try:
            # Already inside the campaign folder: reference it where it sits,
            # subdirectory and all, rather than placing it a second time.
            names[index] = path.relative_to(root).as_posix()
            continue
        except ValueError:
            pass
        dest = campaign_dir / path.name
        # `dest.exists()` alone was enough while each file was placed before
        # the next was checked; hoisting the checks above the placement means
        # two different paths sharing one basename have to be caught here too.
        if dest.exists() or dest in taken:
            raise ValueError(f"{dest.name} already exists in the campaign folder.")
        taken.add(dest)
        moves.append((index, path, dest))

    # ---- fetch BEFORE moving ---------------------------------------------
    # Downloads are the step that actually fails (network, auth, a share link
    # that turns out to be a preview page). Local moves are near-certain once
    # pre-checked. Doing the risky half first means a failure leaves the user's
    # own files exactly where they typed them, so the same form resubmits
    # cleanly -- whereas a download that failed AFTER the moves would have
    # relocated irreplaceable footage into a campaign that then errored out.
    # A re-download costs bandwidth; a file the user can no longer find where
    # they left it costs trust.
    for index, url in fetches:
        try:
            downloaded = fetch.download_asset(url, campaign_dir)
        except fetch.FetchError as exc:
            raise ValueError(str(exc)) from exc
        names[index] = downloaded.name
        # A downloaded name was NOT knowable during the decide phase above, so
        # it could not be reserved there. Without this, a submission pairing
        # `https://.../clip.mp4` with a local `clip.mp4` passed every check and
        # then had `shutil.move` overwrite the asset it had just fetched --
        # `os.rename` fails across devices, shutil falls back to copy2, and
        # copy2 clobbers. brief.md ended up listing one name twice.
        taken.add(downloaded)

    verb = "copy" if keep_original else "move"
    placed: list[str] = []
    for index, path, dest in moves:
        # Re-checked immediately before the move rather than trusting the
        # decide phase: fetches have run since then, and this is the last
        # instant at which the destination can be observed rather than assumed.
        if dest.exists():
            raise ValueError(
                f"{dest.name} already exists in the campaign folder -- a "
                "downloaded asset and a local file cannot share one name."
            )
        try:
            if keep_original:
                shutil.copy2(path, dest)
            else:
                shutil.move(str(path), str(dest))
        except OSError as exc:
            done = f" Already {verb}d into it: {', '.join(placed)}." if placed else ""
            raise ValueError(
                f"Could not {verb} {path.name} into the campaign folder: {exc}.{done}"
            ) from exc
        placed.append(dest.name)
        names[index] = dest.name
    return names


def _add_sources_to_brief(
    campaign_dir: Path, raw_paths: str, keep_original: bool = False
) -> tuple[list[str], list[str]]:
    """Add REAL new source footage to an EXISTING campaign.

    Returns `(new_names, combined_names)`. Raises `ValueError` on anything that
    should stop the request -- a URL, a missing/empty file, a destination name
    collision, or a brief.md this function cannot safely edit. Never a silent
    no-op.

    This is a TARGETED LINE EDIT, not a regenerate. `_brief_markdown()` builds
    a brief.md from a form-values dict, but a real campaign's brief.md may have
    been hand-edited after intake -- the quality checklist ticked, a style
    reference filled in, other REQUIRED items added by hand -- and there is no
    persisted values-dict to regenerate it from faithfully. Rebuilding the file
    from `_brief_markdown()` here would silently discard all of that. Instead:
    read the raw text, find the ONE line `_field("Source footage file(s)", ...)`
    wrote, and replace only that line's value. Every other byte of the file --
    including anything hand-edited -- survives untouched.

    Reuses `_validate_sources` and `_place_sources` exactly as intake does, so
    URL refusal, the "no multipart, paths only" rule and the move-by-default
    placement all apply here for free.
    """
    brief_path = campaign_dir / "brief.md"
    try:
        raw_text = brief_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Could not read this campaign's brief.md: {exc}") from exc

    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError as exc:
        raise ValueError(f"Could not read this campaign's brief.md: {exc}") from exc
    if brief is None:
        raise ValueError("Could not read this campaign's brief.md.")

    sources = _validate_sources(raw_paths)
    new_names = _place_sources(sources, campaign_dir, keep_original=keep_original)

    # Same expression `_place_sources` uses internally for a file already
    # placed in the campaign folder, applied to the sources the brief already
    # listed -- so the combined list is in one consistent shape either way.
    root = campaign_dir.resolve()
    existing_names = [p.relative_to(root).as_posix() for p in brief.source_files]
    combined: list[str] = []
    for name in existing_names + new_names:
        if name not in combined:
            combined.append(name)

    match = _SOURCE_LINE_RE.search(raw_text)
    if match is None:
        # Defensive, not expected for anything created via intake or
        # campaigns/_template -- fail loudly rather than guess where to insert
        # a line into a brief.md this function does not recognise the shape of.
        raise ValueError(
            "Could not find the 'Source footage file(s)' line in brief.md to "
            "update -- this brief may not have been created by this tool's "
            "intake form. Add the file path there by hand instead."
        )
    new_line = "- **Source footage file(s):** " + ", ".join(combined)
    updated_text = raw_text[: match.start()] + new_line + raw_text[match.end():]
    brief_path.write_text(updated_text, encoding="utf-8")
    return new_names, combined


def _field(label: str, value: str) -> str:
    return f"- **{label}:** {value}\n" if value else ""


def _brief_markdown(values: dict, source_names: list[str], duration: str) -> str:
    """Write a brief.md that `brief.parse_brief` reads back exactly.

    Blank optional fields are omitted rather than filled with a placeholder, so
    the parser reports them as unset instead of mis-reading a hint as a value.
    """
    other_lines = [
        line.strip() for line in values.get("other_required", "").splitlines() if line.strip()
    ]
    other = ""
    if other_lines:
        other = f"- **Other hard requirements from the brief:** {other_lines[0]}\n"
        for line in other_lines[1:]:
            other += f"    {line}\n"

    checklist = [
        "Clean visuals, no blur/artifacts",
        "Clean audio, no clipping/distortion",
        "Nothing NSFW, no hate/harassment/misleading claims",
        "Likes will be visible on the post (not hidden)",
        "I can commit to keeping this post live 30 days",
        "My page/post audience is primarily Tier 1-2 countries",
        "I can realistically hit 0.20% engagement rate on this post",
    ]

    parts = ["# Campaign Brief\n\n## Basics\n"]
    parts.append(_field("Campaign name", values.get("campaign_name") or values["campaign_id"]))
    parts.append(_field("Source platform (Whop group)", values.get("source_platform", "")))
    parts.append(_field("Target posting platform(s)", values.get("target_platforms", "")))
    parts.append(_field("Payout structure", values.get("payout", "")))
    parts.append(_field("Source footage file(s)", ", ".join(source_names)))
    parts.append("\n---\n\n## REQUIRED elements\n")
    parts.append(
        _field("Required audio", values.get("required_audio", "") or "none specified - use source audio")
    )
    parts.append(_field("Required on-screen text/captions", values.get("on_screen_text", "")))
    parts.append(_field("Required hashtags/tags", values.get("hashtags", "")))
    parts.append(_field("Required disclosure (FTC/sponsorship)", values.get("disclosure", "")))
    parts.append(_field("Required format/aspect ratio", values.get("aspect_ratio", "") or "9:16"))
    parts.append(_field("Min/max duration", duration))
    parts.append(other)
    parts.append("\n## Creative / optional guidance\n")
    parts.append(_field("Tone/vibe", values.get("tone", "")))
    parts.append(_field("What kind of moment to clip", values.get("moment_type", "")))
    parts.append(_field("CTA to include (if any)", values.get("cta", "")))
    parts.append(_field("Caption/description guidelines", values.get("caption_guidelines", "")))
    parts.append("\n---\n\n## Style reference\n")
    parts.append(_field("Reference post(s) looked at", values.get("reference_posts", "")))
    parts.append(_field("Why it went viral / worked", values.get("why_it_worked", "")))
    parts.append(_field("Editing patterns to borrow", values.get("editing_patterns", "")))
    parts.append("\n---\n\n## Quality & safety checklist\n")
    parts.append(
        "Confirm before submitting - the tool flags what it can, final sign-off is "
        "yours and stays manual:\n\n"
    )
    for item in checklist:
        parts.append(f"- [ ] {item}\n")
    parts.append("\n---\n\n## Notes for the tool\n")
    parts.append(_field("Number of candidate clips wanted", values.get("candidate_count", "") or "4"))
    parts.append(_field("Anything to avoid clipping", values.get("avoid", "")))
    parts.append(
        "\n---\n\nCreated from the dashboard intake form from files already on this "
        "machine. Nothing was downloaded, scraped or fetched. Nothing here is posted "
        "or submitted anywhere; review and post manually.\n"
    )
    return "".join(parts)


@router.post("/ui/campaigns/{campaign_id}/sources", include_in_schema=False)
async def campaign_add_sources(campaign_id: str, request: Request) -> Response:
    """Add REAL new source footage to an EXISTING campaign, from the chat
    panel's "+" -> "Add files" menu.

    Same error-handling shape as `clip_mark`: an unusable campaign id is 422,
    an unknown campaign is 404, and anything `_add_sources_to_brief` refuses
    (a URL, a missing/empty file, a name collision, a brief.md this function
    cannot safely edit) is 422 via `error_page`.

    Deliberately does NOT trigger candidate generation -- that stays a long,
    CLI-only ffmpeg job kept out of the request path, same as every other
    "not ready" message in this module. The redirect target says so in text a
    test asserts on, not only in a docstring nobody using the page will read.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))

    form = await form_values(request)
    try:
        new_names, _combined = _add_sources_to_brief(
            campaign_dir,
            form.get("source_files", ""),
            keep_original=form.get("keep_original") == "yes",
        )
    except ValueError as exc:
        return error_page(422, "Could not add source footage", str(exc))

    moved = "left in place and copied" if form.get("keep_original") == "yes" else "moved"
    notice = (
        f"Added {', '.join(new_names)} to this campaign's source footage "
        f"({moved} into the campaign folder). "
        "This is NOT automatically considered for candidate generation -- run "
        f"python clipper.py run {campaign_dir} yourself to have it considered."
    )
    return RedirectResponse(
        f"/ui/campaigns/{campaign_id}?notice=" + urllib.parse.quote(notice),
        status_code=303,
    )


@router.post("/ui/campaigns/{campaign_id}/delete", include_in_schema=False)
async def campaign_delete(campaign_id: str, request: Request) -> Response:
    """Recycle a campaign's generated output, or the whole campaign folder.

    POST only, and never reachable by a link: a GET that deletes is one
    prefetch or one crawler away from destroying a folder nobody chose to
    destroy.

    The id goes through `resolve_campaign`, the same validator the frozen chat
    contract uses, so `..`, path separators and anything outside the campaigns
    directory are refused before a single file is touched. The path handed to
    the recycler is then re-checked to be a DIRECT CHILD of that directory --
    redundant with the validator on purpose, because this is the one route
    where being wrong costs the user their footage.

    `scope=campaign` additionally requires the typed id to match. That is the
    real protection; the Recycle Bin is the net under it.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))

    form = await form_values(request)
    scope = (form.get("scope") or "").strip()

    if scope == "output":
        if (form.get("confirm_output") or "").strip() != "yes":
            return error_page(
                422,
                "Nothing was deleted",
                "The confirmation box was not ticked, so no files were "
                "touched. Tick it and submit again if you meant to.",
            )
        target = campaign_dir / "output"
        if not target.is_dir():
            return error_page(
                422,
                "Nothing to delete",
                f"{campaign_dir} has no output/ folder, so there is no "
                f"generated output to remove.",
            )
        back = f"/ui/campaigns/{campaign_id}"
        what = "generated output"

    elif scope == "campaign":
        typed = (form.get("confirm_id") or "").strip()
        if typed != campaign_id:
            return error_page(
                422,
                "Nothing was deleted",
                f"The confirmation did not match. You typed {typed!r}; this "
                f"campaign's id is {campaign_id!r}. No files were touched.",
            )
        target = campaign_dir
        back = "/ui/campaigns"
        what = "campaign"

    else:
        return error_page(
            422,
            "Unknown delete scope",
            f"scope must be 'output' or 'campaign', got {scope!r}. Nothing "
            f"was deleted.",
        )

    # Second, independent check on the resolved path. `resolve_campaign`
    # already guarantees this; if these two ever disagree, the safe reading is
    # that something is wrong and nothing should be deleted.
    root = campaigns_dir().resolve()
    resolved = target.resolve()
    if root not in resolved.parents:
        return error_page(
            422,
            "Refusing to delete",
            f"{resolved} is not inside {root}. Nothing was deleted.",
        )

    try:
        recycle.send_to_recycle_bin(resolved)
    except recycle.RecycleError as exc:
        return error_page(500, "Delete failed", str(exc))

    notice = (
        f"Moved this campaign's {what} to the Recycle Bin ({resolved}). "
        f"Restore it from there if that was a mistake."
    )
    return RedirectResponse(
        f"{back}?notice=" + urllib.parse.quote(notice), status_code=303
    )


@router.get(
    "/ui/campaigns/{campaign_id}/compare",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def compare_page(campaign_id: str, fragment: int = 0) -> HTMLResponse:
    """All candidates side by side, ranked by score, with the signal breakdown.

    Deliberately a RANKED COMPARISON, not a decision tree. The picker computes
    a flat weighted sum of the signals below and sorts by it; candidates are
    not eliminated in stages, so any staged/branching visualisation here would
    misrepresent the algorithm. Turning this into a real decision tree would
    mean changing how scoring is computed and logged, not how it is drawn.

    `?fragment=1` returns only the context column. Error paths deliberately
    ignore it and return the whole page with their real status code: the
    client checks `res.ok` and falls through to an ordinary navigation, which
    then lands on that same page properly.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))

    view = build_campaign_view(campaign_dir)
    if not view.ready:
        return error_page(
            409,
            view.name,
            view.problem,
            hint=f"Run: python clipper.py run {campaign_dir}",
        )

    head = (
        "<h1>Compare candidates</h1>"
        f'<p class="mono"><a href="/ui/campaigns/{esc(view.campaign_id)}">'
        f"{esc(view.name)}</a> &middot; {len(view.clips)} candidate(s), ranked by "
        "score.</p>"
        # Rollup counts, on screen here exactly as on the campaign workspace.
        f'<div class="rollup">{_campaign_badges_html(view)}</div>'
    )
    return _workspace_response(
        title=f"Compare candidates - {view.name}",
        head=head,
        # The table carries per-clip compliance badges, so it is pinned rather
        # than tabbed -- same rule as the compliance panel on a clip.
        pinned=render(
            "compare.html",
            table=compare_table_html(view.campaign_id, view.clips),
            glossary=signal_glossary_html(signal_columns(view.clips)),
        ),
        chat=_chat_sidebar_html(view.campaign_id),
        rail=campaign_rail_html(view.campaign_id),
        workspace_class="compare-workspace",
        fragment=bool(fragment),
    )


@router.get(
    "/ui/campaigns/{campaign_id}", response_class=HTMLResponse, include_in_schema=False
)
def campaign_page(campaign_id: str, fragment: int = 0, notice: str = "") -> HTMLResponse:
    """`notice` is a one-shot flash message, read off the query string on the
    303 that `campaign_add_sources` issues after adding source footage --
    there is no session store in this app, so the confirmation text (including
    the explicit "run the CLI yourself, nothing was generated" line) travels
    in the redirect URL rather than in server state. It is rendered as an
    ordinary banner and never persisted; reloading the page without the query
    string drops it, which is the correct behaviour for a one-time
    confirmation."""
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))

    view = build_campaign_view(campaign_dir)
    rail = campaign_rail_html(view.campaign_id)
    notice_banner = _banner("info", notice) if notice else ""

    if not view.ready:
        head = (
            f"<h1>{esc(view.name)}</h1>"
            f'<p class="mono">{esc(view.campaign_id)} &middot; {esc(view.campaign_dir)}</p>'
            '<div class="rollup"><span class="pill st-unknown">not ready</span></div>'
            '<p class="hint rollup-note">No candidate clips exist yet, so nothing '
            "has been checked. That is not a pass &mdash; it is nothing to check.</p>"
        )
        return _workspace_response(
            title=view.name,
            head=head,
            pinned=(
                '<section class="card error-card">'
                "<h2>Why this campaign is not ready</h2>"
                f'<pre class="problem">{esc(view.problem)}</pre></section>'
                # A broken campaign is the one people most want to get rid of,
                # and it has no tab strip to hide the control in -- so delete
                # is offered inline here rather than being reachable only from
                # a page that renders correctly.
                + _danger_zone_html(view.campaign_id, campaign_dir)
            ),
            # There is no composer on this page. A swap that arrives here while
            # one IS mounted must do a full navigation instead of leaving a chat
            # box over a campaign that answers 409.
            chat_ready=False,
            chat=_not_runnable_chat_html(campaign_dir),
            rail=rail,
            fragment=bool(fragment),
            banners=notice_banner,
        )

    required_rows = "".join(
        f"<tr><th>{esc(k)}</th><td>{esc(v)}</td></tr>" for k, v in view.required.items()
    )
    notes = (
        '<section class="card"><h2>Session notes</h2><ul>'
        + "".join(f"<li>{esc(n)}</li>" for n in view.notes)
        + "</ul></section>"
        if view.notes
        else ""
    )
    clips_html = (
        '<div class="grid">'
        + "".join(_clip_card_html(view.campaign_id, c) for c in view.clips)
        + "</div>"
        if view.clips
        else '<p class="empty">No candidates in this campaign.</p>'
    )

    head = (
        f"<h1>{esc(view.name)}</h1>"
        f'<p class="mono">{esc(view.campaign_id)} &middot; {esc(view.campaign_dir)}</p>'
        f'<p class="hint">Target platform(s): '
        f'{esc(", ".join(view.target_platforms) or "not specified")}</p>'
        # ALWAYS VISIBLE, whichever tab is open. This is what makes tabbing the
        # clip grid safe: the count of violating / unverified / manual clips
        # cannot be hidden by switching to another tab.
        f'<div class="rollup">{_campaign_badges_html(view)}</div>'
        '<p class="hint rollup-note">These counts stay on screen whichever tab is '
        "open, so nothing that FAILS or still needs your own confirmation can be "
        "hidden by switching tabs. MANUAL is not a pass.</p>"
        f'<p class="head-actions"><a class="btn btn-small" '
        f'href="/ui/campaigns/{esc(view.campaign_id)}/compare">'
        "Compare all candidates</a></p>"
    )

    clips_panel = (
        '<section class="card"><h2>Clips</h2>'
        f'<p class="hint"><a class="btn btn-small" '
        f'href="/ui/campaigns/{esc(view.campaign_id)}/compare">Compare all '
        "candidates</a> &nbsp;See every candidate ranked side by side with its "
        "score breakdown.</p>"
        f"{clips_html}</section>"
    )
    brief_panel = (
        '<section class="card"><h2>REQUIRED brief elements</h2>'
        f'<table class="kv">{required_rows}</table>'
        '<p class="hint">Enforced by deterministic Python on every edit, never by '
        "the model's word.</p></section>"
        + _issues_html(view.issues)
        + notes
    )

    # Clips is the DEFAULT tab on purpose: it is the panel carrying per-clip
    # compliance badges, so it is the one that must be visible without a click.
    # Delete gets its own tab rather than a corner of another panel: it is the
    # one irreversible action on this page, and it should take a deliberate
    # click to even look at.
    tabs, panels = _tabs_html(
        "campaign",
        [
            ("clips", "Clips", clips_panel),
            ("brief", "Brief & REQUIRED elements", brief_panel),
            ("checklist", "Pre-submission checklist", _manual_checklist_html()),
            ("delete", "Delete", _danger_zone_html(view.campaign_id, campaign_dir)),
        ],
    )

    return _workspace_response(
        title=view.name,
        head=head,
        tabs=tabs,
        panels=panels,
        chat=_chat_sidebar_html(view.campaign_id),
        rail=rail,
        fragment=bool(fragment),
        banners=notice_banner,
    )


_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")


def campaign_images(campaign_dir: Path) -> list[str]:
    """Image files sitting in the campaign folder, as relative names.

    Only the campaign folder, and only the top level plus one `assets/` level:
    the overlay editor offers these as choices, and every one of them becomes
    an ffmpeg input, so the list is what the user deliberately put there rather
    than a recursive sweep of the disk.
    """
    names: list[str] = []
    for base in (campaign_dir, campaign_dir / "assets"):
        if not base.is_dir():
            continue
        for path in sorted(base.iterdir()):
            if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES:
                names.append(path.relative_to(campaign_dir).as_posix())
    return names


def _overlay_editor_html(
    campaign_id: str, clip_id: str, clip, images: list[str]
) -> str:
    """Drag-and-drop overlay editor, laid over a still of the clip.

    The stage is the VIDEO ELEMENT ITSELF, so what you drag over is the frame
    you are actually shipping. Boxes are positioned in percentages, which is
    the same normalised geometry `ImageOverlay` stores and the renderer
    multiplies back up -- the browser never learns the output resolution and
    never needs to.

    Each box shows the real image, scaled to its box width with `height: auto`,
    so what you see on screen is what `scale=W:-2` will do. If the preview and
    the render disagreed about aspect, the editor would be actively
    misleading, which is worse than not having one.
    """
    if not images:
        return (
            '<section class="card overlay-editor"><h2>Logo / image overlay</h2>'
            '<p class="empty">No images in this campaign folder yet.</p>'
            '<p class="hint">Put a PNG or JPG in the campaign folder (or an '
            '<code>assets/</code> subfolder inside it) and reload. This tool '
            "never fetches images &mdash; a logo has to be one you already "
            "have.</p></section>"
        )

    existing = [o for o in (clip.edit or {}).get("overlays", []) or []]
    options = "".join(
        f'<option value="{esc(name)}">{esc(name)}</option>' for name in images
    )
    boxes = "".join(
        '<div class="ov-box" '
        f'data-image="{esc(o.get("image", ""))}" '
        f'data-x="{o.get("x", 0.04)}" data-y="{o.get("y", 0.04)}" '
        f'data-width="{o.get("width", 0.22)}" data-opacity="{o.get("opacity", 1)}">'
        f'<img src="/ui/campaigns/{esc(campaign_id)}/asset?name='
        f'{urllib.parse.quote(o.get("image", ""))}" alt="">'
        '<span class="ov-handle" data-resize="1"></span>'
        '<button type="button" class="ov-remove" title="Remove">&times;</button>'
        "</div>"
        for o in existing
    )

    return (
        '<section class="card overlay-editor" id="overlay-editor" '
        f'data-campaign-id="{esc(campaign_id)}" data-clip-id="{esc(clip_id)}">'
        "<h2>Logo / image overlay</h2>"
        '<p class="hint">Drag to move, drag the corner to resize. The image '
        "keeps its own proportions &mdash; you set the width and the height "
        "follows, so a logo cannot be stretched. Saving re-renders the clip "
        "from the original footage and re-runs the compliance check, exactly "
        "like a chat edit.</p>"
        '<div class="ov-stage" id="ov-stage">'
        f"{boxes}"
        "</div>"
        '<div class="ov-controls">'
        f'<select id="ov-image">{options}</select>'
        '<button type="button" class="btn btn-small" id="ov-add">Add to frame</button>'
        '<label class="ov-opacity">Opacity '
        '<input type="range" id="ov-opacity" min="10" max="100" value="100"></label>'
        '<button type="button" class="btn" id="ov-save">Save &amp; re-render</button>'
        "</div>"
        '<p class="hint" id="ov-status"></p>'
        '<p class="hint">The tool knows what it drew, not that it is the right '
        "mark or that it is legible at phone size. A brief that REQUIRES a logo "
        "stays a MANUAL check &mdash; look at the preview.</p>"
        "</section>"
    )


@router.get("/ui/campaigns/{campaign_id}/asset", include_in_schema=False)
def campaign_asset(campaign_id: str, name: str) -> Response:
    """Serve an image out of the campaign folder for the overlay editor.

    `name` comes from a query string, so it is treated as hostile: resolved
    against the campaign folder and then re-checked to be inside it. Same
    reasoning as the delete route -- being wrong here means serving arbitrary
    files off the user's disk to anything that can reach localhost.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))

    root = campaign_dir.resolve()
    path = (root / name).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return error_page(422, "Invalid asset", "That path is outside the campaign.")
    if not path.is_file() or path.suffix.lower() not in _IMAGE_SUFFIXES:
        return error_page(404, "No such image", f"{name!r} is not an image here.")
    return FileResponse(path, media_type=_MEDIA_TYPES.get(path.suffix.lower(), "image/png"))


@router.post("/ui/campaigns/{campaign_id}/clips/{clip_id}/overlays", include_in_schema=False)
async def clip_overlays(campaign_id: str, clip_id: str, request: Request) -> Response:
    """Save the overlay layout and re-render.

    Goes through `CampaignSession.set_overlays`, the same `apply()` path every
    chat edit uses, so this render is archived, re-checked by the Python
    compliance guardrail and written into the README like any other. A
    dashboard-only render path would be the single edit whose compliance
    nobody verified.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except llm_client.CampaignNotFound as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not _CLIP_ID_RE.match(clip_id):
        return JSONResponse({"error": f"{clip_id!r} is not a clip id."}, status_code=422)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "Expected a JSON body."}, status_code=422)
    overlays = payload.get("overlays")
    if not isinstance(overlays, list):
        return JSONResponse({"error": "'overlays' must be a list."}, status_code=422)

    try:
        session = CampaignSession(campaign_dir)
        result = session.set_overlays(clip_id=clip_id, overlays=overlays)
    except (ToolError, BriefError, llm_client.ChatError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)

    return JSONResponse({
        "ok": result.ok,
        "message": result.message,
        "violations": result.violations,
        "warnings": result.warnings,
    }, status_code=200 if result.ok else 422)


def _caption_panel_html(
    campaign_id: str,
    clip_id: str,
    draft: "post_caption.CaptionDraft",
    spec: "post_caption.CaptionSpec",
) -> str:
    """The caption to paste, its verdict, and how it got that way.

    PINNED rather than tabbed, deliberately. The rule on this page is that
    only panels which cannot express a failing verdict get a tab, and this one
    can: a missing required hashtag is a FAIL and an unaddressed FTC
    disclosure is a MANUAL. Behind a tab, either could be closed and never
    seen -- and unlike the compliance panel's checks, these are the elements
    that are NOT in the video file, so nothing else on the page would catch
    them.

    Uses the compliance status classes ON PURPOSE, unlike the research panel:
    these ARE brief-compliance verdicts about REQUIRED elements, just ones
    living in the caption instead of the pixels. Same axis, same vocabulary.
    """
    issues_html = ""
    if draft.issues:
        rows = "".join(
            f'<tr><td><span class="pill {element_status_class(i.status)}">'
            f"{esc(i.status)}</span></td>"
            f"<th>{esc(i.element)}</th><td>{esc(i.detail)}"
            + (f'<br><span class="hint">{esc(i.action)}</span>' if i.action else "")
            + "</td></tr>"
            for i in draft.issues
        )
        issues_html = f'<table class="report">{rows}</table>'
    else:
        issues_html = (
            '<p class="hint"><span class="pill es-clean">PASS</span> '
            "Every required hashtag, mention and disclosure the brief names is "
            "present in the text below, checked verbatim.</p>"
        )

    provenance: list[str] = []
    if draft.appended:
        provenance.append(
            "Added by the tool because the generated hook left them out: "
            f"<code>{esc(' '.join(draft.appended))}</code>."
        )
    if draft.removed:
        provenance.append(
            "Removed as not in the brief: "
            f"<code>{esc(' '.join(draft.removed))}</code>. The brief decides "
            "which tags this post carries."
        )
    if draft.model_wrote_hook and draft.provider_label:
        provenance.append(f"Opening line written by {esc(draft.provider_label)}.")
    elif not draft.model_wrote_hook:
        provenance.append(
            "Opening line taken mechanically from the transcript &mdash; no model "
            "wrote it. It may carry a speech-recognition mistake, so read it "
            "before posting."
        )
    provenance_html = (
        '<ul class="caption-provenance"><li>'
        + "</li><li>".join(provenance)
        + "</li></ul>"
        if provenance else ""
    )

    limit = spec.char_limit
    counter = (
        f'<span class="caption-count">{len(draft.text)}'
        + (f" / {limit}" if limit else "")
        + " characters</span>"
    )

    return (
        '<section class="card caption-panel" id="caption-panel">'
        "<h2>Post caption &mdash; copy this when you post</h2>"
        '<p class="hint">The hashtags, mentions and any disclosure are REQUIRED '
        "brief elements that live here rather than in the video file, so this is "
        "where they are actually satisfied. The tool guarantees them in the text; "
        "the opening line is a suggestion and rewriting it in your own voice is "
        "encouraged. Nothing here is sent anywhere &mdash; you copy it and paste it "
        "yourself.</p>"
        f"{issues_html}"
        f'<textarea class="caption-text" id="caption-text" readonly rows="8">'
        f"{esc(draft.text)}</textarea>"
        '<div class="caption-actions">'
        '<button type="button" class="btn" id="caption-copy" '
        'data-copy-target="caption-text">Copy caption</button>'
        f"{counter}"
        f'<form method="post" action="/ui/campaigns/{esc(campaign_id)}/clips/'
        f'{esc(clip_id)}/caption">'
        '<button type="submit" class="btn btn-small">Rewrite the hook with the '
        "model</button></form>"
        "</div>"
        f"{provenance_html}"
        "</section>"
    )


def _clip_caption(campaign_dir: Path, clip, *, use_model: bool):
    """Build the caption draft for a clip. Returns `(draft, spec)` or `(None, None)`.

    Offline by default. `assemble` is pure and instant, so the panel renders on
    every page load with the required tokens already guaranteed and verified;
    calling a provider on every clip view would put a network round trip and a
    slice of a free-tier quota in the path of simply looking at a clip. The
    model-written hook is opt-in, behind the button.
    """
    try:
        brief, issues = parse_brief(campaign_dir)
    except BriefError:
        return None, None
    if brief is None:
        return None, None

    candidate = SimpleNamespace(transcript_text=clip.transcript_text or "")
    spec = post_caption.spec_from_brief(brief)
    if use_model:
        return post_caption.build_caption(brief, candidate, spec=spec), spec
    hook = post_caption._fallback_hook(clip.transcript_text or "")
    draft = post_caption.assemble(hook, spec)
    draft.model_wrote_hook = bool(hook)
    if hook:
        # `assemble` knows nothing about where its hook came from, and this one
        # came from the transcript, not a model. Said plainly rather than left
        # to the default, so the panel never implies a model wrote it.
        draft.model_wrote_hook = False
    return draft, spec


@router.post(
    "/ui/campaigns/{campaign_id}/clips/{clip_id}/caption", include_in_schema=False
)
def clip_caption_rewrite(campaign_id: str, clip_id: str) -> HTMLResponse:
    """Regenerate the caption's opening line with the provider chain.

    POST because it spends a provider call. It writes nothing to disk: the
    caption is something you copy, and persisting a draft would mean a stale
    one could be shown beside a clip that has since been re-edited -- the same
    stale-verdict problem the compliance panel is built to avoid.
    """
    return _render_clip_page(campaign_id, clip_id, fragment=0, use_model=True)


@router.get(
    "/ui/campaigns/{campaign_id}/clips/{clip_id}",
    response_class=HTMLResponse,
    include_in_schema=False,
)
def clip_page(campaign_id: str, clip_id: str, fragment: int = 0) -> HTMLResponse:
    return _render_clip_page(campaign_id, clip_id, fragment=fragment, use_model=False)


def _render_clip_page(
    campaign_id: str, clip_id: str, fragment: int = 0, use_model: bool = False
) -> HTMLResponse:
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))
    if not _CLIP_ID_RE.match(clip_id):
        return error_page(422, "Invalid clip id", f"{clip_id!r} is not a clip id.")

    view = build_campaign_view(campaign_dir, clip_ids=[clip_id])
    if not view.ready:
        return error_page(409, "Campaign not runnable", view.problem)
    if not view.clips:
        return error_page(404, "Clip not found", f"No clip {clip_id!r} in this campaign.")
    clip = view.clips[0]

    if clip.rendered:
        preview = (
            f'<video controls preload="metadata" playsinline '
            f'src="/ui/campaigns/{esc(campaign_id)}/clips/{esc(clip_id)}/video?rev={clip.revision}">'
            "Your browser cannot play this file. It is at "
            f"{esc(clip.clip_path)}</video>"
            f'<p class="mono">{esc(clip.clip_path)}</p>'
            '<p class="hint">Locally rendered file, played from disk. Downloading and '
            "posting it is something you do yourself, outside this tool.</p>"
        )
    else:
        preview = (
            '<p class="empty">This clip has not been rendered yet.</p>'
            f'<pre class="cmd">python clipper.py run {esc(campaign_dir)}</pre>'
        )

    state_rows = ""
    if clip.edit:
        state_rows = "".join(
            f"<tr><th>{esc(k)}</th><td class='mono'>{esc(_pretty(v))}</td></tr>"
            for k, v in clip.edit.items()
            if k != "history"
        )
    else:
        state_rows = (
            "<tr><td colspan='2'>No accumulated edit state yet &mdash; this clip is "
            "exactly as the batch run generated it.</td></tr>"
        )

    history_rows = "".join(
        f"<tr><td class='mono'>{esc(h.get('at', ''))}</td>"
        f"<td>{esc(h.get('tool', ''))}</td>"
        f"<td>{esc(h.get('summary', ''))}</td>"
        f"<td>{esc(', '.join(h.get('violations') or []) or '-')}</td></tr>"
        for h in clip.history
    ) or "<tr><td colspan='4'>No edits yet.</td></tr>"

    provenance_rows = "".join(
        f"<tr><th>{esc(k)}</th><td class='mono'>{esc(v)}</td></tr>"
        for k, v in [
            ("Source", clip.source),
            ("Window", f"{clip.start:.3f}s -> {clip.end:.3f}s ({clip.duration:.2f}s)"),
            ("Score", f"{clip.score:.3f}"),
            (
                "Signal breakdown",
                ", ".join(f"{k}={v:g}" for k, v in clip.signal_scores.items()) or "-",
            ),
            ("Why this moment", "; ".join(clip.reasons) or "-"),
            ("Adjustments", "; ".join(clip.adjustments) or "-"),
        ]
    )

    overlay_editor = _overlay_editor_html(
        campaign_id, clip_id, clip, campaign_images(campaign_dir))

    caption_draft, caption_spec = _clip_caption(campaign_dir, clip, use_model=use_model)
    caption_panel = (
        _caption_panel_html(campaign_id, clip_id, caption_draft, caption_spec)
        if caption_draft is not None else ""
    )

    quality = ""
    if clip.quality:
        quality = (
            '<section class="card"><h2>Quality (advisory, not a brief requirement)</h2>'
            f'<pre class="mono">{esc(json.dumps(clip.quality, indent=2))}</pre></section>'
        )

    transcript = (
        f'<section class="card"><h2>Transcript in this window</h2>'
        f"<blockquote>{esc(clip.transcript_text)}</blockquote></section>"
        if clip.transcript_text
        else ""
    )

    current = (clip.mark or {}).get("mark", "none")
    mark_note = (clip.mark or {}).get("note", "")
    marks_html = (
        '<section class="card marks"><h2>Your own review tracking</h2>'
        '<p class="hint">For your notes only. This does not submit, post, upload, '
        "schedule or notify anything or anyone &mdash; it writes a line to "
        f"<code>output/{esc(REVIEW_MARKS_NAME)}</code> on this machine and stops there.</p>"
        f'<form method="post" action="/ui/campaigns/{esc(campaign_id)}/clips/{esc(clip_id)}/mark">'
        '<div class="mark-options">'
        + "".join(
            f'<label><input type="radio" name="mark" value="{esc(value)}"'
            + (" checked" if current == value else "")
            + f"> {esc(label)}</label>"
            for value, label in [
                ("none", "No note"),
                ("approved", "I approve this cut (my own tracking)"),
                ("rejected", "I rejected this cut (my own tracking)"),
            ]
        )
        + "</div>"
        f'<input type="text" name="note" maxlength="500" placeholder="optional note to '
        f'yourself" value="{esc(mark_note)}">'
        '<button type="submit">Save my note</button></form></section>'
    )

    compare_link = (
        f'<a class="btn btn-small" href="/ui/campaigns/{esc(campaign_id)}'
        '/compare">Compare all candidates</a>'
    )

    head = (
        f"<h1>{esc(clip_id)}</h1>"
        f'<p class="mono"><a href="/ui/campaigns/{esc(campaign_id)}">'
        f"{esc(view.name)}</a></p>"
        # ALWAYS VISIBLE. The verdict pill sits in the head as well as in the
        # pinned panel below, so the clip's status is on screen no matter how
        # far the context column has been scrolled or which tab is open.
        f'<div class="rollup">{_clip_badges_html(clip)}</div>'
        '<p class="hint rollup-note">The compliance panel below is pinned: it is '
        "never behind a tab and never collapsed, so a FAIL or a MANUAL cannot be "
        "hidden by switching tabs. MANUAL is not a pass.</p>"
    )

    # PINNED, not tabbed -- this is the panel that can carry FAIL / MANUAL /
    # UNVERIFIED, and it is rendered verbatim from what the Python check
    # returned. #compliance-panel and #preview keep their ids because app.js
    # refreshes both in place after an edit.
    pinned = (
        '<section class="card" id="compliance-panel">'
        "<h2>Compliance &mdash; deterministic Python check</h2>"
        '<p class="hint">Rendered exactly as the checker returned it. Nothing here '
        "is inferred from the model's reply, and no state is collapsed or "
        "hidden.</p>"
        f"{render_clip_compliance(clip)}</section>"
        f'<section class="card preview" id="preview" data-clip-id="{esc(clip_id)}">'
        f"<h2>Preview</h2>{preview}</section>"
        f"{overlay_editor}"
        f"{caption_panel}"
    )

    state_panel = (
        '<section class="card"><h2>Accumulated edit state</h2>'
        '<p class="hint">Every edit re-renders from the original source footage '
        "using these settings, never from the previous render &mdash; so a long "
        "conversation costs no quality.</p>"
        f'<table class="kv">{state_rows}</table></section>'
    )
    history_panel = (
        '<section class="card"><h2>Edit history</h2><table class="history">'
        "<thead><tr><th>When</th><th>Tool</th><th>Summary</th>"
        "<th>Left violated</th></tr></thead>"
        f"<tbody>{history_rows}</tbody></table></section>"
    )
    why_panel = (
        '<section class="card"><h2>Why this moment was picked</h2>'
        f'<table class="kv">{provenance_rows}</table>'
        f'<p class="hint">{compare_link} &nbsp;See how this candidate\'s score '
        "compares with the others in this campaign.</p></section>"
        # Same glossary as the comparison view, from the same source of truth.
        # Scoped to the signals THIS clip actually reports.
        + signal_glossary_html(signal_columns([clip]))
    )

    # Only panels that CANNOT express a failing verdict are tabbed. An absent
    # transcript or quality block drops its tab rather than offering an empty
    # one.
    tabs, panels = _tabs_html(
        "clip",
        [
            ("state", "Edit state", state_panel),
            ("history", "Edit history", history_panel),
            ("why", "Why this moment", why_panel),
            ("transcript", "Transcript", transcript),
            ("quality", "Quality", quality),
            ("notes", "My review notes", marks_html),
            ("checklist", "Pre-submission checklist", _manual_checklist_html()),
        ],
    )

    return _workspace_response(
        title=f"{clip_id} - {view.name}",
        head=head,
        pinned=pinned,
        tabs=tabs,
        panels=panels,
        chat=_chat_sidebar_html(campaign_id, clip_id),
        rail=campaign_rail_html(campaign_id),
        fragment=bool(fragment),
    )


def _pretty(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if value is None:
        return "null (unset)"
    return str(value)


@router.post("/ui/campaigns/{campaign_id}/clips/{clip_id}/mark", include_in_schema=False)
async def clip_mark(campaign_id: str, clip_id: str, request: Request) -> Response:
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return error_page(422, "Invalid campaign id", str(exc))
    except llm_client.CampaignNotFound as exc:
        return error_page(404, "Campaign not found", str(exc))
    if not _CLIP_ID_RE.match(clip_id):
        return error_page(422, "Invalid clip id", f"{clip_id!r} is not a clip id.")

    form = await form_values(request)
    mark = form.get("mark", "none")
    note = form.get("note", "")
    if mark not in _VALID_MARKS:
        return error_page(422, "Invalid mark", f"{mark!r} is not a review mark.")
    save_mark(campaign_dir, clip_id, mark, note)
    return RedirectResponse(
        f"/ui/campaigns/{campaign_id}/clips/{clip_id}", status_code=303
    )


@router.get("/ui/campaigns/{campaign_id}/clips/{clip_id}/video", include_in_schema=False)
def clip_video(campaign_id: str, clip_id: str) -> Response:
    """Serve the locally rendered mp4. Range requests handled by FileResponse."""
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except (llm_client.InvalidRequest, llm_client.CampaignNotFound):
        return Response(status_code=404)
    if not _CLIP_ID_RE.match(clip_id):
        return Response(status_code=404)

    clips_dir = (campaign_dir / "output" / "clips").resolve()
    path = (clips_dir / f"{clip_id}.mp4").resolve()
    if path.parent != clips_dir or not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type="video/mp4")


@router.get("/ui/api/campaigns/{campaign_id}/clips/{clip_id}", include_in_schema=False)
def clip_state_json(campaign_id: str, clip_id: str) -> JSONResponse:
    """Fresh state + compliance for one clip, for the sidebar to refresh with.

    Same pass-through rule: `report` is exactly what the Python check returned,
    and is null (never an empty pass) when the check could not run.

    The `{status, report}` half of this payload is not assembled here -- it is
    `ComplianceEntry.to_dict()`, the same shape and the same constructor the
    chat contract's `compliance[]` uses, and it feeds the same
    `renderComplianceEntry()` in app.js. That matters because the contract now
    guarantees `report == null` iff `status == "unverified"`, and this
    live-refresh path is the one place that could quietly reintroduce a
    "VIOLATES" badge sitting above a null report. Building the pair through the
    type that refuses it makes the guarantee structural rather than a docstring
    claim. Everything else here is extra keys the sidebar also uses.
    """
    try:
        campaign_dir = resolve_campaign(campaign_id)
    except llm_client.InvalidRequest as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    except llm_client.CampaignNotFound as exc:
        return JSONResponse({"error": str(exc)}, status_code=404)
    if not _CLIP_ID_RE.match(clip_id):
        return JSONResponse({"error": "invalid clip id"}, status_code=422)

    view = build_campaign_view(campaign_dir, clip_ids=[clip_id])
    if not view.ready:
        return JSONResponse({"error": view.problem}, status_code=409)
    if not view.clips:
        return JSONResponse({"error": "no such clip"}, status_code=404)
    clip = view.clips[0]
    payload = clip.compliance.to_dict()
    payload.update(
        {
            "message": clip.check_message,
            "manual_items": clip.manual_items,
            "revision": clip.revision,
            "settings": clip.settings,
            "rendered": clip.rendered,
            "history": clip.history,
        }
    )
    # Belt-and-braces on top of the constructor, because this is the exact
    # disagreement the contract forbids and a dict is easy to edit later. A
    # plain `raise`, not an `assert`: `python -O` strips asserts, and this must
    # not be the check that quietly stops running. Failing here means the
    # sidebar keeps the server-rendered verdict it already has, which is the
    # right way to lose -- unlike shipping a badge that contradicts its report.
    if (payload["report"] is None) != (payload["status"] == "unverified"):
        raise RuntimeError(
            f"clip_state_json would have emitted status={payload['status']!r} "
            f"with report="
            f"{'null' if payload['report'] is None else 'a report'} -- a badge "
            f"whose detail block contradicts it"
        )
    return JSONResponse(payload)
