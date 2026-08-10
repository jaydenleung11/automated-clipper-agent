/* Chat sidebar for the Clipper Agent dashboard.
 *
 * Talks to the frozen contract at POST /chat/{campaign_id} and renders what it
 * gets back. Four rules this file exists to honour:
 *
 *  1. compliance[] is the answer. `reply` is prose and is NEVER parsed for
 *     state, never allowed to contradict a verdict.
 *  2. MANUAL is not a pass. Every element status is rendered verbatim.
 *  3. A 502/503 does not mean nothing happened. If the error body carries a
 *     `partial` sibling, its compliance array is rendered exactly as on a 200,
 *     and that body says `partial: true` about itself.
 *  4. "Did the guardrail run?" is READ from the body (`compliance_complete`),
 *     never re-derived here by correlating arrays against each other.
 *
 * The label constants below are duplicated verbatim from clipper/dashboard.py
 * (which renders the same verdicts server-side). tests/test_dashboard.py fails
 * if the two copies drift.
 */

const ENTRY_STATUS_LABELS = {
  "clean": "No verified violations",
  "violations": "VIOLATES the brief",
  "unverified": "UNVERIFIED - not a pass"
};
const ELEMENT_STATUS_LABELS = {"PASS": "PASS", "FAIL": "FAIL", "MANUAL": "MANUAL"};
const MANUAL_LEGEND = "MANUAL is not a pass. It means the file cannot answer this and you have to confirm it yourself before you post.";
const AFTER_TOOL_FAILED_LABEL = "EDIT REPORTED FAILURE - the clip file may have changed anyway. Needs your eyes.";
const PARTIAL_NOTICE = "This turn failed AFTER edits had already been written to disk. Nothing was rolled back. The verdicts below are real.";
const UNVERIFIED_NOTICE = "Compliance could NOT be checked for this clip. Treat it as unknown, never as a pass.";
const COMPLIANCE_INCOMPLETE_NOTICE = "An edit ran but no compliance verdict came back. Treat this clip as unchecked, not as a pass.";
const PROSE_DISCLAIMER = "Model prose. Not a compliance verdict - the verdicts below come from the deterministic Python check.";

const ELEMENT_CLASS = {"PASS": "st-pass", "FAIL": "st-fail", "MANUAL": "st-manual"};
const ENTRY_CLASS = {
  "clean": "es-clean", "violations": "es-violations", "unverified": "es-unverified"
};

/* Why a tier did not answer, in words. Copied verbatim from
 * llm_client.OUTCOME_REASONS; tests/test_dashboard.py reads that dict and fails
 * if this copy is missing an outcome, so adding a sixth one cannot silently get
 * the wrong explanation here.
 *
 * The banner used to assert a fixed sentence -- "out of quota, misconfigured or
 * unconfigured" -- which described a tier skipped over a transient 5xx as a
 * quota or key problem and sent the user off to check an API key that was fine.
 * Wording is now derived from the outcomes actually present in provider_chain[].
 */
const OUTCOME_REASONS = {
  "quota_exhausted": "out of quota / rate limited",
  "upstream_unavailable": "provider errored (5xx) and was still failing after retries",
  "misconfigured": "credentials rejected",
  "skipped_no_key": "no key configured"
};

/* What, if anything, the user has to DO about it. upstream_unavailable is the
 * one that needs saying out loud: there is nothing to fix. */
const OUTCOME_ACTION = {
  "quota_exhausted": "Top up that tier or wait for its window to reset.",
  "upstream_unavailable": "Nothing for you to fix - your key and quota are fine, the provider itself was failing. It may work again shortly.",
  "misconfigured": "That tier's key was rejected. Worth fixing.",
  "skipped_no_key": "Set that tier's key if you want it in the chain."
};

function outcomeReason(outcome) {
  // An unrecognised outcome renders verbatim rather than being guessed at.
  return OUTCOME_REASONS[outcome] || String(outcome);
}

