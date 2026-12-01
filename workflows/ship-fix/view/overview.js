import {
  $,
  state,
  node,
  fmt,
  usd,
  number,
  duration,
  labels,
  card,
  section,
} from "./common.js";
import { renderActivity } from "./activity.js";

export function renderOverview() {
  const s = state.snapshot,
    t = state.analysis?.data?.telemetry || {},
    box = $("overview");
  box.replaceChildren();
  const stats = node("div", "stats");
  stats.append(
    card(
      "Observed total",
      usd(t.total_cost),
      "Estimated · agent phases and orchestrator",
    ),
    card(
      t.window?.complete ? "Elapsed" : "Observation window",
      duration(t.timing?.observation_seconds),
      `${fmt(t.window?.start)} → ${fmt(t.window?.end)}`,
    ),
  );
  box.append(stats);
  const metrics = section("Token usage"),
    table = node("table", "usage-table"),
    head = node("tr", "");
  for (const label of [
    "Scope",
    "Fresh input",
    "Cache read",
    "Cache write",
    "Output",
    "Est. USD",
  ])
    head.append(node("th", "", label));
  table.append(head);
  const orch = t.ocx?.orchestrator;
  for (const item of [
    { name: "Agent phases", usage: t.usage, cost: t.cost },
    {
      name: "Orchestrator",
      usage: orch
        ? {
            ...orch,
            input_tokens: orch.input_tokens ?? orch.fresh_input_tokens,
          }
        : null,
      cost: orch?.cost,
    },
  ]) {
    const row = node("tr", "");
    row.append(node("td", "", item.name));
    for (const field of [
      "input_tokens",
      "cache_read_input_tokens",
      "cache_creation_input_tokens",
      "output_tokens",
    ])
      row.append(node("td", "", number(item.usage?.[field])));
    row.append(node("td", "", usd(item.cost)));
    table.append(row);
  }
  const wrap = node("div", "table-wrap");
  wrap.append(table);
  metrics.append(
    wrap,
    node(
      "p",
      "",
      state.analysis?.error
        ? `Analysis error: ${state.analysis.error}`
        : state.analysis?.data
          ? state.analysis.stale
            ? "Analysis may be outdated."
            : "Estimated from observed requests and configured rates. Whole-run accounting is incomplete."
          : "Analysis in progress…",
    ),
  );
  box.append(metrics);
  const entries = new Map();
  for (const schedule of s.schedules || []) {
    const repo = schedule.data.repo;
    if (!repo) continue;
    for (const item of schedule.data.slices || [])
      entries.set(JSON.stringify([repo, item.id]), {
        repo,
        id: item.id,
        title: item.title,
      });
  }
  for (const item of s.summary?.slices || []) {
    const parts = item.path.split("/slices/");
    if (parts.length !== 2) continue;
    const key = JSON.stringify(parts);
    entries.set(key, {
      ...entries.get(key),
      repo: parts[0],
      id: parts[1],
      state: item.state,
    });
  }
  for (const item of t.slices || []) {
    const key = JSON.stringify([item.repo, item.slice_id]);
    entries.set(key, {
      ...entries.get(key),
      repo: item.repo,
      id: item.slice_id,
      metrics: item,
    });
  }
  const repos = new Map(
    (s.summary?.repos || []).map((r) => [r.name, { state: r.state }]),
  );
  for (const item of s.states || []) {
    const match = item.path.match(/^([^/]+)\/state-\d+\.json$/);
    if (match)
      repos.set(match[1], { ...repos.get(match[1]), state: item.data });
  }
  for (const item of t.repositories || [])
    repos.set(item.repo, { ...repos.get(item.repo), metrics: item });
  for (const item of entries.values())
    if (!repos.has(item.repo)) repos.set(item.repo, {});
  const panel = section("Repositories and slices"),
    tab = node("table", "usage-table"),
    sliceHead = node("tr", "");
  for (const label of [
    "Repository / slice",
    "Status",
    "Fresh input",
    "Output",
    "Est. USD",
  ])
    sliceHead.append(node("th", "", label));
  tab.append(sliceHead);
  function addRow(repo, id, title, status, metrics) {
    const row = node("tr", id ? "slice-row" : "repo-row"),
      cell = node("td", ""),
      button = node("button", "slice-link", title);
    button.onclick = () => {
      document.querySelector('[data-tab="activity"]').click();
      $("repo-filter").value = repo;
      $("slice-filter").value = "";
      renderActivity();
      if (id) {
        $("slice-filter").value = id;
        renderActivity();
      }
    };
    cell.append(button);
    if (id && title !== id) cell.append(node("small", "", id));
    row.append(
      cell,
      node(
        "td",
        "",
        labels[status] || status || (id ? "Pending" : "No state recorded"),
      ),
      node("td", "", number(metrics?.usage?.input_tokens)),
      node("td", "", number(metrics?.usage?.output_tokens)),
      node("td", "", usd(metrics?.cost)),
    );
    tab.append(row);
  }
  for (const [repo, item] of repos) {
    addRow(repo, null, repo, item.state?.status, item.metrics);
    for (const slice of entries.values())
      if (slice.repo === repo)
        addRow(
          repo,
          slice.id,
          slice.title || slice.id,
          slice.state?.status,
          slice.metrics,
        );
  }
  if (repos.size) {
    const wrap = node("div", "table-wrap");
    wrap.append(tab);
    panel.append(
      wrap,
      node(
        "p",
        "",
        "Repository totals include their slices and repository-level phases. Run-wide phases and orchestrator usage are shown in Analytics.",
      ),
    );
  } else panel.append(node("p", "", "No repository state recorded."));
  box.append(panel);
}
