from __future__ import annotations

import time

import pytest

from agent_step_control.dataset import load_tasks
from agent_step_control.runner import Runtime, SessionManager

TASKS = load_tasks()


@pytest.fixture(scope="session")
def tasks():
    assert len(TASKS) == 150, "run: uv run python -m bench.generate_dataset"
    return TASKS


@pytest.fixture
def by_kind(tasks):
    def pick(kind: str | None, variant: str | None = None):
        for t in tasks:
            p = t["planted"]
            if kind is None and p is None and len(t["trajectory"]) >= 12:
                return t
            if p and p["kind"] == kind and (variant is None or p["variant"] == variant):
                return t
        raise LookupError(kind)
    return pick


@pytest.fixture
def rt(tmp_path):
    return Runtime.at(tmp_path / "data")


@pytest.fixture
def mgr(rt):
    return SessionManager(rt)


def wait_for(fn, timeout: float = 10.0, interval: float = 0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(interval)
    raise AssertionError("condition not met in time")