/* The summary line, built from what actually happened rather than asserted. */
function fallbackReason(chain) {
  const reasons = [];
  (chain || []).forEach(function (attempt) {
    if (attempt.outcome === "answered") return;
    const reason = outcomeReason(attempt.outcome);
    if (reasons.indexOf(reason) === -1) reasons.push(reason);
  });
  if (!reasons.length) return "";
  return "The tier(s) above it were skipped: " + reasons.join("; ") + ".";
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function pill(cls, text) { return el("span", "pill " + cls, text); }

/* --- compliance rendering: mirrors render_report() in dashboard.py --------- */

function renderReport(report, errorText) {
  const box = el("div", "report");
  // `report == null` is exactly `status === "unverified"` -- the contract now
  // enforces that pair when the entry is CONSTRUCTED (llm_client.ComplianceEntry
  // refuses both halves of the disagreement), so a null report here can only
  // mean "the check did not produce a verdict". It is never an empty pass, and
  // a "VIOLATES" badge can never arrive above this block.
  if (!report) {
    box.className = "report report-unverified";
    box.appendChild(el("p", "unverified", UNVERIFIED_NOTICE));
    if (errorText) box.appendChild(el("p", "mono", errorText));
    return box;
  }

  const verdict = el("p", "verdict");
  verdict.appendChild(pill(
    report.compliant ? "es-clean" : "es-violations",
    report.compliant ? "No verified violations" : "VIOLATES at least one REQUIRED element"
  ));
  verdict.appendChild(el("span", "summary", report.summary || ""));
  box.appendChild(verdict);

  const table = el("table", "report-table");
  const head = el("thead");
  const hrow = el("tr");
  ["Status", "Element", "Detail"].forEach(function (h) { hrow.appendChild(el("th", null, h)); });
  head.appendChild(hrow);
  table.appendChild(head);

  const body = el("tbody");
  (report.results || []).forEach(function (item) {
    const row = el("tr");
    const statusCell = el("td");
    const status = String(item.status);
    // Unknown statuses fall through to the grey "unknown" class -- never to PASS.
    statusCell.appendChild(pill(
      ELEMENT_CLASS[status] || "st-unknown",
      ELEMENT_STATUS_LABELS[status] || status
    ));
    row.appendChild(statusCell);
    row.appendChild(el("td", "element", item.element || ""));
    const detail = el("td", "detail", item.detail || "");
    if (item.action) detail.appendChild(el("div", "action", "→ " + item.action));
    row.appendChild(detail);
    body.appendChild(row);
  });
  if (!(report.results || []).length) {
    const row = el("tr");
    const cell = el("td", null, "No elements were checked.");
    cell.colSpan = 3;
    row.appendChild(cell);
    body.appendChild(row);
  }
  table.appendChild(body);
  box.appendChild(table);
  box.appendChild(el("p", "legend", MANUAL_LEGEND));
  if (report.clip) box.appendChild(el("p", "clip-path mono", report.clip));
  return box;
}

/* One entry of the contract's compliance[] array, verbatim. */
function renderComplianceEntry(entry) {
  const status = String(entry.status);
  const box = el("div", "entry");
  if (entry.after_tool_ok === false) box.className = "entry after-tool-failed";

  const head = el("p");
  head.appendChild(pill(ENTRY_CLASS[status] || "es-unverified",
                        ENTRY_STATUS_LABELS[status] || status));
  head.appendChild(el("strong", null, " " + (entry.clip_id || "(unnamed clip)")));
  if (entry.after_tool) head.appendChild(el("span", "hint", " after " + entry.after_tool));
  box.appendChild(head);

  if (entry.after_tool_ok === false) {
    box.appendChild(el("p", "banner banner-danger", AFTER_TOOL_FAILED_LABEL));
  }
  if ((entry.violations || []).length) {
    box.appendChild(el("p", "violations", "Violates: " + entry.violations.join(", ")));
  }
  box.appendChild(renderReport(entry.report, entry.error || ""));
  return box;
}

/* --- turn rendering ------------------------------------------------------- */

function renderTurnBody(container, body) {
  // The body self-identifies as a fragment of a FAILED turn. Reading it from
  // the body rather than from "we happen to be inside renderError" means the
  // warning survives the body being cached, logged, replayed or forwarded away
  // from the error that carried it -- at which point nothing else in it says
  // the turn did not finish. `=== true` so a 200 (which carries
  // `partial: false`) and an older body lacking the field are both quiet.
  if (body.partial === true) {
    container.appendChild(el("p", "banner banner-danger", PARTIAL_NOTICE));
  }

  if (body.truncated) {
    container.appendChild(el("p", "banner banner-warn",
      "The model hit the round-trip cap for this turn. The tool calls listed still really ran."));
  }

  if (body.reply) {
    container.appendChild(el("p", "disclaimer", PROSE_DISCLAIMER));
    container.appendChild(el("div", "prose", body.reply));
  }

  (body.tool_calls || []).forEach(function (call) {
    const line = el("div", "toolcall" + (call.ok ? "" : " bad"));
    line.textContent = (call.ok ? "✓ " : "✗ ") + call.name +
      (call.clip_id ? " (" + call.clip_id + ")" : "") + ": " +
      (call.message || call.error || "");
    container.appendChild(line);
    (call.warnings || []).forEach(function (w) {
      container.appendChild(el("div", "toolcall", "! " + w));
    });
  });

  const compliance = body.compliance || [];
  if (compliance.length) {
    container.appendChild(el("p", "hint",
      "Deterministic Python re-checked every edited clip. Chronological; the last "
      + "entry for a clip is its current state."));
    compliance.forEach(function (entry) {
      container.appendChild(renderComplianceEntry(entry));
    });
  }

  /* The alarm state, READ from the response instead of re-derived here.
   *
   * This used to correlate compliance[] against tool_calls[].mutating, which
   * was wrong in both directions. It fired on a mutating call REJECTED before
   * dispatch -- bad JSON arguments, unknown tool -- where no clip was ever
   * touched and there is correctly nothing to check. And it stayed quiet in the
   * case it existed for: an edit that really executed while its verdict went
   * missing, whenever the arrays did not line up the way the inference assumed.
   * `compliance_complete` is computed server-side from edits that ACTUALLY
   * executed, so it answers the question directly.
   *
   * `=== false` on purpose: a body from an older server that lacks the field is
   * undefined here and must not flip the alarm on. Not an `else if` either --
   * compliance[] can be non-empty and still be short a verdict (two edits, one
   * verdict), which is exactly the case the old correlation could not see.
   */
  if (body.compliance_complete === false) {
    let text = COMPLIANCE_INCOMPLETE_NOTICE;
    const edits = Number(body.edits_executed);
    if (edits > 0) {
      text += " (" + edits + " edit(s) executed, " + compliance.length +
              " verdict(s) returned.)";
    }
    container.appendChild(el("p", "banner banner-danger", text));
  }

  (body.warnings || []).forEach(function (w) {
    container.appendChild(el("div", "toolcall", "! " + w));
  });
}

function renderProvider(root, body) {
  const banner = root.querySelector("#provider-banner");
  if (!banner) return;
  banner.innerHTML = "";
  if (!body) return;

  if (body.provider_fallback) {
    // The RESOLVED model, not a tier default -- naming the default inside the
    // one mechanism built to stop silent downgrades was a real bug.
    banner.appendChild(el("div", "banner banner-warn",
      "Answered by a FALLBACK provider: " + (body.provider_label || body.provider) +
      " using model " + (body.model || "unknown") + ". " +
      fallbackReason(body.provider_chain)));
  } else if (body.provider_label) {
    banner.appendChild(el("div", "banner banner-info",
      "Provider: " + body.provider_label + " (" + (body.model || "unknown") + ")"));
  }

  (body.provider_chain || []).forEach(function (attempt) {
    const attempts = Number(attempt.attempts) || 1;
    if (attempt.outcome === "answered") {
      // A tier that answered only on a retry is worth saying: it is a health
      // signal, and dropping `attempts` silently would hide it.
      if (attempts > 1) {
        banner.appendChild(el("div", "banner banner-warn",
          attempt.label + " answered, but only after " + attempts +
          " attempts - that provider is not fully healthy right now."));
      }
      return;
    }
    const kind = attempt.outcome === "misconfigured" ? "banner-danger" : "banner-warn";
    let text = attempt.label + " (" + (attempt.model || "?") + "): " +
               attempt.outcome + " - " + outcomeReason(attempt.outcome);
    if (attempts > 1) text += ", after " + attempts + " attempts";
    text += ".";
    if (attempt.detail) {
      text += " " + String(attempt.detail).replace(/\.\s*$/, "") + ".";
    }
    const action = OUTCOME_ACTION[attempt.outcome];
    if (action) text += " " + action;
    banner.appendChild(el("div", "banner " + kind, text));
  });
}

/* Which clip the context column is currently showing.
 *
 * The chat panel is CAMPAIGN-scoped; the clip on screen beside it is whatever
 * #preview says it is. Reading the id off the displayed panel rather than off
 * the chat element keeps "refresh the thing the user is looking at" true, and
 * falls back to the chat element's own data-clip-id when there is no preview
 * (the campaign workspace, where it is empty and this correctly no-ops).
 */
function currentClipId(root) {
  const preview = document.querySelector("#preview[data-clip-id]");
  if (preview) {
    const shown = preview.getAttribute("data-clip-id");
    if (shown) return shown;
  }
  return (root.dataset && root.dataset.clipId) || "";
}

function refreshClip(root, clipsChanged) {
  const clipId = currentClipId(root);
  if (!clipId || !clipsChanged || clipsChanged.indexOf(clipId) === -1) return;

  const video = document.querySelector("#preview video");
  if (video) {
    const src = video.getAttribute("src").split("?")[0];
    video.setAttribute("src", src + "?rev=" + Date.now());
    video.load();
  }

  const panel = document.querySelector("#compliance-panel");
  if (!panel) return;
  fetch("/ui/api/campaigns/" + encodeURIComponent(root.dataset.campaignId) +
        "/clips/" + encodeURIComponent(clipId))
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (state) {
      if (!state) return;
      const fresh = el("div");
      fresh.appendChild(el("p", "hint",
        "Re-checked just now, after the edit. Reload the page for the full detail view."));
      // `state` IS a compliance entry -- the dashboard builds this payload with
      // the same llm_client.ComplianceEntry the chat contract uses, so its
      // {status, report} pair carries the same enforced coupling. Passing it
      // straight through beats re-assembling the fields here, which is how the
      // two paths would drift.
      fresh.appendChild(renderComplianceEntry(state));
      const old = panel.querySelector(".live-recheck");
      if (old) old.remove();
      fresh.className = "live-recheck";
      panel.appendChild(fresh);
    })
    .catch(function () { /* the server-rendered verdict above stays authoritative */ });
}

