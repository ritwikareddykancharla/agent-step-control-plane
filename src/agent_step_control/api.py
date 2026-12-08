"""REST API and server-sent-event stream."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .adapters import ADAPTERS
from .dataset import load_tasks, task_summary
from .locate import rank_suspects
from .replay import TERMINAL, fold
from .runner import ConflictError, QuarantinedError, Runtime, SessionManager
from .workspace import digest_files

ROOT = Path(__file__).resolve().parents[2]
STREAM_END = (*TERMINAL, "paused", "awaiting_decision", "quarantined", "unrecoverable")


class GateConfig(BaseModel):
    mode: Literal["auto", "review_all"] = "auto"
    breakpoints: list[int] = Field(default_factory=list)
    policy: bool = False


class CreateSession(BaseModel):
    task_id: str
    adapter: str = "converse-tools"
    gate: GateConfig = Field(default_factory=GateConfig)
    step_delay_ms: int = Field(default=0, ge=0, le=5000)
    llm: Literal["scripted", "bedrock"] = "scripted"
    autostart: bool = True


class Decision(BaseModel):
    decision: Literal["approve", "edit", "reject"]
    edited: dict[str, Any] | None = None
    note: str = Field(default="", max_length=2000)
    actor: str = Field(default="reviewer", max_length=100)
    resume: bool = False


class Actor(BaseModel):
    actor: str = Field(default="reviewer", max_length=100)


class Repair(BaseModel):
    resume: bool = False


def create_app(data_dir: Path | str | None = None, *, runtime: Runtime | None = None,
               recover: bool = True) -> FastAPI:
    rt = runtime or Runtime.at(data_dir or os.getenv("ASCP_DATA_DIR", str(ROOT / "data")))
    mgr = SessionManager(rt)
    tasks = {t["task_id"]: t for t in load_tasks()}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.recovered = mgr.recover_all() if recover else []
        yield

    app = FastAPI(title="Agent step control plane", version=__version__, lifespan=lifespan)
    app.state.manager = mgr
    app.state.runtime = rt

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, e: ConflictError):
        return JSONResponse({"detail": str(e)}, status_code=409)

    @app.exception_handler(QuarantinedError)
    async def _quarantined(_: Request, e: QuarantinedError):
        return JSONResponse({"detail": str(e), "issue": e.issue.to_dict()}, status_code=409)

    @app.exception_handler(ValueError)
    async def _invalid(_: Request, e: ValueError):
        return JSONResponse({"detail": str(e)}, status_code=422)

    @app.exception_handler(LookupError)
    async def _missing(_: Request, e: LookupError):
        return JSONResponse({"detail": str(e).strip("'\"")}, status_code=404)

    def require(session_id: str) -> dict[str, Any]:
        row = rt.store.get_session(session_id)
        if row is None:
            raise HTTPException(404, f"no session {session_id}")
        return row

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "tasks": len(tasks),
                "recovered_at_start": app.state.recovered}

    @app.get("/api/adapters")
    def adapters() -> list[dict[str, Any]]:
        return [{"name": a.info.name, "description": a.info.description, "native_format": a.info.native_format}
                for a in ADAPTERS.values()]

    @app.get("/api/tasks")
    def list_tasks(limit: int = Query(200, ge=1, le=1000)) -> list[dict[str, Any]]:
        return [task_summary(t) for t in list(tasks.values())[:limit]]

    @app.post("/api/sessions", status_code=201)
    def create_session(body: CreateSession) -> dict[str, Any]:
        task = tasks.get(body.task_id)
        if task is None:
            raise HTTPException(404, f"no task {body.task_id}")
        if body.adapter not in ADAPTERS:
            raise HTTPException(422, f"unknown adapter {body.adapter!r}; available: {sorted(ADAPTERS)}")
        llm = None
        if body.llm == "bedrock":
            from .llm import DEFAULT_BEDROCK_MODEL_ID
            llm = {"kind": "bedrock", "model_id": os.getenv("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL_ID)}
        sid = mgr.create(task, body.adapter, gate=body.gate.model_dump(), step_delay_ms=body.step_delay_ms,
                         llm=llm)
        if body.autostart:
            mgr.resume(sid, actor="start")
        return {"id": sid, "status": "running" if body.autostart else "created"}

    @app.get("/api/sessions")
    def list_sessions() -> list[dict[str, Any]]:
        return rt.store.list_sessions()

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, Any]:
        require(session_id)
        return {**mgr.state(session_id).summary(), "runner_active": mgr.is_active(session_id)}

    @app.get("/api/sessions/{session_id}/steps")
    def get_steps(session_id: str, deltas: bool = False) -> dict[str, Any]:
        require(session_id)
        st = mgr.state(session_id)
        return {"session": st.summary(), "steps": [s.to_dict(include_delta=deltas) for s in st.steps]}

    @app.get("/api/sessions/{session_id}/events")
    def get_events(session_id: str, after: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=5000)
                   ) -> list[dict[str, Any]]:
        require(session_id)
        return rt.store.load_after(session_id, after, limit)

    @app.get("/api/sessions/{session_id}/export")
    def export(session_id: str) -> dict[str, Any]:
        require(session_id)
        return export_session(mgr, session_id)

    @app.get("/api/sessions/{session_id}/state")
    def get_state(session_id: str, at_seq: int | None = Query(None, ge=1)) -> dict[str, Any]:
        require(session_id)
        events, issue = rt.store.load_verified(session_id)
        if issue and (at_seq is None or at_seq >= issue.seq):
            raise QuarantinedError(issue)
        if at_seq is not None:
            events = [e for e in events if e.seq <= at_seq]
        st = fold(session_id, events)
        return {"at_seq": st.last_seq, "status": st.status, "digest": digest_files(st.files), "files": st.files}

    @app.get("/api/sessions/{session_id}/verify")
    def verify(session_id: str) -> dict[str, Any]:
        require(session_id)
        events, issue = rt.store.load_verified(session_id)
        return {"ok": issue is None, "valid_events": len(events), "issue": issue.to_dict() if issue else None}

    @app.get("/api/sessions/{session_id}/suspects")
    def suspects(session_id: str) -> list[dict[str, Any]]:
        require(session_id)
        events, issue = rt.store.load_verified(session_id)
        if issue:
            raise QuarantinedError(issue)
        return rank_suspects(fold(session_id, events), events[0].payload["files"])

    @app.post("/api/sessions/{session_id}/pause")
    def pause(session_id: str, body: Actor | None = None) -> dict[str, Any]:
        require(session_id)
        return {"status": mgr.pause(session_id, actor=(body or Actor()).actor)}

    @app.post("/api/sessions/{session_id}/resume")
    def resume(session_id: str, body: Actor | None = None) -> dict[str, Any]:
        require(session_id)
        return {"status": mgr.resume(session_id, actor=(body or Actor()).actor)}

    @app.post("/api/sessions/{session_id}/steps/{index}/decision")
    def decide(session_id: str, index: int, body: Decision) -> dict[str, Any]:
        require(session_id)
        return mgr.decide(session_id, index, body.decision, edited=body.edited, note=body.note,
                          actor=body.actor, resume=body.resume)

    @app.post("/api/sessions/{session_id}/repair")
    def repair(session_id: str, body: Repair | None = None) -> dict[str, Any]:
        require(session_id)
        return mgr.repair(session_id, resume=(body or Repair()).resume)

    @app.get("/api/sessions/{session_id}/stream")
    async def stream(session_id: str, request: Request, after: int = Query(0, ge=0),
                     close_when_idle: bool = False) -> StreamingResponse:
        require(session_id)
        last = after
        if request.headers.get("last-event-id", "").isdigit():
            last = max(last, int(request.headers["last-event-id"]))

        async def gen():
            nonlocal last
            idle = 0
            while True:
                if await request.is_disconnected():
                    return
                rows = await asyncio.to_thread(rt.store.load_after, session_id, last, 500)
                for r in rows:
                    last = r["seq"]
                    yield f"id: {r['seq']}\nevent: {r['type']}\ndata: {json.dumps(r)}\n\n"
                if rows:
                    idle = 0
                    continue
                idle += 1
                if close_when_idle:
                    row = rt.store.get_session(session_id)
                    if row and row["status"] in STREAM_END and row["head_seq"] <= last:
                        yield f"event: end\ndata: {json.dumps({'status': row['status']})}\n\n"
                        return
                if idle % 300 == 0:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.05)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/results")
    def results() -> Any:
        p = ROOT / "bench" / "results" / "results.json"
        if not p.exists():
            raise HTTPException(404, "benchmark has not been run")
        return json.loads(p.read_text())

    ui = Path(os.getenv("ASCP_UI_DIR", str(ROOT / "ui")))
    if ui.is_dir():
        app.mount("/", StaticFiles(directory=ui, html=True), name="ui")
    return app


def export_session(mgr: SessionManager, session_id: str) -> dict[str, Any]:
    """Self-contained trace of a session: raw events (file contents omitted) and the folded step view."""
    st = mgr.state(session_id)
    raw = []
    for e in mgr.rt.store.load_after(session_id, 0, 100000):
        p = dict(e["payload"])
        if e["type"] == "session_created":
            p = {k: v for k, v in p.items() if k not in ("files", "llm", "check")}
            p["files"] = sorted(e["payload"]["files"])
        if "delta" in p:
            p["files_changed"] = sorted(p.pop("delta"))
        p.pop("native", None)
        raw.append({"seq": e["seq"], "type": e["type"], "payload": p, "hash": e["hash"][:12],
                    "created_at": e["created_at"]})
    return {"session": st.summary(), "steps": [s.to_dict(include_delta=False) for s in st.steps], "events": raw}
