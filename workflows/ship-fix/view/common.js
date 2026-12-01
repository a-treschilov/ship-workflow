"use strict";
const $ = (id) => document.getElementById(id);
const state = {
  runs: [],
  selected: null,
  snapshot: null,
  analysis: null,
  busy: false,
  tab: "overview",
};
const node = (tag, cls, value) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (value != null) n.textContent = String(value);
  return n;
};
const date = (value) => {
  const n = Date.parse(value || "");
  return Number.isFinite(n) ? n : null;
};
const fmt = (value) => (value ? new Date(value).toLocaleString() : "Unknown");
const usd = (cost) =>
  cost?.estimated_usd != null
    ? `$${cost.estimated_usd.toFixed(2)}`
    : cost?.known_usd != null
      ? `$${cost.known_usd.toFixed(2)} (partial)`
      : "Unavailable";
const number = (value) =>
  typeof value === "number" ? value.toLocaleString() : "Unavailable";
function duration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "Unavailable";
  seconds = Math.floor(seconds);
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
}
const phaseStatus = (p) => p.end?.status || (p.start ? "open" : "unknown");
const phaseDuration = (p) => {
  const a = date(p.start?.at),
    b = date(p.end?.at);
  return a !== null && b !== null && b >= a ? (b - a) / 1000 : null;
};
const labels = {
  initialized: "Initialized",
  ready: "Ready for implementation",
  implemented: "Implementation recorded",
  "edited-unverified": "Changes awaiting checks",
  "pre-review-passed": "Ready for review",
  "needs-fix": "Review fixes needed",
  reviewed: "Review recorded",
  "reviewed-with-findings": "Review accepted with findings",
  "gates-passed": "Checks passed",
  verified: "Requirements verified",
  blocked: "Blocked",
  "preflight-blocked": "Preflight blocked",
  capped: "Repair budget exhausted",
  handoff: "Handed off",
  accepted: "Accepted",
};
const next = {
  initialized: "Preflight, implementation, review, checks and acceptance",
  ready: "Implementation, review, checks and acceptance",
  implemented: "Pre-review checks, review, checks and acceptance",
  "edited-unverified": "Pre-review checks, fresh review, checks and acceptance",
  "pre-review-passed": "Review, checks and acceptance",
  "needs-fix": "Address findings, repeat review and checks, then acceptance",
  reviewed: "Run required checks and assess requirements",
  "reviewed-with-findings": "Run required checks and assess requirements",
  "gates-passed": "Assess requirements and verify",
  verified: "Await completion certificate",
  blocked: "Resolve the recorded blocker before continuing",
  "preflight-blocked": "Resolve the preflight blocker",
  capped: "Review budget decision required",
  handoff: "Review the handoff before continuing",
  accepted: "Repository-wide review and checks",
};
function showDialog(title, content) {
  $("dialog-title").textContent = title;
  $("dialog-body").replaceChildren(content);
  $("dialog").showModal();
}

function card(label, value, note) {
  const e = node("div", "stat");
  e.append(node("span", "", label), node("strong", "", value));
  if (note) e.append(node("small", "", note));
  return e;
}
function section(title) {
  const e = node("section", "panel");
  e.append(node("h2", "", title));
  return e;
}
function statusCard(repo, completion) {
  const s = repo.state || {},
    e = node("article", "repo-card");
  const status = s.status;
  e.append(
    node("h3", "", repo.name),
    node("strong", "status", labels[status] || status || "No state recorded"),
  );
  if (completion && status === "verified")
    e.append(node("p", "", "Recorded as verified"));
  else if (!s.reason)
    e.append(node("p", "", next[status] || "Next step unavailable"));
  if (
    s.reason &&
    ["blocked", "preflight-blocked", "capped", "handoff"].includes(status)
  )
    e.append(node("p", "warning", s.reason));
  const open = state.snapshot.phases.filter(
    (p) =>
      p.repo === repo.name &&
      !p.slice_id &&
      phaseStatus(p) === "open" &&
      date(p.start?.at) !== null &&
      (date(s.at) === null || date(p.start.at) > date(s.at)),
  );
  for (const phase of open)
    e.append(
      node(
        "p",
        "",
        `Latest open phase: ${phase.phase || phase.id} · started ${fmt(phase.start.at)}`,
      ),
    );
  if (
    Number.isInteger(s.review_fix_count) &&
    Number.isInteger(s.review_fix_limit)
  )
    e.append(
      node(
        "small",
        "",
        `Review repairs ${s.review_fix_count} / ${s.review_fix_limit} used`,
      ),
    );
  return e;
}

export {
  $,
  state,
  node,
  date,
  fmt,
  usd,
  number,
  duration,
  phaseStatus,
  phaseDuration,
  labels,
  next,
  showDialog,
  card,
  section,
  statusCard,
};