/* --- activity replay: narrate the commands a turn already ran ------------
 *
 * The backend is still one blocking request per turn (streaming was
 * deliberately deferred -- see CLAUDE.md / DESIGN-NOTES.md). By the time this
 * runs, the full response -- reply, tool_calls, compliance -- already exists.
 * This plays back the tool_calls[] that already happened, over a short,
 * capped window, before the real content appears. It is a REPLAY of data the
 * response already carries, not a live trace of work still in progress, and
 * it never claims otherwise.
 *
 * Two rules this must never break:
 *   - No reasoning/"thinking" content. Most tiers in the fallback chain do
 *     not return any (the active primary, Groq's llama-3.3, is not a
 *     reasoning model) -- showing an empty or invented thinking box would be
 *     exactly the kind of overclaim the compliance panel exists to refuse to
 *     make about something else. This narrates real tool_calls[] only: which
 *     tool, on which clip, nothing else.
 *   - The activity log is plain-text process narration and NOTHING else. It
 *     never renders a status pill, a PASS/FAIL/MANUAL verdict, or any of
 *     call.message / call.error / a compliance entry's own text. renderTurnBody
 *     remains the ONLY place a verdict is drawn, unchanged, called exactly
 *     once, instantly, immediately after this. Two renderers for the same
 *     verdict is how MANUAL eventually gets drawn as a pass in one of them.
 */
