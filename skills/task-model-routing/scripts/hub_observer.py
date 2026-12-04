"""Best-effort bridge from routing entry points to shared runtime telemetry."""

import importlib.util
import sys
from contextlib import contextmanager, suppress
from functools import cache
from pathlib import Path


@cache
def _runtime():
    path = Path(__file__).with_name("team_runtime.py")
    name = "_coding_hub_routing_runtime"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def register_project(project, *, route):
    with suppress(Exception):
        _runtime().register_project(project, route=route)


def record_event(source, event_type, **fields):
    with suppress(Exception):
        _runtime().record_event(source, event_type, **fields)


def set_outcome(activity, outcome):
    with suppress(Exception):
        activity.outcome = outcome


def update_route(activity, **fields):
    with suppress(Exception):
        activity.update_route(**fields)


@contextmanager
def activity(**fields):
    try:
        manager = _runtime().activity(**fields)
        current = manager.__enter__()
    except Exception:
        yield None
        return

    error = (None, None, None)
    try:
        yield current
    except BaseException:
        error = sys.exc_info()
        raise
    finally:
        with suppress(Exception):
            manager.__exit__(*error)
