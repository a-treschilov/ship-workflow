import { renderAnalytics } from "./analytics.js";
import { renderOverview } from "./overview.js";
import { $, state, node, fmt, number, showDialog } from "./common.js";
import { getRuns, getSnapshot, getAnalysis, getArtifact } from "./api.js";
import { renderActivity } from "./activity.js";

$("close-dialog").onclick = () => $("dialog").close();
document.documentElement.dataset.theme =
  localStorage.getItem("run-explorer-theme") ||
  (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
$("theme").onclick = () => {
  const theme =
    document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = theme;
  localStorage.setItem("run-explorer-theme", theme);
};
function renderRuns() {
  const list = $("runs");
  list.replaceChildren();
  const search = $("search").value.toLowerCase(),
    workflow = $("filter").value,
    status = $("status-filter").value;
  const runs = state.runs.filter(
    (r) =>
      (!workflow || r.workflow === workflow) &&
      (!status || r.statuses.includes(status)) &&
      `${r.id} ${r.goal}`.toLowerCase().includes(search),
  );
  $("count").textContent = runs.length;
  for (const r of runs) {
    const b = node(
      "button",
      "run" +
        (state.selected?.id === r.id && state.selected?.workflow === r.workflow
          ? " selected"
          : ""),
    );
    b.append(
      node("span", "run-type", r.workflow),
      node("strong", "", r.goal),
      node(
        "small",
        "",
        `${r.statuses.join(", ") || "Unknown"} · ${fmt(r.updated * 1000)}`,
      ),
    );
    b.onclick = () => {
      state.selected = { id: r.id, workflow: r.workflow };
      state.snapshot = null;
      state.analysis = null;
      refresh();
    };
    list.append(b);
  }
  if (!runs.length) list.append(node("p", "", "No runs found."));
}
async function artifact(path) {
  const box = node("div", "dialog-content", "Loading…");
  showDialog(path, box);
  try {
    const result = await getArtifact(state.selected, path);
    let content = result.content;
    try {
      content = JSON.stringify(JSON.parse(content), null, 2);
    } catch {}
    box.replaceChildren(node("pre", "", content));
  } catch (e) {
    box.textContent = e.message;
  }
}
function renderArtifacts() {
  const list = $("artifact-list");
  list.replaceChildren();
  const query = $("artifact-search").value.toLowerCase();
  for (const f of state.snapshot.artifacts.filter((x) =>
    x.id.toLowerCase().includes(query),
  )) {
    const b = node("button", "artifact", `${f.id} · ${number(f.size)} bytes`);
    b.onclick = () => artifact(f.id);
    list.append(b);
  }
}
function render() {
  const expanded = [...document.querySelectorAll("#analytics details")].map(
    (d, i) => (d.open ? i : -1),
  );
  renderRuns();
  const s = state.snapshot;
  if (!s) {
    $("empty").hidden = false;
    $("content").hidden = true;
    return;
  }
  $("empty").hidden = true;
  $("content").hidden = false;
  $("run-type").textContent = `${s.workflow.toUpperCase()} / ${s.id}`;
  $("title").textContent =
    s.meta.goal ||
    s.meta.description ||
    s.contract.goal ||
    s.contract.objective ||
    s.meta.plan_path ||
    s.id;
  $("subtitle").textContent = `Started ${fmt(s.meta.started_at)}`;
  const valid = state.analysis?.data?.telemetry?.run_completed;
  const openCount = Object.values(s.completion?.repos || {}).reduce(
    (total, repo) =>
      total +
      (Array.isArray(repo?.open_findings) ? repo.open_findings.length : 0),
    0,
  );
  const completionLabel = openCount
    ? `Completion recorded · ${openCount} open findings`
    : "Completion recorded";
  $("overall").textContent = s.completion
    ? valid === true
      ? `${completionLabel} · seals valid`
      : valid === false
        ? `${completionLabel} · seals invalid`
        : `${completionLabel} · checking`
    : "No recorded completion";
  $("warnings").textContent = [
    ...new Set([
      ...(s.warnings || []),
      ...(state.analysis?.data?.telemetry?.warnings || []),
    ]),
  ].join(" · ");
  renderAnalytics();
  renderOverview();
  renderActivity();
  renderArtifacts();
  document.querySelectorAll("#analytics details").forEach((d, i) => {
    d.open = expanded.includes(i);
  });
}
for (const button of document.querySelectorAll("[data-tab]"))
  button.onclick = () => {
    state.tab = button.dataset.tab;
    for (const b of document.querySelectorAll("[data-tab]"))
      b.classList.toggle("active", b === button);
    for (const id of ["overview", "analytics", "activity", "artifacts"])
      $(id).hidden = id !== state.tab;
  };
for (const id of ["search", "filter", "status-filter"])
  $(id).oninput = renderRuns;
for (const id of ["repo-filter", "slice-filter", "phase-filter", "sort"])
  $(id).onchange = renderActivity;
$("artifact-search").oninput = renderArtifacts;
async function refresh() {
  if (state.busy) return;
  state.busy = true;
  try {
    const runs = await getRuns();
    state.runs = runs;
    const filter = $("status-filter"),
      chosen = filter.value,
      statuses = [...new Set(runs.flatMap((r) => r.statuses))].sort();
    if (
      [...filter.options]
        .slice(1)
        .map((o) => o.value)
        .join("|") !== statuses.join("|")
    ) {
      filter.replaceChildren(
        new Option("All states", ""),
        ...statuses.map((s) => new Option(s, s)),
      );
      filter.value = chosen;
    }
    if (!state.selected && runs.length)
      state.selected = { workflow: runs[0].workflow, id: runs[0].id };
    if (state.selected) {
      const selected = state.selected;
      const snap = await getSnapshot(selected);
      if (selected !== state.selected) return;
      state.snapshot = snap;
      render();
      const analysis = await getAnalysis(selected, snap.signature);
      if (selected !== state.selected) return;
      state.analysis = analysis;
    }
    $("connection").textContent = "● Connected";
    $("connection").className = "connection";
    render();
  } catch (e) {
    $("connection").textContent = "● Disconnected · retrying";
    $("connection").className = "connection offline";
  } finally {
    state.busy = false;
  }
}
refresh();
setInterval(refresh, 2000);