function reducedMotion() {
  return !!(window.matchMedia &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

function activitySteps(body) {
  const steps = [];
  (body.tool_calls || []).forEach(function (call) {
    steps.push("Running " + call.name +
      (call.clip_id ? " (" + call.clip_id + ")" : "") + "...");
    // check_requirement_compliance runs in Python after every mutating call
    // rather than as a model-issued tool call, so it has no entry of its own
    // in tool_calls[] -- `mutating` is what says a compliance check really
    // ran here. See llm_client.py ChatEngine._compliance_entry / _execute_tool_call.
    if (call.mutating) steps.push("Checking compliance...");
  });
  return steps;
}

/* --- LIVE narration -------------------------------------------------------
 *
 * `/chat/{id}/stream` emits a progress frame the moment each thing happens, so
 * this shows real elapsed work rather than replaying a finished turn. The
 * replay below is kept as the fallback for a response that arrives whole.
 *
 * Same two rules as the replay, and they are the load-bearing ones:
 *   - No invented thinking. A "thinking" line says the model is being called
 *     and nothing about what it is thinking; most tiers here return no
 *     reasoning content at all, and drawing a plausible-looking thought
 *     process would be exactly the overclaim this project refuses elsewhere.
 *   - NO VERDICTS. Progress lines never carry a status, a pill, or compliance
 *     text. `ran` means "the tool executed", never "the clip passed".
 *     renderTurnBody stays the only verdict renderer, called once, on `done`.
 */
function progressLabel(ev) {
  if (ev.event === "thinking") {
    return ev.step > 1
      ? "Thinking (step " + ev.step + ")..."
      : "Thinking...";
  }
  if (ev.event === "tool_start") {
    return "Running " + ev.tool + (ev.clip_id ? " on " + ev.clip_id : "") + "...";
  }
  if (ev.event === "tool_done") {
    return (ev.ran ? "Ran " : "Could not run ") + ev.tool +
      (ev.clip_id ? " on " + ev.clip_id : "");
  }
  // "checking" is no longer emitted -- the guardrail pass names itself as the
  // `recheck` step below. Kept handled so an older server still renders it
  // rather than dropping a silent blank line into the log.
  if (ev.event === "checking") {
    return "Finishing up on " + (ev.clip_id || "the clip") + "...";
  }
  // Sub-steps from inside the tool. A render is the longest thing here, so it
  // is broken down rather than left as one silent pause -- and the rendering
  // line carries the clip length and source name, so the wait has a visible
  // reason instead of looking like a hang.
  if (ev.event === "step") {
    const clip = ev.clip_id || "the clip";
    if (ev.step === "preparing") return "Preparing the cut for " + clip + "...";
    if (ev.step === "rendering") {
      const pct = (typeof ev.percent === "number") ? "  " + ev.percent + "%" : "";
      return "Rendering " + clip + " — " + (ev.seconds || "?") + "s from " +
        (ev.source || "source") + (ev.captions ? ", burning captions" : "") +
        pct;
    }
    if (ev.step === "swapping") return "Swapping in the new render...";
    if (ev.step === "brief_check") {
      return "Checking " + clip + " against the brief's REQUIRED elements...";
    }
    // The guardrail's own pass: it re-probes the file on disk rather than
    // trusting what the edit reported. One line, because it repeats work the
    // user just watched -- but it is named, not hidden.
    if (ev.step === "recheck") {
      return "Independently re-checking " + clip + " on disk...";
    }
    if (ev.step === "quality") {
      // Each of these decodes part of the clip, which is why they are worth
      // naming separately. Wording stays neutral: this says what is being
      // measured, never what the measurement came out as.
      const what = {
        sharpness: "Measuring sharpness...",
        audio: "Measuring audio levels...",
        black_frames: "Scanning for black frames..."
      }[ev.check];
      return what || "";
    }
    if (ev.step === "verifying") {
      return "Probing " + clip + " and checking it against the brief...";
    }
    if (ev.step === "writing") return "Writing the clip README...";
    return "";
  }
  return "";
}

function liveLog(box, turns) {
  const log = el("div", "activity");
  box.appendChild(log);
  let pending = null;
  let pendingKey = null;
  let pendingBase = "";
  let startedAt = 0;

  // A step that is genuinely slow -- a model round-trip on the Ollama tier is
  // allowed 180s -- would otherwise pulse with no sign of progress, which is
  // indistinguishable from a hang. The counter appears only after a few
  // seconds, so quick steps stay clean.
  function paint() {
    if (!pending) return;
    const secs = Math.floor((Date.now() - startedAt) / 1000);
    pending.textContent = pendingBase + (secs >= 3 ? "  " + secs + "s" : "");
  }
  const ticker = setInterval(paint, 1000);

  return {
    push: function (ev) {
      const text = progressLabel(ev);
      if (!text) return;
      // ffmpeg reports every percent, so a render would otherwise append ~100
      // near-identical lines. Consecutive frames describing the SAME step
      // rewrite the line in place; only a genuinely new step appends.
      // `check` is part of the key so the three quality inspections stay three
      // separate lines. Without it they share step:"quality" and would collapse
      // into one rewriting line -- the collapsing is meant for the render's
      // percent ticks, which are the same step reported repeatedly.
      const key = ev.event === "step"
        ? "step:" + ev.step + (ev.check ? ":" + ev.check : "")
        : ev.event;
      if (pending && key === pendingKey) {
        pendingBase = text;
        paint();
        return;
      }
      // The previous line is settled the moment the next thing starts, so the
      // list reads as completed steps plus one in flight. Its elapsed time is
      // left on it: how long each step took is the useful part afterwards.
      if (pending) pending.classList.add("done");
      pendingBase = text;
      startedAt = Date.now();
      pending = el("div", "activity-line", text);
      pendingKey = key;
      log.appendChild(pending);
      turns.scrollTop = turns.scrollHeight;
    },
    finish: function () {
      clearInterval(ticker);
      if (pending) pending.classList.add("done");
      // Deliberately NOT removed: the point of the change was that the
      // narration vanished before it could be read. It stays as a record of
      // what the turn actually did, above the reply it produced.
      log.classList.add("activity-final");
    }
  };
}

/* Reads an SSE body through the streaming fetch reader.
 *
 * Deliberately NOT the browser's built-in server-sent-events client: that one
 * is GET-only (this is a POST), and tests/test_dashboard.py bans it here by
 * name so that every way out of this machine goes through the single fetch the
 * target guard actually checks. Reading the body of that same fetch keeps the
 * one-exit property intact. */
function readEventStream(res, onFrame) {
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  function pump() {
    return reader.read().then(function (chunk) {
      if (chunk.done) return;
      buffer += decoder.decode(chunk.value, {stream: true});
      // Frames are separated by a blank line. A partial tail stays in the
      // buffer until its terminator arrives -- parsing it early would hand
      // JSON.parse half an object on every chunk boundary.
      const frames = buffer.split("\n\n");
      buffer = frames.pop();
      frames.forEach(function (frame) {
        let name = "message";
        let data = "";
        frame.split("\n").forEach(function (line) {
          if (line.indexOf("event: ") === 0) name = line.slice(7).trim();
          else if (line.indexOf("data: ") === 0) data += line.slice(6);
        });
        if (!data) return;
        try { onFrame(name, JSON.parse(data)); } catch (e) { /* skip a bad frame */ }
      });
      return pump();
    });
  }
  return pump();
}

function playActivity(box, turns, body) {
  const labels = activitySteps(body);
  if (!labels.length || reducedMotion()) return Promise.resolve();

  const log = el("div", "activity");
  box.appendChild(log);
  turns.scrollTop = turns.scrollHeight;

  // Total elapsed time is capped regardless of step count, so a turn that
  // touched many clips plays each step faster rather than taking
  // proportionally longer -- narrating more work should not cost a repeat
  // user proportionally more of their time.
  const MAX_TOTAL_MS = 1800;
  const stepMs = Math.max(120, Math.min(380, MAX_TOTAL_MS / labels.length));

  return new Promise(function (resolve) {
    let i = 0;
    function next() {
      if (i >= labels.length) { log.remove(); resolve(); return; }
      const line = el("div", "activity-line", labels[i++]);
      log.appendChild(line);
      turns.scrollTop = turns.scrollHeight;
      setTimeout(function () {
        line.classList.add("done");
        setTimeout(next, stepMs * 0.35);
      }, stepMs * 0.65);
    }
    next();
  });
}

function renderError(root, turns, status, body) {
  const box = el("div", "turn");
  const err = (body && body.error) || {};
  box.appendChild(el("p", "banner banner-danger",
    "Request failed (HTTP " + status + (err.code ? ", " + err.code : "") + "): " +
    (err.message || "no message")));

  // A failed turn can still have changed clips on disk. Render partial exactly
  // as a 200 -- an absent verdict must never read as a pass.
  if (body && body.partial) {
    // renderTurnBody raises the notice itself off `partial: true` in the body.
    // Announce it from context ONLY when that body does not self-identify (an
    // older server), so the warning can never go missing and can never double.
    if (body.partial.partial !== true) {
      box.appendChild(el("p", "banner banner-danger", PARTIAL_NOTICE));
    }
    renderTurnBody(box, body.partial);
    renderProvider(root, body.partial);
    refreshClip(root, body.partial.clips_changed || []);
  }
  turns.appendChild(box);
  turns.scrollTop = turns.scrollHeight;
}

function initChat(root) {
  const turns = root.querySelector("#turns");
  const form = root.querySelector("#chat-form");
  const input = root.querySelector("#chat-message");
  // "#chat-reset-history", not "#chat-reset": what this box clears is the CHAT
  // HISTORY. "transcript" means the faster-whisper SPEECH transcript everywhere
  // else in this codebase, and nothing behind this endpoint can delete one.
  const resetBox = root.querySelector("#chat-reset-history");
  const send = root.querySelector("#chat-send");
  const modelBox = root.querySelector("#chat-model");

  // The picked model persists across page loads, because "who answers" is a
  // standing preference, not a per-turn one -- re-choosing it on every reload
  // is exactly how someone ends up on a model they did not mean to use.
  // Restored only if the option still EXISTS and is not disabled: the list is
  // built from the live provider chain, so a stored key can name a tier that
  // has since been parked or had its key removed. Falling back to Automatic is
  // safe; silently sending a dead key would 422 every turn.
  if (modelBox) {
    let saved = null;
    try { saved = window.localStorage.getItem("clipper.chatModel"); } catch (e) {}
    if (saved) {
      const match = modelBox.querySelector('option[value="' + saved + '"]');
      if (match && !match.disabled) modelBox.value = saved;
    }
    modelBox.addEventListener("change", function () {
      try {
        window.localStorage.setItem("clipper.chatModel", modelBox.value);
      } catch (e) {}
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    const message = input.value.trim();
    if (!message) return;

    const mine = el("div", "turn");
    mine.appendChild(el("p", "you", "You: " + message));
    turns.appendChild(mine);
    turns.scrollTop = turns.scrollHeight;

    input.value = "";
    send.disabled = true;
    send.textContent = "Working...";

    fetch("/chat/" + encodeURIComponent(root.dataset.campaignId) + "/stream", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      // `reset_chat_history`, never the deprecated `reset` alias -- sending the
      // old name still works but puts a DEPRECATED REQUEST FIELD line into
      // warnings[] on every single turn, which this UI then renders at the user.
      // `model` carries a KEY from the server-rendered allow-list, never a
      // model id typed by anyone. "" means "use the configured chain", which is
      // also what the field means when omitted.
      body: JSON.stringify({
        message: message,
        reset_chat_history: !!(resetBox && resetBox.checked),
        model: (modelBox && modelBox.value) || ""
      })
    }).then(function (res) {
      if (resetBox) resetBox.checked = false;

      // A rejected turn (422/404/502...) answers with a plain JSON error, not
      // a stream, so it is read exactly as it was before streaming existed.
      const ctype = res.headers.get("content-type") || "";
      if (!res.ok || ctype.indexOf("text/event-stream") === -1) {
        return res.json().catch(function () { return null; }).then(function (body) {
          renderError(root, turns, res.status,
                      body || {error: {message: "Response was not JSON."}});
        });
      }

      const box = el("div", "turn");
      turns.appendChild(box);
      const log = liveLog(box, turns);
      let finalBody = null;
      let failure = null;

      return readEventStream(res, function (name, data) {
        if (name === "progress") { log.push(data); return; }
        if (name === "done") { finalBody = data; return; }
        if (name === "error") { failure = data; }
      }).then(function () {
        log.finish();
        if (failure) {
          box.remove();
          renderError(root, turns, failure.status || 0, failure);
          return;
        }
        if (!finalBody) {
          // The stream ended without a terminal frame. Say so rather than
          // leaving a turn that looks finished: edits may well have run, and
          // their verdicts are the thing that just went missing.
          renderError(root, turns, 0, {error: {message:
            "The connection ended before the turn reported its result. Any " +
            "edits it made are real and are on disk -- reload to see the " +
            "current state and its compliance check."}});
          return;
        }
        // Unchanged contract: the single verdict renderer, called once, on the
        // same payload the blocking endpoint returns.
        renderTurnBody(box, finalBody);
        turns.scrollTop = turns.scrollHeight;
        renderProvider(root, finalBody);
        refreshClip(root, finalBody.clips_changed || []);
      });
    }).catch(function (exc) {
      renderError(root, turns, 0, {error: {message: String(exc)}});
    }).then(function () {
      send.disabled = false;
      send.textContent = "Send";
    });
  });
}

/* --- "+" -> "Add files" menu ----------------------------------------------
 *
 * Pure progressive disclosure: no fetch, no navigation interception, nothing
 * for the fetch-target guard to look at. The <form> this reveals is a real
 * form with a real `/ui/...` action -- its submission is NEVER touched here,
 * so it works identically whether or not this function ever runs. With
 * scripting off, base.html's <noscript> override forces both panels open
 * instead, so nothing here is required for the feature to work, only for it
 * to start collapsed.
 */
function initAddMenu(root) {
  const toggle = root.querySelector("#add-toggle");
  const menuPanel = root.querySelector("#add-menu-panel");
  const filesToggle = root.querySelector("#add-files-toggle");
  const filesPanel = root.querySelector("#add-files-panel");
  if (!toggle || !menuPanel || !filesToggle || !filesPanel) return;

  toggle.addEventListener("click", function () {
    const open = menuPanel.classList.toggle("open");
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
  });
  filesToggle.addEventListener("click", function () {
    const open = filesPanel.classList.toggle("open");
    filesToggle.setAttribute("aria-expanded", open ? "true" : "false");
  });
}

/* --- context tabs --------------------------------------------------------
 *
 * A pure class swap. Every panel is server-rendered into the same response, so
 * switching tabs makes NO network call and never re-renders a compliance
 * verdict client-side -- what you see is what the server sent.
 *
 * Panels that can carry a FAIL / MANUAL / UNVERIFIED state are deliberately
 * not tabbed at all; dashboard.py pins them above the strip. A tab is a
 * collapsed panel by another name, and hiding a failing element behind one by
 * default is the thing this UI must not do.
 */
function initTabs(group) {
  const pairs = [];
  group.querySelectorAll("[data-tab-target]").forEach(function (btn) {
    const panel = document.getElementById(btn.getAttribute("data-tab-target"));
    if (panel) pairs.push({btn: btn, panel: panel});
  });
  pairs.forEach(function (pair) {
    pair.btn.addEventListener("click", function () {
      pairs.forEach(function (other) {
        const on = other === pair;
        other.btn.classList.toggle("active", on);
        other.btn.setAttribute("aria-selected", on ? "true" : "false");
        other.panel.classList.toggle("active", on);
      });
    });
  });
}

/* --- shell navigation ----------------------------------------------------
 *
 * Moving between a campaign, its comparison table and one of its clips swaps
 * ONLY the context column. The chat column is never unmounted, so the
 * conversation, the composer's contents and #provider-banner all survive --
 * which is the whole point of doing this rather than a full page load.
 *
 * Everything here is an enhancement over real links:
 *
 *  * links keep their href and are followed normally unless this code decides
 *    it can do better. Nothing is a button pretending to be a link.
 *  * pushState pushes EXACTLY the URL the link named, so every state stays
 *    addressable, bookmarkable and reloadable, and the server renders the same
 *    view for it.
 *  * every failure -- non-2xx, network error, a body that is not HTML, no
 *    context column, a chat column that no longer matches -- falls through to
 *    an ordinary navigation. The user always lands on the page they asked for;
 *    the worst case is that it costs a reload.
 *
 * The fragment is server-rendered HTML injected as-is. It is NOT re-rendered
 * here: dashboard.py builds the context column once and returns that same
 * string for both paths, so a swapped-in compliance panel is byte-identical to
 * the one a full load would have produced. A second client-side renderer for
 * the same verdicts is how MANUAL eventually gets drawn as a pass on one path
 * and not the other.
 */
const WORKSPACE_PREFIX = "/ui/campaigns/";
const WORKSPACE_HREF =
  /^\/ui\/campaigns\/[A-Za-z0-9][A-Za-z0-9._-]*(?:\/compare|\/clips\/candidate_[0-9]{2,3})?$/;

/* An allowlist, not a denylist. A link is swappable only if it is one of the
 * three known workspace shapes AND belongs to the campaign this chat panel is
 * bound to. A link to a DIFFERENT campaign is a different conversation, so it
 * is deliberately left as a full navigation -- keeping the chat mounted across
 * that would point the composer at the wrong campaign. */
function isWorkspaceHref(href, campaignId) {
  if (!href || !campaignId) return false;
  if (!WORKSPACE_HREF.test(href)) return false;
  const base = WORKSPACE_PREFIX + campaignId;
  return href === base || href.indexOf(base + "/") === 0;
}

function initShell(root) {
  const campaignId = root.dataset && root.dataset.campaignId;
  const column = document.querySelector(".context-col");
  // No container means no enhancement: every link then behaves as written.
  if (!campaignId || !column) return;

  function chatMounted() { return !!root.querySelector("#chat-form"); }

  function swap(href, push) {
    // The local prefix is written as a LITERAL here on purpose. The
    // fetch-target guard in tests/test_dashboard.py classifies a fetch by the
    // source text of its first argument and FAILS on one it cannot vouch for,
    // rather than waving it through -- so a URL assembled entirely from
    // variables would (correctly) break the build. `href` has already been
    // matched against WORKSPACE_HREF, so the tail is a campaign id plus at
    // most one of two known suffixes.
    fetch("/ui/campaigns/" + href.slice(WORKSPACE_PREFIX.length) + "?fragment=1", {
      headers: {"X-Requested-With": "workspace-fragment"}
    }).then(function (res) {
      if (!res.ok) throw new Error("HTTP " + res.status);
      const ctype = res.headers.get("content-type") || "";
      if (ctype.indexOf("text/html") === -1) throw new Error("not html");
      return res.text();
    }).then(function (markup) {
      const staging = document.createElement("div");
      staging.innerHTML = markup;
      const head = staging.querySelector(".context-head[data-chat-ready]");
      // The chat column is not part of a fragment -- it is what survives the
      // swap. If the target would not have had a composer (or would have had
      // one where we have none), keeping ours would leave a chat box sitting
      // over a campaign that answers 409. Hand off to a real navigation.
      if (!head) throw new Error("no context head");
      if ((head.getAttribute("data-chat-ready") === "1") !== chatMounted()) {
        throw new Error("chat availability differs");
      }
      column.innerHTML = markup;
      // The grid variant lives on .workspace, OUTSIDE the column, so the
      // fragment has to carry it as data. Without this a swap into the
      // comparison view kept the clip view's narrower column and clipped the
      // signal table -- the same URL rendering differently depending on how
      // you got there, which is exactly what pushing the real URL promises it
      // will not do.
      const shell = column.parentNode;
      if (shell && shell.className.indexOf("workspace") !== -1) {
        shell.className =
          ("workspace " + (head.getAttribute("data-workspace-class") || "")).trim();
      }
      // Re-wire the tabs inside the content that just arrived. The click
      // delegation below is on `column` itself, which is never replaced, so it
      // needs no re-wiring.
      column.querySelectorAll(".tabs[data-tabs]").forEach(initTabs);
      const title = head.getAttribute("data-page-title");
      if (title) document.title = title;
      if (push) history.pushState({workspace: href}, "", href);
      window.scrollTo(0, 0);
    }).catch(function () {
      window.location.href = href;
    });
  }

  column.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0) return;
    // Let the browser do what the user asked for: new tab, new window, save.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target && event.target.closest
      ? event.target.closest("a[href]") : null;
    if (!link || link.target || link.hasAttribute("download")) return;
    const href = link.getAttribute("href");
    if (!isWorkspaceHref(href, campaignId)) return;
    event.preventDefault();
    swap(href, true);
  });

  window.addEventListener("popstate", function () {
    const href = window.location.pathname;
    // Back out of the campaign entirely (or anywhere unrecognised) and this
    // stops guessing: a real load renders whatever that URL actually is.
    if (!isWorkspaceHref(href, campaignId)) { window.location.reload(); return; }
    swap(href, false);
  });
}


