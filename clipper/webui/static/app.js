/* Chat sidebar for the Clipper Agent dashboard.
 *
 * Talks to the frozen contract at POST /chat/{campaign_id} and renders what it
 * gets back. Three rules this file exists to honour:
 *
 *  1. compliance[] is the answer. `reply` is prose and is NEVER parsed for
 *     state, never allowed to contradict a verdict.
 *  2. MANUAL is not a pass. Every element status is rendered verbatim.
 *  3. A 502/503 does not mean nothing happened. If the error body carries a
 *     `partial` sibling, its compliance array is rendered exactly as on a 200.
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
  } else if ((body.tool_calls || []).some(function (c) { return c.mutating; })) {
    container.appendChild(el("p", "banner banner-warn",
      "An edit ran but no compliance verdict came back. Treat this clip as unchecked, not as a pass."));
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

function refreshClip(root, clipsChanged) {
  const clipId = root.dataset.clipId;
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
      fresh.appendChild(renderComplianceEntry({
        clip_id: state.clip_id,
        status: state.status,
        after_tool: "",
        after_tool_ok: state.after_tool_ok,
        violations: state.violations,
        report: state.report,
        error: state.after_tool_ok ? "" : state.message
      }));
      const old = panel.querySelector(".live-recheck");
      if (old) old.remove();
      fresh.className = "live-recheck";
      panel.appendChild(fresh);
    })
    .catch(function () { /* the server-rendered verdict above stays authoritative */ });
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
    box.appendChild(el("p", "banner banner-danger", PARTIAL_NOTICE));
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
  const resetBox = root.querySelector("#chat-reset");
  const send = root.querySelector("#chat-send");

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

    fetch("/chat/" + encodeURIComponent(root.dataset.campaignId), {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({message: message, reset: !!(resetBox && resetBox.checked)})
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (body) {
        return {ok: res.ok, status: res.status, body: body};
      });
    }).then(function (out) {
      if (resetBox) resetBox.checked = false;
      if (!out.body) {
        renderError(root, turns, out.status, {error: {message: "Response was not JSON."}});
        return;
      }
      if (out.ok) {
        const box = el("div", "turn");
        renderTurnBody(box, out.body);
        turns.appendChild(box);
        turns.scrollTop = turns.scrollHeight;
        renderProvider(root, out.body);
        refreshClip(root, out.body.clips_changed || []);
      } else {
        renderError(root, turns, out.status, out.body);
      }
    }).catch(function (exc) {
      renderError(root, turns, 0, {error: {message: String(exc)}});
    }).then(function () {
      send.disabled = false;
      send.textContent = "Send";
    });
  });
}

document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll(".sidebar[data-campaign-id]").forEach(initChat);
});
