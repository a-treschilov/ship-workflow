"""Derive Codex request streams from cumulative token observations."""

def codex_parent_cumulative(parent, fork_ts):
    """Parent's largest cumulative total_tokens at or before the child's fork."""
    best = None
    for ts, _last, total in parent["token_events"]:
        value = total.get("total_tokens")
        if type(value) is not int or value < 0:
            continue
        if fork_ts is not None and ts is not None and ts > fork_ts:
            continue
        best = value if best is None else max(best, value)
    return best


def codex_earliest_batch_max(events):
    """Fallback fork baseline: the largest cumulative total_tokens in the earliest timestamp batch."""
    timed = [
        (ts, total.get("total_tokens"))
        for ts, _last, total in events
        if ts is not None and type(total.get("total_tokens")) is int and total["total_tokens"] >= 0
    ]
    if not timed:
        return None
    earliest = min(ts for ts, _ in timed)
    return max(value for ts, value in timed if ts == earliest)


def codex_thread_baseline(thread, threads_by_id):
    """(baseline, reason). A fork replays its parent's cumulative history; roots and fresh threads start at zero."""
    parent_id = thread.get("parent_thread_id")
    if not parent_id:
        return 0, None
    is_fork = thread.get("history_mode") == "legacy" or bool(thread.get("forked_from_id"))
    if not is_fork:
        return 0, None
    parent = threads_by_id.get(parent_id)
    if parent is None:
        fallback = codex_earliest_batch_max(thread["token_events"])
        if fallback is None:
            return (
                None,
                f"No parent rollout {parent_id!r} and no cumulative token_count to derive a fork baseline",
            )
        return fallback, None
    baseline = codex_parent_cumulative(parent, thread.get("start"))
    if baseline is None:
        return 0, None
    return baseline, None


def codex_thread_stream(thread, baseline):
    """Real (post-baseline, advancing) requests plus a segment-aware cumulative cross-check."""
    real, reasons = [], []
    per_request = 0
    cumulative_delta = 0
    valid = True
    floor = baseline
    prev = None
    last_real = None
    last_cum = None
    for index, (moment, last, total) in enumerate(thread["token_events"]):
        value = total.get("total_tokens")
        if type(value) is not int or value < 0:
            continue
        last_cum = value
        if prev is not None and value < prev:
            floor = 0
            last_real = None
        prev = value
        if value <= floor:
            continue
        if last_real is None:
            cumulative_delta += value - floor
            real.append((index, moment, last, total))
            last_real = value
        elif value > last_real:
            cumulative_delta += value - last_real
            real.append((index, moment, last, total))
            last_real = value
    for _index, _moment, last, _total in real:
        total_value = last.get("total_tokens") if isinstance(last, dict) else None
        if type(total_value) is int and total_value >= 0:
            per_request += total_value
        else:
            valid = False
    if last_cum is None:
        reasons.append("No cumulative token_count total for thread")
    if not real:
        reasons.append("No post-baseline token_count requests for thread")
    equal = valid and per_request == cumulative_delta
    reason = (
        None
        if equal
        else f"Per-request total {per_request if valid else 'unknown'} != cumulative delta {cumulative_delta}"
    )
    if not equal:
        reasons.append(reason)
    return {
        "baseline": baseline,
        "real": real,
        "reasons": reasons,
        "crosscheck": {
            "available": True,
            "equal": equal,
            "per_request_total": per_request if valid else None,
            "cumulative_delta": cumulative_delta,
            "baseline": baseline,
            "reason": reason,
        },
    }


def codex_model_at(moment, contexts):
    """Model from the last turn_context at or before a request timestamp."""
    if moment is None:
        return None
    chosen = None
    for ts, model in contexts:
        if ts is None or ts > moment:
            break
        chosen = model
    return chosen


def codex_observation_id(thread_id, event):
    """Identify a token event independently of its position in a rollout file."""
    moment, total = event[1], event[3].get("total_tokens")
    if moment is None or type(total) is not int:
        return None
    return f"{thread_id}#{moment.isoformat()}#{total}"
