"""Member lifecycle helpers for AgentTeams upgrade contract v1.2.9.

Implements prepare_rework for reopening failed/rejected implement work with
its descendants, preserving rework history and budget state.
"""

import copy


_TARGET_STATUSES = {"failed", "awaiting_review", "succeeded"}
_ACTIVE_STATUSES = {"running", "applying", "checking"}
_BLOCKED_DESCENDANT_STATUSES = {"approved", "awaiting_review"}


def _validate_inputs(state, tasks, task_id, reason, max_reworks):
    if not isinstance(tasks, dict) or task_id not in tasks:
        raise ValueError("task_id must reference a task in tasks")
    task = tasks[task_id]
    if not isinstance(task, dict) or task.get("kind") != "implement":
        raise ValueError("rework target must be an implement task")
    if not isinstance(reason, str) or not reason or len(reason) > 4000:
        raise ValueError("reason must be a non-empty string of at most 4000 chars")
    if not isinstance(max_reworks, int) or isinstance(max_reworks, bool):
        raise ValueError("max_reworks must be an integer")
    if not 0 <= max_reworks <= 5:
        raise ValueError("max_reworks must be in 0..5")
    if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
        raise ValueError("state must contain a tasks mapping")
    if task_id not in state["tasks"]:
        raise ValueError("task_id missing from state tasks")


def _collect_descendants(tasks, task_id):
    descendants = set()
    changed = True
    while changed:
        changed = False
        for tid, task in tasks.items():
            if tid in descendants or tid == task_id:
                continue
            deps = task.get("dependsOn") if isinstance(task, dict) else None
            if not isinstance(deps, list):
                continue
            if task_id in deps or any(d in descendants for d in deps):
                descendants.add(tid)
                changed = True
    return descendants


def _reset_record(record, task, reason, *, bump_rework):
    history = record.get("history")
    if not isinstance(history, list):
        history = []
    snapshot = copy.deepcopy(record)
    snapshot.pop("history", None)
    history.append(snapshot)

    old_round = record.get("round")
    old_round = old_round if isinstance(old_round, int) and not isinstance(old_round, bool) else 0
    old_rework = record.get("reworkCount")
    old_rework = old_rework if isinstance(old_rework, int) and not isinstance(old_rework, bool) else 0

    new_record = {
        "status": "pending",
        "attempts": [],
        "round": old_round + 1,
        "role": task.get("role"),
        "kind": task.get("kind"),
        "reworkReason": reason,
        "reworkCount": old_rework + (1 if bump_rework else 0),
        "history": history,
    }
    if "inputFiles" in record:
        new_record["inputFiles"] = copy.deepcopy(record["inputFiles"])
    if "goal" in record:
        new_record["goal"] = record["goal"]
    return new_record


def prepare_rework(state, tasks, task_id, reason, max_reworks=1):
    """Return a deep copy of state with task_id and its descendants reset for rework."""
    _validate_inputs(state, tasks, task_id, reason, max_reworks)

    state_tasks = state["tasks"]
    target = state_tasks[task_id]
    if not isinstance(target, dict):
        raise ValueError("target record must be a mapping")
    target_status = target.get("status")
    if target_status not in _TARGET_STATUSES:
        raise ValueError("unsupported target status for rework")
    if target_status == "succeeded":
        descendants_ids = _collect_descendants(tasks, task_id)
        has_rejected_review = False
        for did in descendants_ids:
            dtask = tasks.get(did)
            drec = state_tasks.get(did)
            if isinstance(dtask, dict) and dtask.get("kind") == "review" and isinstance(drec, dict) and drec.get("status") == "rejected":
                has_rejected_review = True
        if not has_rejected_review:
            raise ValueError("succeeded target can only be reworked when a dependent review was rejected")

    target_rework = target.get("reworkCount")
    target_rework = target_rework if isinstance(target_rework, int) and not isinstance(target_rework, bool) else 0
    if target_rework >= max_reworks:
        raise ValueError("target has reached max_reworks")

    descendant_ids = _collect_descendants(tasks, task_id)
    for rid, rec in state_tasks.items():
        if not isinstance(rec, dict) or rec.get("status") not in {
            "pending", "budget_exhausted", "failed", "succeeded", "rejected", "blocked",
            "awaiting_review", "approved", "running", "applying", "checking",
        }:
            raise ValueError("cannot rework while any task has an unknown status")
        if isinstance(rec, dict) and rec.get("status") in _ACTIVE_STATUSES:
            raise ValueError("cannot rework while any task is running/applying/checking")
    for rid in descendant_ids:
        rec = state_tasks.get(rid)
        if not isinstance(rec, dict):
            raise ValueError("missing record for task %s" % rid)
        if rec.get("status") in _BLOCKED_DESCENDANT_STATUSES:
            raise ValueError("cannot bypass an approved or pending descendant review")

    result = copy.deepcopy(state)
    result_tasks = result["tasks"]
    result_tasks[task_id] = _reset_record(result_tasks[task_id], tasks[task_id], reason, bump_rework=True)
    for rid in descendant_ids:
        result_tasks[rid] = _reset_record(result_tasks[rid], tasks[rid], reason, bump_rework=False)

    result["status"] = "pending"
    result.pop("preflightError", None)
    return result
