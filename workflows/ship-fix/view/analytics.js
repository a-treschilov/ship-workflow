import {
  $,
  state,
  node,
  date,
  fmt,
  usd,
  number,
  duration,
  phaseStatus,
  card,
  section,
  statusCard,
} from "./common.js";

export function renderAnalytics() {
  const s = state.snapshot,
    report = state.analysis?.data,
    tel = report?.telemetry || {},
    box = $("analytics");
  box.replaceChildren();
  const repos = section("Repository progress"),
    grid = node("div", "repo-grid");
  for (const r of s.summary?.repos || [])
    grid.append(statusCard(r, !!s.completion));
  if (!grid.childNodes.length)
    grid.append(node("p", "", "No repository state recorded."));
  repos.append(grid);
  $("activity-summary").replaceChildren(repos);
  const events = [];
  for (const p of s.phases) {
    for (const e of [p.start, p.end])
      if (date(e?.at) !== null)
        events.push({
          at: e.at,
          text: `${p.repo || "Run-wide"} · ${p.phase || p.id} · ${e.event} ${e.status || ""}`,
        });
  }
  for (const item of s.states)
    if (date(item.data.at) !== null)
      events.push({
        at: item.data.at,
        text: `${item.data.repo || item.path.split("/")[0]} · ${item.data.status || "state"}`,
      });
  if (s.completion?.at)
    events.push({ at: s.completion.at, text: "Run · completion recorded" });
  events.sort((a, b) => date(b.at) - date(a.at));
  const last = events[0],
    start = date(s.meta.started_at),
    end = date(s.completion?.at),
    lastTime = date(last?.at);
  const stats = node("div", "stats");
  const contexts = (tel.ocx?.orchestrator?.roots || [])
    .filter((r) => r.context)
    .sort((a, b) => date(b.context.at) - date(a.context.at));
  const context = contexts[0]?.context;
  stats.append(
    card(
      end ? "Elapsed" : "Observation window",
      duration(
        start !== null && (end ?? lastTime) !== null
          ? ((end ?? lastTime) - start) / 1000
          : null,
      ),
      `${fmt(s.meta.started_at)} → ${fmt(end ? s.completion.at : last?.at)}`,
    ),
    card("Last event", last ? fmt(last.at) : "Unavailable", last?.text),
  );
  if (context)
    stats.append(
      card(
        "Orchestrator context",
        `${Math.round((context.input_tokens / context.window_tokens) * 100)}%`,
        `${number(context.input_tokens)} / ${number(context.window_tokens)} · ${fmt(context.at)}`,
      ),
    );
  box.append(stats);
  const groups = section("Repository and slice costs"),
    groupTable = node("table", "usage-table"),
    groupHead = node("tr", "");
  for (const label of [
    "Scope",
    "Fresh input",
    "Cache read",
    "Cache write",
    "Output",
    "Est. USD",
  ])
    groupHead.append(node("th", "", label));
  groupTable.append(groupHead);
  for (const repo of tel.repositories || []) {
    for (const item of [
      repo,
      ...(tel.slices || []).filter((slice) => slice.repo === repo.repo),
    ]) {
      const row = node("tr", item.slice_id ? "slice-row" : "repo-row");
      row.append(
        node(
          "td",
          "",
          item.slice_id ? `${item.repo} / ${item.slice_id}` : item.repo,
        ),
      );
      for (const field of [
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
      ])
        row.append(node("td", "", number(item.usage?.[field])));
      row.append(node("td", "", usd(item.cost)));
      groupTable.append(row);
    }
  }
  if ((tel.repositories || []).length) {
    const wrap = node("div", "table-wrap");
    wrap.append(groupTable);
    groups.append(
      wrap,
      node(
        "p",
        "",
        "Repository totals include slice phases and repository-level phases.",
      ),
    );
  } else groups.append(node("p", "", "Repository usage unavailable."));
  box.append(groups);
  const metrics = section("Token usage");
  if (!report) {
    metrics.append(
      node(
        "p",
        state.analysis?.error ? "warning" : "",
        state.analysis?.error
          ? `Analysis error: ${state.analysis.error}`
          : "Analysis in progress…",
      ),
    );
  } else {
    const window = tel.window || {};
    metrics.append(
      node(
        "p",
        "",
        `Estimated USD · phases ${usd(tel.cost)} · orchestrator ${usd(tel.ocx?.orchestrator?.cost)} · observed total ${usd(tel.total_cost)} · configured model rates`,
      ),
    );
    metrics.append(
      node(
        "p",
        "",
        `Recorded agent phases and orchestrator session during ${window.complete ? "the recorded run" : "the observation window"} · ${fmt(window.start)} → ${fmt(window.end)} · ${tel.accounting_complete ? "Phase accounting complete" : "Phase accounting partial"} · Whole-run accounting incomplete`,
      ),
    );
    const table = node("table", "usage-table"),
      head = node("tr", "");
    for (const label of [
      "Role / phase",
      "Actual model",
      "Requests",
      "Fresh input",
      "Cache read",
      "Cache write",
      "Output",
      "Est. USD",
    ])
      head.append(node("th", "", label));
    table.append(head);
    const agentPhases = (tel.phases || []).filter((p) =>
      [
        "implement",
        "review-fix",
        "gate-fix",
        "review",
        "checker",
        "slicer",
      ].includes(p.phase),
    );
    const rows = agentPhases.map((p) => ({
      label: `${p.phase} · ${p.repo || "Run-wide"}${p.slice_id ? " / " + p.slice_id : ""} · ${p.status}${p.end_reason ? " · " + p.end_reason : ""} · ${duration(p.duration_seconds)}`,
      models: p.models,
      requests: p.requests === 0 && !p.usage_complete ? null : p.requests,
      usage: p.usage,
      reasons: [
        ...(p.configured_model
          ? [`Configured model: ${p.configured_model}`]
          : p.configured_model_reason
            ? [p.configured_model_reason]
            : []),
        ...Object.entries(p.identity_reasons || {}).map(
          ([key, value]) => `${key}: ${value}`,
        ),
        ...(p.usage_source ? [p.usage_source] : []),
        ...(p.usage_reasons || []),
        ...(p.usage_disagreement ? ["Saved and local usage disagree"] : []),
        ...(p.source_comparisons?.length ||
        Object.keys(p.source_comparison?.disagreements || {}).length ||
        Object.keys(p.ocx?.vs_transcript?.disagreements || {}).length
          ? ["Usage sources disagree"]
          : []),
      ],
      complete: p.usage_complete,
      breakdown: p.model_breakdown,
      subtotals: p.known_subtotals,
      cost: p.cost,
    }));
    const orch = tel.ocx?.orchestrator;
    rows.push({
      label: "Orchestrator",
      models: Array.isArray(orch?.models)
        ? orch.models
        : Object.keys(orch?.models || {}),
      requests: orch?.requests,
      usage: orch
        ? {
            ...orch,
            input_tokens: orch.input_tokens ?? orch.fresh_input_tokens,
          }
        : null,
      reasons: orch
        ? [
            ...(orch.usage_source || tel.ocx?.join
              ? [orch.usage_source || tel.ocx.join]
              : []),
            ...(orch.requests == null && Number.isInteger(orch.known_requests)
              ? [`Known requests: ${number(orch.known_requests)}`]
              : []),
            ...(orch.reasons || []),
            ...(tel.ocx?.orchestrator_disagreement
              ? ["Saved and local usage disagree"]
              : []),
            ...(orch.source_comparisons?.length ||
            Object.keys(orch.source_comparison?.disagreements || {}).length
              ? ["Usage sources disagree"]
              : []),
          ]
        : [tel.ocx?.reason || "No correlated orchestrator session"],
      complete: orch?.complete,
      breakdown: orch?.model_breakdown,
      subtotals: orch?.known_subtotals,
      cost: orch?.cost,
    });
    for (const item of rows) {
      const tr = node("tr", "");
      const model = item.models?.length ? item.models.join(", ") : "Unknown";
      const reason = [
        item.complete ? "Usage complete for this scope" : "Usage incomplete",
        ...(item.reasons || []),
        ...(item.cost?.reasons || []),
      ].join(" · ");
      const role = node("td", "");
      role.append(node("strong", "", item.label), node("small", "", reason));
      for (const [field, sum] of Object.entries(item.subtotals || {}))
        if (sum.known_requests < sum.observed_requests)
          role.append(
            node(
              "small",
              "",
              `${field}: known ${number(sum.tokens)} across ${number(sum.known_requests)} / ${number(sum.observed_requests)} requests`,
            ),
          );
      tr.append(
        role,
        node("td", "", model),
        node("td", "", number(item.requests)),
      );
      for (const field of [
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
      ])
        tr.append(node("td", "", number(item.usage?.[field])));
      tr.append(node("td", "", usd(item.cost)));
      table.append(tr);
      for (const part of item.breakdown || []) {
        const sub = node("tr", "model-breakdown");
        sub.append(
          node("td", "", "↳ Model breakdown"),
          node("td", "", part.model),
          node("td", "", number(part.requests)),
        );
        for (const field of [
          "input_tokens",
          "cache_read_input_tokens",
          "cache_creation_input_tokens",
          "output_tokens",
        ])
          sub.append(node("td", "", number(part.usage?.[field])));
        sub.append(node("td", "", usd(part.cost)));
        table.append(sub);
      }
    }
    const wrap = node("div", "table-wrap");
    wrap.append(table);
    metrics.append(wrap);
    if (contexts.length > 1) {
      const history = node("details", "context-history");
      history.append(node("summary", "", "Orchestrator context by session"));
      for (const root of contexts)
        history.append(
          node(
            "p",
            "",
            `${root.session_id || root.thread_id} · ${number(root.context.input_tokens)} / ${number(root.context.window_tokens)} · ${fmt(root.context.at)}`,
          ),
        );
      metrics.append(history);
    }
    if (tel.timing)
      metrics.append(
        node(
          "p",
          "",
          `Agent phase time ${duration(tel.timing.agent_service_seconds)} · Checks ${duration(tel.timing.gate_seconds)} · User wait ${duration(tel.timing.user_wait_seconds)} · Overlap ${duration(tel.timing.overlap_seconds)}`,
        ),
      );
    if (state.analysis.stale)
      metrics.append(node("p", "warning", "Analysis may be outdated."));
  }
  box.append(metrics);
  const findings = report?.insights?.open_findings || [];
  if (findings.length) {
    const panel = section(`Open findings (${findings.length})`);
    for (const f of findings) {
      const status = f.deferral
        ? `Deferred by user · review ${f.deferral.review_round} · ${f.deferral.reason}`
        : f.accepted_by_user
          ? "Accepted by user"
          : "Open";
      panel.append(
        node(
          "p",
          "warning",
          `${f.repo} · ${f.scope} · ${f.id} · ${f.severity} · ${f.file}:${f.line} · ${f.description} · ${f.failure_scenario} · ${status}`,
        ),
      );
    }
    $("activity-summary").append(panel);
  }
  const open = s.phases.filter((p) => phaseStatus(p) === "open");
  if (open.length) {
    const panel = section("Open phase records");
    panel.append(
      node(
        "p",
        "",
        "These starts have no recorded end. Later state may supersede them.",
      ),
    );
    for (const p of open)
      panel.append(
        node(
          "div",
          "row",
          `${p.repo || "Run-wide"} · ${p.phase || p.id} · started ${fmt(p.start?.at)}`,
        ),
      );
    $("activity-summary").append(panel);
  }
}
