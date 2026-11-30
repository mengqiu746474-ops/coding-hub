"""Team usage reporting for AgentTeams local upgrade v1.2.9.

Pure module: no file I/O, no network, no project imports.
"""


def _is_nonneg_int(value):
    """True for a genuine non-negative integer (bool excluded)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_total(value):
    """A row's totalTokens counts as legal only if a non-negative integer."""
    return _is_nonneg_int(value)


def _make_row(member, role, phase, round_value, attempt):
    if not isinstance(attempt, dict):
        attempt = {}
    usage = attempt.get("usage")
    if not isinstance(usage, dict):
        usage = {}

    effective_role = attempt.get("role")
    if role is not None:
        effective_role = role
    if effective_role is None:
        effective_role = "unknown"

    return {
        "member": member,
        "role": effective_role,
        "phase": phase,
        "round": round_value,
        "model": attempt.get("model"),
        "responseModel": attempt.get("responseModel"),
        "outcome": attempt.get("outcome"),
        "durationMs": attempt.get("durationMs"),
        "inputTokens": usage.get("inputTokens"),
        "outputTokens": usage.get("outputTokens"),
        "totalTokens": usage.get("totalTokens"),
    }


def usage_report(state):
    """Build a usage report from state.tasks (current + history rounds) and
    state.probes. Never mutates the input; missing values stay None."""
    if not isinstance(state, dict):
        state = {}

    rows = []

    tasks = state.get("tasks")
    if isinstance(tasks, dict):
        for member, record in tasks.items():
            if not isinstance(record, dict):
                continue
            role = record.get("role")
            round_value = record.get("round")
            attempts = record.get("attempts")
            if isinstance(attempts, list):
                for attempt in attempts:
                    rows.append(_make_row(member, role, "task", round_value, attempt))
            history = record.get("history")
            if isinstance(history, list):
                for entry in history:
                    if not isinstance(entry, dict):
                        continue
                    hist_round = entry.get("round")
                    hist_role = entry.get("role")
                    hist_attempts = entry.get("attempts")
                    if isinstance(hist_attempts, list):
                        for attempt in hist_attempts:
                            rows.append(
                                _make_row(member, hist_role, "task", hist_round, attempt)
                            )

    probes = state.get("probes")
    if isinstance(probes, list):
        for probe in probes:
            if not isinstance(probe, dict):
                continue
            member = probe.get("id")
            role = probe.get("role")
            attempts = probe.get("attempts")
            if isinstance(attempts, list):
                for attempt in attempts:
                    rows.append(_make_row(member, role, "health", None, attempt))

    reported = 0
    missing = 0
    input_total = 0
    output_total = 0
    total_total = 0

    for row in rows:
        input_ok = _is_nonneg_int(row["inputTokens"])
        output_ok = _is_nonneg_int(row["outputTokens"])
        if input_ok and output_ok:
            reported += 1
        else:
            missing += 1
        if input_ok:
            input_total += row["inputTokens"]
        if output_ok:
            output_total += row["outputTokens"]
        if _valid_total(row["totalTokens"]):
            total_total += row["totalTokens"]

    complete = missing == 0 and all(_valid_total(row["totalTokens"]) for row in rows)

    totals = {
        "attempts": len(rows),
        "reportedUsageAttempts": reported,
        "missingUsageAttempts": missing,
        "inputTokens": input_total,
        "outputTokens": output_total,
        "totalTokens": total_total,
        "complete": complete,
    }

    return {"rows": rows, "totals": totals}
