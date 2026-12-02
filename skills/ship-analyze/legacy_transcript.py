"""Extract recorded activity from legacy orchestrator transcripts."""

from collections import defaultdict


def scan_main_transcript(path, *, iter_jsonl, gate_commands):
    """Collect agent spawns/results, gate runs, and checkpoints from the orchestrator."""
    spawns = {}        # tool_use_id -> spawn info
    results = []       # completed agent phases
    gates = []
    bash_results = {}  # tool_use_id -> Bash outcome
    seen_tool_uses = set()
    seen_results = set()
    checkpoints = 0
    first_ts = last_ts = None

    for rec in iter_jsonl(path):
        ts = rec.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts

        message = rec.get("message")
        message = message if isinstance(message, dict) else {}
        content = message.get("content")
        if rec.get("type") == "assistant":
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                name, inp = block.get("name"), block.get("input") or {}
                if not isinstance(inp, dict):
                    continue
                tuid = block.get("id")
                if tuid is not None and not isinstance(tuid, str):
                    continue
                # Transcripts replay assistant records (retries, resumes), so the
                # same tool_use can appear more than once. Count it once.
                if tuid in seen_tool_uses:
                    continue
                seen_tool_uses.add(tuid)

                if name in ("Agent", "Task"):
                    spawns[tuid] = {
                        "agent_type": inp.get("subagent_type"),
                        "description": inp.get("description", ""),
                        "prompt": inp.get("prompt", "") or "",
                        "timestamp": ts,
                    }
                elif name == "SendMessage":
                    # A resumed implementer: fix mode (review or gate).
                    msg = inp.get("message", "") or ""
                    spawns[f"sendmsg:{tuid}"] = {
                        "agent_type": "implementer",
                        "description": inp.get("summary", ""),
                        "prompt": msg,
                        "timestamp": ts,
                        "resumed": True,
                    }
                elif name == "Bash":
                    cmd = inp.get("command", "") or ""
                    if not isinstance(cmd, str):
                        continue
                    for gate in gate_commands:
                        if gate in cmd:
                            gates.append({"command": gate, "timestamp": ts, "tool_use_id": tuid})
                            break
                elif name == "AskUserQuestion":
                    # `questions` entries are usually objects but can be bare
                    # strings depending on how the call was constructed.
                    questions = inp.get("questions")
                    for q in questions if isinstance(questions, list) else []:
                        text = q.get("question", "") if isinstance(q, dict) else q
                        if "next repo" in str(text or "").lower():
                            checkpoints += 1

        tur = rec.get("toolUseResult")
        if isinstance(tur, dict) and tur.get("agentType"):
            # The result record echoes the spawning tool_use_id — exact linkage,
            # so phases never get mispaired when a spawn yields no result.
            tool_use_id = None
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict):
                    tool_use_id = first.get("tool_use_id")
            # Same replay caveat as tool_use blocks — double-counting a result
            # would inflate this run's token and duration totals.
            if not isinstance(tool_use_id, str):
                tool_use_id = None
            if tool_use_id:
                if tool_use_id in seen_results:
                    continue
                seen_results.add(tool_use_id)
            usage = tur.get("usage") or {}
            stats = tur.get("toolStats") or {}
            usage = usage if isinstance(usage, dict) else {}
            stats = stats if isinstance(stats, dict) else {}
            results.append({
                "tool_use_id": tool_use_id,
                "agent_type": tur.get("agentType"),
                "description": tur.get("description", ""),
                "agent_id": tur.get("agentId"),
                "resolved_model": tur.get("resolvedModel"),
                "duration_ms": tur.get("totalDurationMs") or 0,
                "tokens": tur.get("totalTokens") or 0,
                "tool_uses": tur.get("totalToolUseCount") or 0,
                "cache_read": usage.get("cache_read_input_tokens") or 0,
                "cache_write": usage.get("cache_creation_input_tokens") or 0,
                "output_tokens": usage.get("output_tokens") or 0,
                "tool_stats": {
                    "reads": stats.get("readCount") or 0,
                    "bash": stats.get("bashCount") or 0,
                    "edits": stats.get("editFileCount") or 0,
                    "lines_added": stats.get("linesAdded") or 0,
                    "lines_removed": stats.get("linesRemoved") or 0,
                },
                "timestamp": rec.get("timestamp"),
            })
        elif isinstance(tur, dict) and "stdout" in tur:
            # Attach the exit status to the exact Bash call it belongs to. The
            # authoritative failure flag is `is_error` on the tool_result block;
            # returnCodeInterpretation is only sometimes present.
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    result_id = block.get("tool_use_id")
                    if isinstance(result_id, str) and result_id:
                        bash_results[result_id] = {
                            "is_error": block.get("is_error"),
                            "interpretation": tur.get("returnCodeInterpretation"),
                        }

    # Resolve each gate's outcome now that every Bash result is collected.
    # `is_error` is only set on failure; a recorded result without it ran clean.
    # No result at all means unknown — report None rather than guessing "passed".
    for gate in gates:
        res = bash_results.get(gate.get("tool_use_id"))
        if res is None:
            gate["failed"] = None
        elif res.get("is_error") is not None:
            gate["failed"] = bool(res["is_error"])
        elif res.get("interpretation") is not None:
            gate["failed"] = res["interpretation"] != "success"
        else:
            gate["failed"] = False

    return {
        "spawns": spawns,
        "results": results,
        "gates": gates,
        "checkpoints": checkpoints,
        "started_at": first_ts,
        "ended_at": last_ts,
    }



def scan_subagents(session_path, *, iter_jsonl, load_json, text_of, review_pattern, applied_pattern, severities):
    """From each sub-agent's own transcript: true models, and its final report line.

    Returns (models_by_agent, reports). `reports` recovers the review ladder for
    runs that predate plans/.ship-runs/ — the reviewer and implementer both end
    with a templated summary line that encodes the round's outcome.
    """
    sub_dir = session_path.parent / session_path.stem / "subagents"
    if not sub_dir.is_dir():
        return {}, []

    by_agent = defaultdict(lambda: defaultdict(int))
    reports = []
    for meta_path in sorted(sub_dir.glob("agent-*.meta.json")):
        meta = load_json(meta_path) or {}
        agent_type = meta.get("agentType")
        if not agent_type:
            continue
        transcript = meta_path.with_name(meta_path.name.replace(".meta.json", ".jsonl"))
        last_text = ""
        for rec in iter_jsonl(transcript):
            if rec.get("type") == "assistant":
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                model = msg.get("model")
                if model and model != "<synthetic>":
                    by_agent[agent_type][model] += 1
                text = text_of(msg.get("content"))
                if text.strip():
                    last_text = text

        entry = {
            "agent_type": agent_type,
            "description": meta.get("description", ""),
            # Lets the caller join back to the spawn prompt for the authoritative
            # REPO / ROUND, rather than guessing them from the description prose.
            "tool_use_id": meta.get("toolUseId"),
        }
        m = review_pattern.search(last_text)
        if m:
            entry["findings"] = {
                "total": int(m.group(1)),
                "by_severity": dict(zip(severities, (int(m.group(2)), int(m.group(3)), int(m.group(4))))),
            }
        m = applied_pattern.search(last_text)
        if m:
            entry["applied"] = {
                "applied": int(m.group(1)),
                "failed": int(m.group(2)),
                "skipped": int(m.group(3)),
            }
        if "ALL PLAN ITEMS MET" in last_text:
            entry["plan_verdict"] = "ALL PLAN ITEMS MET"
        if len(entry) > 3:
            reports.append(entry)

    return {k: dict(v) for k, v in by_agent.items()}, reports