// Copy the post caption to the clipboard. Local-only by construction: the
// clipboard is the user's own machine, and this is the one thing the caption
// panel exists to make easy. Nothing is transmitted -- the whole point of the
// caption is that the USER pastes it into the platform, by hand, after
// reading it. Delegated so it survives the workspace fragment swap.
function initCaptionCopy() {
  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-copy-target]");
    if (!button) return;
    const source = document.getElementById(button.getAttribute("data-copy-target"));
    if (!source) return;
    const restore = button.textContent;
    const done = function (message) {
      button.textContent = message;
      window.setTimeout(function () { button.textContent = restore; }, 1600);
    };
    // select() + the clipboard API, not one or the other. If the API is
    // unavailable (older browser, insecure context) the text is at least
    // selected and Ctrl+C works -- a copy button that silently does nothing
    // is worse than no button.
    source.removeAttribute("disabled");
    source.select();
    source.setSelectionRange(0, source.value.length);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(source.value)
        .then(function () { done("Copied"); })
        .catch(function () { done("Press Ctrl+C"); });
    } else {
      done("Press Ctrl+C");
    }
  });
}


// ---- overlay editor -----------------------------------------------------
//
// Geometry is kept as FRACTIONS of the stage (0..1) in each box's dataset and
// mirrored into CSS percentages. The stage stands in for the frame, so the
// browser never learns the render resolution and never needs to: the same
// fractions are what ImageOverlay stores and what the renderer multiplies back
// up to 1080x1920.
//
// Height is never set. The <img> is width:100%/height:auto, so a box takes the
// image's own aspect exactly as `scale=W:-2` will at render time. A preview
// that disagreed with the render about proportions would be worse than none.
function initOverlayEditor(root) {
  const stage = root.querySelector("#ov-stage");
  const status = root.querySelector("#ov-status");
  const campaignId = root.getAttribute("data-campaign-id");
  const clipId = root.getAttribute("data-clip-id");
  if (!stage) return;

  function say(text) { if (status) status.textContent = text; }

  function place(box) {
    box.style.left = (parseFloat(box.dataset.x) * 100) + "%";
    box.style.top = (parseFloat(box.dataset.y) * 100) + "%";
    box.style.width = (parseFloat(box.dataset.width) * 100) + "%";
    box.style.opacity = box.dataset.opacity;
  }
  stage.querySelectorAll(".ov-box").forEach(place);

  function selected() {
    return stage.querySelector(".ov-box.selected");
  }

  root.querySelector("#ov-add").addEventListener("click", function () {
    const name = root.querySelector("#ov-image").value;
    if (!name) return;
    const box = document.createElement("div");
    box.className = "ov-box selected";
    box.dataset.image = name;
    box.dataset.x = "0.06";
    box.dataset.y = "0.06";
    box.dataset.width = "0.22";
    box.dataset.opacity = String(root.querySelector("#ov-opacity").value / 100);
    const img = document.createElement("img");
    img.src = "/ui/campaigns/" + encodeURIComponent(campaignId)
            + "/asset?name=" + encodeURIComponent(name);
    img.alt = "";
    const handle = document.createElement("span");
    handle.className = "ov-handle";
    handle.setAttribute("data-resize", "1");
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "ov-remove";
    remove.textContent = "\u00d7";
    box.appendChild(img);
    box.appendChild(handle);
    box.appendChild(remove);
    stage.querySelectorAll(".ov-box").forEach(function (b) { b.classList.remove("selected"); });
    stage.appendChild(box);
    place(box);
    say("Added. Drag it into place, then save.");
  });

  root.querySelector("#ov-opacity").addEventListener("input", function (event) {
    const box = selected();
    if (!box) { say("Select an overlay first, then set its opacity."); return; }
    box.dataset.opacity = String(event.target.value / 100);
    box.style.opacity = box.dataset.opacity;
  });

  stage.addEventListener("click", function (event) {
    const remove = event.target.closest(".ov-remove");
    if (remove) {
      remove.closest(".ov-box").remove();
      say("Removed. Save to apply.");
      return;
    }
    const box = event.target.closest(".ov-box");
    if (!box) return;
    stage.querySelectorAll(".ov-box").forEach(function (b) { b.classList.remove("selected"); });
    box.classList.add("selected");
  });

  // One pointer handler for move AND resize. Pointer events rather than mouse
  // so a touch drag works, and setPointerCapture so releasing outside the
  // stage ends the drag instead of leaving a box glued to the cursor.
  let drag = null;

  stage.addEventListener("pointerdown", function (event) {
    const box = event.target.closest(".ov-box");
    if (!box) return;
    const rect = stage.getBoundingClientRect();
    drag = {
      box: box,
      mode: event.target.hasAttribute("data-resize") ? "resize" : "move",
      rect: rect,
      // Offset from the box's own origin, so a drag does not snap the box's
      // corner to the cursor on the first move.
      offsetX: (event.clientX - rect.left) / rect.width - parseFloat(box.dataset.x),
      offsetY: (event.clientY - rect.top) / rect.height - parseFloat(box.dataset.y)
    };
    box.setPointerCapture(event.pointerId);
    event.preventDefault();
  });

  stage.addEventListener("pointermove", function (event) {
    if (!drag) return;
    const rect = drag.rect;
    const fx = (event.clientX - rect.left) / rect.width;
    const fy = (event.clientY - rect.top) / rect.height;
    if (drag.mode === "resize") {
      const left = parseFloat(drag.box.dataset.x);
      drag.box.dataset.width = String(Math.max(0.03, Math.min(1 - left, fx - left)));
    } else {
      const clamp = function (v) { return Math.max(0, Math.min(1, v)); };
      drag.box.dataset.x = String(clamp(fx - drag.offsetX));
      drag.box.dataset.y = String(clamp(fy - drag.offsetY));
    }
    place(drag.box);
  });

  stage.addEventListener("pointerup", function () { drag = null; });
  stage.addEventListener("pointercancel", function () { drag = null; });

  root.querySelector("#ov-save").addEventListener("click", function () {
    const overlays = Array.prototype.slice.call(stage.querySelectorAll(".ov-box"))
      .map(function (box) {
        return {
          image: box.dataset.image,
          x: parseFloat(box.dataset.x),
          y: parseFloat(box.dataset.y),
          width: parseFloat(box.dataset.width),
          opacity: parseFloat(box.dataset.opacity)
        };
      });
    say("Re-rendering from the original footage. This takes a moment.");
    fetch("/ui/campaigns/" + encodeURIComponent(campaignId) + "/clips/"
          + encodeURIComponent(clipId) + "/overlays", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ overlays: overlays })
    }).then(function (response) {
      return response.json().then(function (body) {
        return { ok: response.ok, body: body };
      });
    }).then(function (result) {
      if (!result.ok) {
        say("Could not save: " + (result.body.error || "unknown error"));
        return;
      }
      // Reload rather than patch: the render changed the clip file, its
      // compliance verdict, its revision and its README. Showing a stale
      // verdict beside a clip that was just re-encoded is the exact failure
      // the pinned compliance panel exists to prevent.
      window.location.reload();
    }).catch(function (err) { say("Could not save: " + err); });
  });
}

document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll(".sidebar[data-campaign-id]").forEach(initChat);
  document.querySelectorAll(".tabs[data-tabs]").forEach(initTabs);
  document.querySelectorAll(".sidebar[data-campaign-id]").forEach(initShell);
  document.querySelectorAll(".sidebar[data-campaign-id]").forEach(initAddMenu);
  initCaptionCopy();
  document.querySelectorAll("#overlay-editor").forEach(initOverlayEditor);
});
