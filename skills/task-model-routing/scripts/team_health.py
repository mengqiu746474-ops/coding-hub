"""Real health probe for team members via the existing RouterInvoker.

Health is only claimed when the model actually echoes a fresh uuid marker,
never based on process liveness or directory existence.
"""

import copy
import math
import uuid


def _validate(role, project, task_id, budget, timeout, token_cap):
    if not isinstance(role, str) or not role:
        raise ValueError("role must be a non-empty string")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    if not isinstance(budget, int) or isinstance(budget, bool) or not (1 <= budget <= 3):
        raise ValueError("budget must be an integer between 1 and 3")
    if not isinstance(token_cap, int) or isinstance(token_cap, bool) or not (16 <= token_cap <= 1024):
        raise ValueError("token_cap must be an integer between 16 and 1024")
    if (not (isinstance(timeout, (int, float)) and not isinstance(timeout, bool))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("timeout must be a positive number")


def run_health_probe(invoke, *, role, project, task_id, budget, timeout, token_cap=128):
    """Run one real text request and check the reply echoes the marker.

    invoke signature: (task, prompt, project, task_id, budget, timeout, token_cap).
    """
    _validate(role, project, task_id, budget, timeout, token_cap)

    marker = str(uuid.uuid4())

    probe_task = {
        "id": "health",
        "role": role,
        "kind": "review",
        "inputFiles": [],
        "ownedFiles": [],
        "dependsOn": [],
        "goal": "Short health probe: reply with the marker only.",
    }

    prompt = (
        "This is a health probe. Reply with exactly the following marker and "
        "nothing else, no explanations, no extra characters:\n"
        f"{marker}"
    )

    reply = invoke(probe_task, prompt, project, task_id, budget, timeout, token_cap)

    if not isinstance(reply, dict):
        raise ValueError("health probe reply must be a dict")

    status = reply.get("status")
    if status not in {"succeeded", "failed", "blocked", "session_rebuild", "checkpoint_unverified"}:
        raise ValueError("health probe outcome is unknown or malformed")
    attempts = reply.get("attempts")
    if not isinstance(attempts, list) or len(attempts) > budget or not all(
        isinstance(item, dict) for item in attempts
    ):
        raise ValueError("health probe reply attempts must be a list of dicts within budget")
    if status == "succeeded" and not attempts:
        raise ValueError("succeeded health probe reply must include attempts")

    healthy = status == "succeeded" and (
        isinstance(reply.get("text"), str)
        and reply["text"].strip() == marker
    )

    return {
        "role": role,
        "healthy": healthy,
        "attempts": copy.deepcopy(attempts),
        "status": status,
    }
