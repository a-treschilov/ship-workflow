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
  phaseDuration,
  showDialog,
} from "./common.js";

export function renderActivity() {
  const list = $("phase-list");
  list.replaceChildren();
  const all = state.snapshot.phases,
    filter = $("repo-filter"),
    selected = filter.value,
    names = [
      ...new Set(
        [
          ...all.map((p) => p.repo),
          ...(state.snapshot.summary?.repos || []).map((r) => r.name),
          ...(state.snapshot.states || []).map(
            (x) => x.path.match(/^([^/]+)\/state-\d+\.json$/)?.[1],
          ),
          ...(state.snapshot.schedules || []).map((x) => x.data.repo),
        ].filter(Boolean),
      ),
    ].sort();
  if (
    [...filter.options]
      .slice(1)
      .map((x) => x.value)
      .join("|") !== names.join("|")
  ) {
    filter.replaceChildren(
      new Option("All repositories", ""),
      ...names.map((x) => new Option(x, x)),
    );
    filter.value = selected;
  }
  const sf = $("slice-filter"),
    selectedSlice = sf.value,
    sliceNames = [
      ...new Set(
        [
          ...all
            .filter((p) => !filter.value || p.repo === filter.value)
            .map((p) => p.slice_id),
          ...(state.snapshot.schedules || [])
            .filter((x) => !filter.value || x.data.repo === filter.value)
            .flatMap((x) => (x.data.slices || []).map((i) => i.id)),
          ...(state.snapshot.summary?.slices || [])
            .filter(
              (x) =>
                !filter.value || x.path.startsWith(filter.value + "/slices/"),
            )
            .map((x) => x.path.split("/slices/")[1]),
        ].filter(Boolean),
      ),
    ].sort();
  if (
    [...sf.options]
      .slice(1)
      .map((x) => x.value)
      .join("|") !== sliceNames.join("|")
  ) {
    sf.replaceChildren(
      new Option("All slices", ""),
      ...sliceNames.map((x) => new Option(x, x)),
    );
    sf.value = selectedSlice;
  }
  const phases = all.filter(
    (p) =>
      (!filter.value || p.repo === filter.value) &&
      (!sf.value || p.slice_id === sf.value) &&
      (!$("phase-filter").value || phaseStatus(p) === $("phase-filter").value),
  );
  phases.sort((a, b) =>
    $("sort").value === "duration"
      ? (phaseDuration(b) ?? -1) - (phaseDuration(a) ?? -1)
      : (date((b.start || b.end)?.at) || 0) -
        (date((a.start || a.end)?.at) || 0),
  );
  for (const p of phases) {
    const detail = state.analysis?.data?.telemetry?.phases?.find(
        (x) => x.phase_id === p.id,
      ),
      b = node("button", "phase-row");
    const left = node("div", "");
    left.append(
      node(
        "strong",
        "",
        `${p.phase || p.id} · ${p.repo || "Run-wide"}${p.slice_id ? " / " + p.slice_id : ""}`,
      ),
      node(
        "small",
        "",
        `${fmt(p.start?.at)} · ${detail?.models?.join(", ") || detail?.usage_reasons?.join(" · ") || (["implement", "review-fix", "gate-fix", "review", "checker", "slicer"].includes(p.phase) ? state.analysis?.error || "Analysis in progress…" : "Model not applicable")}`,
      ),
    );
    const right = node("div", "phase-result");
    right.append(
      node("strong", "", phaseStatus(p)),
      node(
        "small",
        "",
        `${duration(phaseDuration(p))} · input ${number(detail?.usage?.input_tokens)} · output ${number(detail?.usage?.output_tokens)} · est. ${detail?.cost ? usd(detail.cost) : "N/A"}`,
      ),
    );
    b.append(left, right);
    b.onclick = () => phaseDetails(p, detail);
    list.append(b);
  }
  if (!phases.length) list.append(node("p", "", "No matching phase records."));
}
function phaseDetails(p, d) {
  const box = node("div", "dialog-content");
  for (const [k, v] of [
    ["Repository", p.repo || "Run-wide"],
    ["Slice", p.slice_id],
    ["Status", phaseStatus(p)],
    ["Start", fmt(p.start?.at)],
    ["End", fmt(p.end?.at)],
    ["Duration", duration(phaseDuration(p))],
    ["Reason", p.end?.end_reason],
    ["Models", d?.models?.join(", ")],
    ["Fresh input", number(d?.usage?.input_tokens)],
    ["Output", number(d?.usage?.output_tokens)],
    ["Cache read", number(d?.usage?.cache_read_input_tokens)],
    ["Cache write", number(d?.usage?.cache_creation_input_tokens)],
    ["Estimated USD", usd(d?.cost)],
    ["Usage source", d?.usage_source],
  ])
    if (v) box.append(node("p", "", `${k}: ${v}`));
  if (d?.usage_reasons?.length)
    box.append(node("p", "warning", d.usage_reasons.join(" · ")));
  const raw = node("details", "");
  raw.append(
    node("summary", "", "Recorded JSON"),
    node(
      "pre",
      "",
      JSON.stringify({ start: p.start, end: p.end, analysis: d }, null, 2),
    ),
  );
  box.append(raw);
  showDialog(p.phase || p.id, box);
}
