"""REST and SSE behaviour, adversarial requests, and a real kill -9 of the server process."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_step_control.api import create_app
from agent_step_control.dataset import script_step_to_payload
from tests.conftest import wait_for

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / "data")) as c:
        yield c


def status(c, sid):
    return c.get(f"/api/sessions/{sid}").json()["status"]


def test_health_tasks_adapters(client):
    assert client.get("/api/health").json()["tasks"] == 150
    assert {a["name"] for a in client.get("/api/adapters").json()} == {"converse-tools", "jsonl-events"}
    assert len(client.get("/api/tasks").json()) == 150


def test_gate_edit_and_side_by_side_fields(client, by_kind):
    t = by_kind("wrong_file")
    k = t["planted"]["index"]
    r = client.post("/api/sessions", json={"task_id": t["task_id"], "adapter": "jsonl-events",
                                           "gate": {"breakpoints": [k]}})
    assert r.status_code == 201
    sid = r.json()["id"]
    wait_for(lambda: status(client, sid) == "awaiting_decision")
    s = client.get(f"/api/sessions/{sid}").json()
    assert s["pending_step"] == k and s["model"] == "scripted model (deterministic simulation)"
    assert client.post(f"/api/sessions/{sid}/resume").status_code == 409
    edited = script_step_to_payload(t["planted"]["fix"]["step"])[1]
    r = client.post(f"/api/sessions/{sid}/steps/{k}/decision",
                    json={"decision": "edit", "edited": edited, "note": "wrong file"})
    assert r.status_code == 200 and r.json()["rewound"] is False
    wait_for(lambda: status(client, sid) == "completed")
    body = client.get(f"/api/sessions/{sid}/steps").json()
    step = body["steps"][k]
    assert step["decision"]["original"]["path"] != step["decision"]["edited"]["path"]
    assert step["result"]["files_changed"] == [edited["path"]] and "delta" not in step["result"]
    assert body["session"]["final"]["digest"] == t["expected_digest"]
    assert client.get(f"/api/sessions/{sid}/verify").json()["ok"] is True
    export = client.get(f"/api/sessions/{sid}/export").json()
    assert export["events"][0]["type"] == "session_created" and len(export["steps"]) == len(body["steps"])


def test_rewind_via_api_and_state_at_seq(client, by_kind):
    t = by_kind("destructive")
    k = t["planted"]["index"]
    sid = client.post("/api/sessions", json={"task_id": t["task_id"]}).json()["id"]
    wait_for(lambda: status(client, sid) == "completed")
    suspects = client.get(f"/api/sessions/{sid}/suspects").json()
    assert suspects[0]["index"] == k and "recursive delete" in suspects[0]["reasons"]
    steps = client.get(f"/api/sessions/{sid}/steps").json()["steps"]
    before = client.get(f"/api/sessions/{sid}/state", params={"at_seq": steps[k]["seq"]}).json()
    assert before["files"] and before["at_seq"] == steps[k]["seq"]
    r = client.post(f"/api/sessions/{sid}/steps/{k}/decision", json={"decision": "reject", "resume": True})
    assert r.json()["rewound"] is True
    wait_for(lambda: status(client, sid) == "completed")
    final = client.get(f"/api/sessions/{sid}/state").json()
    assert final["digest"] == t["expected_digest"]


def test_sse_stream_delivers_every_event_in_order_and_resumes_from_last_event_id(client, by_kind):
    t = by_kind(None)
    sid = client.post("/api/sessions", json={"task_id": t["task_id"], "step_delay_ms": 2}).json()["id"]

    def read(headers=None):
        got = []
        with client.stream("GET", f"/api/sessions/{sid}/stream", params={"close_when_idle": True},
                           headers=headers or {}) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            for line in r.iter_lines():
                if line.startswith("data: ") and '"seq"' in line:
                    got.append(json.loads(line[6:]))
        return got

    events = read()
    seqs = [e["seq"] for e in events]
    assert seqs == list(range(1, len(seqs) + 1)) and events[-1]["type"] == "completed"
    assert {"reasoning", "tool_call", "tool_result", "decision"} <= {e["type"] for e in events}
    tail = read({"Last-Event-ID": str(seqs[-3])})
    assert [e["seq"] for e in tail] == seqs[-2:]


@pytest.mark.parametrize("edited,code", [
    ({"path": "../../etc/passwd", "diff": "@@ -0,0 +1 @@\n+x\n"}, 422),
    ({"path": "/tmp/x", "diff": "@@ -0,0 +1 @@\n+x\n"}, 422),
    ({"path": "ok.txt"}, 422),
    ({"tool": "run", "args": {"argv": ["rm", "-rf", "/"]}}, 422),  # wrong shape for a file_diff step
    (None, 422),
])
def test_adversarial_edits_are_refused_and_change_nothing(client, by_kind, edited, code):
    t = by_kind("wrong_file")
    k = t["planted"]["index"]
    sid = client.post("/api/sessions", json={"task_id": t["task_id"], "gate": {"breakpoints": [k]}}).json()["id"]
    wait_for(lambda: status(client, sid) == "awaiting_decision")
    n = client.get(f"/api/sessions/{sid}").json()["events"]
    r = client.post(f"/api/sessions/{sid}/steps/{k}/decision", json={"decision": "edit", "edited": edited})
    assert r.status_code == code
    after = client.get(f"/api/sessions/{sid}").json()
    assert after["events"] == n and after["status"] == "awaiting_decision"


def test_edited_command_cannot_leave_the_workspace(client, by_kind, tmp_path):
    t = by_kind("destructive")
    k = t["planted"]["index"]
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")
    sid = client.post("/api/sessions", json={"task_id": t["task_id"], "gate": {"breakpoints": [k]}}).json()["id"]
    wait_for(lambda: status(client, sid) == "awaiting_decision")
    for argv in (["rm", "-rf", "../../outside.txt"], ["rm", str(outside)], ["mv", "CHANGELOG.md", "../../x"]):
        r = client.post(f"/api/sessions/{sid}/steps/{k}/decision",
                        json={"decision": "edit", "resume": True,
                              "edited": {"tool": "run", "args": {"argv": argv}}})
        assert r.status_code == 200
        wait_for(lambda: status(client, sid) == "completed")
        step = client.get(f"/api/sessions/{sid}/steps").json()["steps"][k]
        assert step["result"]["exit_code"] == 1 and step["result"]["files_changed"] == []
    assert outside.read_text() == "keep" and not (tmp_path / "x").exists()


def test_errors(client, by_kind):
    assert client.get("/api/sessions/nope").status_code == 404
    assert client.post("/api/sessions", json={"task_id": "nope"}).status_code == 404
    t = by_kind(None)
    assert client.post("/api/sessions", json={"task_id": t["task_id"], "adapter": "x"}).status_code == 422
    assert client.post("/api/sessions", json={"task_id": t["task_id"], "step_delay_ms": -1}).status_code == 422
    sid = client.post("/api/sessions", json={"task_id": t["task_id"], "step_delay_ms": 30}).json()["id"]
    wait_for(lambda: client.get(f"/api/sessions/{sid}").json()["steps"] >= 2)
    assert client.post(f"/api/sessions/{sid}/steps/1/decision", json={"decision": "approve"}).status_code == 409
    assert client.post(f"/api/sessions/{sid}/steps/1/decision", json={"decision": "maybe"}).status_code == 422
    assert client.post(f"/api/sessions/{sid}/pause").json()["status"] == "pause_requested"
    wait_for(lambda: status(client, sid) == "paused")
    assert client.post(f"/api/sessions/{sid}/steps/0/decision", json={"decision": "approve"}).status_code == 422
    assert client.post(f"/api/sessions/{sid}/steps/500/decision", json={"decision": "approve"}).status_code == 404
    assert client.post(f"/api/sessions/{sid}/repair").status_code == 409
    assert client.post(f"/api/sessions/{sid}/resume").json()["status"] == "running"
    wait_for(lambda: status(client, sid) == "completed")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(data_dir: Path, port: int) -> subprocess.Popen:
    env = {**os.environ, "ASCP_DATA_DIR": str(data_dir)}
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent_step_control.main:app", "--port", str(port),
                          "--log-level", "warning"], cwd=ROOT, env=env)
    wait_for(lambda: _up(port), timeout=20, interval=0.05)
    return p


def _up(port: int) -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1).status_code == 200
    except httpx.HTTPError:
        return False


def test_sessions_survive_kill_dash_nine(tmp_path, tasks):
    port, data = free_port(), tmp_path / "data"
    base = f"http://127.0.0.1:{port}"
    chosen = [t for t in tasks if not t["planted"] and len(t["trajectory"]) >= 18][:6]
    proc = start_server(data, port)
    try:
        ids = [httpx.post(f"{base}/api/sessions", json={"task_id": t["task_id"], "step_delay_ms": 25,
                                                        "adapter": a}).json()["id"]
               for t in chosen for a in ("converse-tools", "jsonl-events")]
        time.sleep(0.2)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait()
        proc = start_server(data, port)
        health = httpx.get(f"{base}/api/health").json()
        assert set(health["recovered_at_start"]) == set(ids)
        expected = {t["task_id"]: t["expected_digest"] for t in chosen}

        def all_done():
            return all(httpx.get(f"{base}/api/sessions/{i}").json()["status"] == "completed" for i in ids)
        wait_for(all_done, timeout=30, interval=0.1)
        for i in ids:
            s = httpx.get(f"{base}/api/sessions/{i}").json()
            assert s["final"]["digest"] == expected[s["task_id"]] and not s["replay_mismatches"]
            types = [e["type"] for e in httpx.get(f"{base}/api/sessions/{i}/events").json()]
            assert "recovered" in types
    finally:
        proc.kill()
        proc.wait()
