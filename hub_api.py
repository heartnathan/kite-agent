"""HTTP interface of the collaboration hub.

/api/hub/*            hub console (web login cookie or Bearer KITE_PASSWORD)
/api/hub/v1/*         external: Kite instance interconnect (Bearer KITE_HUB_TOKEN) + external agents (Bearer member token)
/mcp/hub              MCP server (Streamable HTTP, JSON responses), same tokens as above
/a2a                  A2A JSON-RPC (Bearer KITE_HUB_TOKEN)
/.well-known/agent-card.json, /.well-known/agent.json   A2A agent card (public, contains no secrets)
"""
from __future__ import annotations

import json
import secrets
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

import hub as hub_mod
import hub_skills
from hub import Hub, HubError

PUBLIC_PREFIXES = ("/api/hub/v1/", "/.well-known/agent")
PUBLIC_PATHS = {"/mcp/hub", "/a2a"}
MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def is_public_path(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _bearer(request: Request) -> str:
    h = request.headers.get("authorization", "")
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


def base_url(request: Request) -> str:
    if hub_mod.PUBLIC_URL:
        return hub_mod.PUBLIC_URL
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip() or request.url.scheme
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip() or request.headers.get("host") \
        or request.url.netloc
    return f"{proto}://{host}"


def _err(exc: HubError):
    return HTTPException(exc.status, str(exc))


# ---------------------------------------------------------------- request models

class PeerIn(BaseModel):
    name: str | None = Field(None, max_length=64)
    kind: str | None = None
    url: str | None = Field(None, max_length=2000)
    token: str | None = Field(None, max_length=4000)
    clear_token: bool = False
    config: dict | None = None
    enabled: bool | None = None


class RoomIn(BaseModel):
    name: str | None = Field(None, max_length=80)
    topic: str | None = Field(None, max_length=4000)
    mode: str | None = None
    max_turns: int | None = None
    config: dict | None = None
    agents: list[str] | None = None


class MemberIn(BaseModel):
    kind: str = "local"
    ref: str = ""
    peer_id: str = ""
    name: str = ""
    avatar: str = ""
    role: str = ""
    config: dict | None = None


class MemberPatch(BaseModel):
    name: str | None = None
    avatar: str | None = None
    role: str | None = None
    config: dict | None = None
    position: int | None = None


class PostIn(BaseModel):
    content: str = Field(..., min_length=1, max_length=100000)
    sender_name: str = Field("User", max_length=64)


class TaskIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = ""
    assignee: str = ""
    room_id: str = ""
    depends_on: list[str] | None = None


class PlanIn(BaseModel):
    goal: str = Field(..., min_length=1, max_length=20000)
    coordinator: str = ""
    auto_run: bool = True


class InvokeIn(BaseModel):
    agent: str = ""
    message: str = Field(..., min_length=1, max_length=200000)
    instructions: str = ""
    sender: str = ""
    room: str = ""
    depth: int = 0


class CompleteIn(BaseModel):
    result: str = ""
    failed: bool = False


class AskIn(BaseModel):
    target: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1, max_length=200000)
    room_id: str = ""


class V1Post(BaseModel):
    content: str = Field(..., min_length=1, max_length=100000)
    sender_name: str = ""
    room_id: str = ""

class V1Task(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = ""
    assignee: str = ""
    room_id: str = ""


# ---------------------------------------------------------------- routes


def make_router(hub: Hub, *, authed, password: str) -> APIRouter:
    r = APIRouter()

    # ---------- external authentication ----------
    def instance_ok(request: Request) -> bool:
        tok = _bearer(request)
        if tok and hub.token and secrets.compare_digest(tok.encode(), hub.token.encode()):
            return True
        if tok and password and secrets.compare_digest(tok.encode(), password.encode()):
            return True
        return authed(request) and bool(password)

    def scope(request: Request):
        """('instance', None) or ('member', member); neither → 401."""
        if instance_ok(request):
            return "instance", None
        m = hub.member_by_token(_bearer(request))
        if m:
            return "member", m
        raise HTTPException(401, "Bearer token required: KITE_HUB_TOKEN for instance-to-instance calls, a member token for external agents")

    def need_instance(request: Request):
        if not instance_ok(request):
            if not hub.token:
                raise HTTPException(403, "KITE_HUB_TOKEN is not set on this instance; calls from other instances / A2A are not accepted")
            raise HTTPException(401, "Bearer KITE_HUB_TOKEN required")

    def depth_of(request: Request, body_depth: int = 0) -> int:
        try:
            h = int(request.headers.get("x-kite-hub-depth") or 0)
        except ValueError:
            h = 0
        return max(h, int(body_depth or 0), 0)

    # ---------- hub console ----------
    @r.get("/api/hub/info")
    def info(request: Request):
        b = base_url(request)
        return {"enabled": True, "name": hub.public_name(), "version": hub.version,
                "token_configured": bool(hub.token), "base_url": b,
                "mcp_url": b + "/mcp/hub", "a2a_card": b + "/.well-known/agent-card.json",
                "a2a_url": b + "/a2a", "invoke_url": b + "/api/hub/v1/invoke",
                "inbound_mode": hub_mod.INBOUND_MODE, "max_depth": hub_mod.MAX_DEPTH,
                "allow_root": hub_mod.ALLOW_ROOT,
                "exposed_agents": hub_mod.EXPOSED_AGENTS, "room_modes": list(hub_mod.ROOM_MODES),
                "peer_kinds": list(hub_mod.PEER_KINDS)}

    @r.get("/api/hub/peers")
    def peers():
        return [hub.public_peer(p) for p in hub.list_peers()]

    @r.post("/api/hub/peers", status_code=201)
    def create_peer(body: PeerIn):
        try:
            return hub.public_peer(hub.save_peer(body.model_dump()))
        except HubError as e:
            raise _err(e)

    @r.patch("/api/hub/peers/{pid}")
    def patch_peer(pid: str, body: PeerIn):
        try:
            return hub.public_peer(hub.save_peer(body.model_dump(), pid))
        except HubError as e:
            raise _err(e)

    @r.delete("/api/hub/peers/{pid}")
    def del_peer(pid: str):
        if not hub.delete_peer(pid):
            raise HTTPException(404, "Connection not found")
        return {"ok": True}

    @r.post("/api/hub/peers/{pid}/test")
    def test_peer(pid: str):
        try:
            return {"ok": True, "card": hub.test_peer(pid)}
        except HubError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=200)

    @r.get("/api/hub/targets")
    def targets():
        return hub.targets()

    @r.post("/api/hub/ask")
    def ask(body: AskIn):
        """Console "ask directly": call one agent directly, outside any room."""
        try:
            t = hub.resolve_target(body.target, body.room_id)
        except HubError as e:
            raise _err(e)
        res = hub.invoke(t, body.message, room_id=body.room_id, sender="User")
        return {"ok": bool(res.get("ok")), "target": t["name"], "reply": res.get("content") or "",
                "run_id": res.get("run_id", "")}

    @r.get("/api/hub/rooms")
    def rooms():
        return hub.list_rooms()

    @r.post("/api/hub/rooms", status_code=201)
    def create_room(body: RoomIn):
        try:
            return hub.save_room(body.model_dump())
        except HubError as e:
            raise _err(e)

    @r.get("/api/hub/rooms/{rid}")
    def get_room(rid: str):
        room = hub.get_room(rid)
        if not room:
            raise HTTPException(404, "Room not found")
        return {**room, "members": hub.members(rid), "state": hub.room_state(rid), "folder": hub.room_dir(rid)}

    @r.patch("/api/hub/rooms/{rid}")
    def patch_room(rid: str, body: RoomIn):
        try:
            return hub.save_room(body.model_dump(exclude_none=True), rid)
        except HubError as e:
            raise _err(e)

    @r.delete("/api/hub/rooms/{rid}")
    def del_room(rid: str):
        if not hub.delete_room(rid):
            raise HTTPException(404, "Room not found")
        return {"ok": True}

    @r.post("/api/hub/rooms/{rid}/members", status_code=201)
    def add_member(rid: str, body: MemberIn, request: Request):
        try:
            m = hub.add_member(rid, body.model_dump())
        except HubError as e:
            raise _err(e)
        if m.get("token"):
            m["join"] = join_info(request, m["token"])
        return m

    def join_info(request: Request, token: str) -> dict:
        b = base_url(request)
        return {"mcp_url": b + "/mcp/hub", "rest_base": b + "/api/hub/v1/room", "token": token,
                "mcp_config": {"mcpServers": {"kite-hub": {"type": "http", "url": b + "/mcp/hub",
                                                           "headers": {"Authorization": "Bearer " + token}}}}}

    @r.patch("/api/hub/members/{mid}")
    def patch_member(mid: str, body: MemberPatch):
        try:
            return hub.update_member(mid, body.model_dump(exclude_none=True))
        except HubError as e:
            raise _err(e)

    @r.post("/api/hub/members/{mid}/token")
    def regen_token(mid: str, request: Request):
        try:
            tok = hub.regenerate_token(mid)
        except HubError as e:
            raise _err(e)
        return {"ok": True, "token": tok, "join": join_info(request, tok)}

    @r.delete("/api/hub/members/{mid}")
    def del_member(mid: str):
        if not hub.remove_member(mid):
            raise HTTPException(404, "Member not found")
        return {"ok": True}

    @r.get("/api/hub/rooms/{rid}/messages")
    def room_messages(rid: str, after: int = 0, limit: int = 300):
        return hub.messages(rid, after, limit)

    @r.post("/api/hub/rooms/{rid}/messages", status_code=201)
    def post(rid: str, body: PostIn):
        try:
            return hub.post_message(rid, body.content, sender_name=body.sender_name or "User")
        except HubError as e:
            raise _err(e)

    @r.delete("/api/hub/rooms/{rid}/messages")
    def clear(rid: str):
        hub.clear_messages(rid)
        return {"ok": True}

    @r.post("/api/hub/rooms/{rid}/stop")
    def stop(rid: str):
        return {"ok": hub.stop_room(rid)}

    @r.get("/api/hub/rooms/{rid}/poll")
    def poll(rid: str, after: int = 0, v: int = -1, wait: float = 25.0):
        """Long poll: returns when there are new messages / speaking status / task changes (waits at most wait seconds)."""
        if not hub.get_room(rid):
            raise HTTPException(404, "Room not found")
        cur = hub.version_counter
        if v >= cur:
            cur = hub.wait_change(v, max(0.0, min(wait, 55.0)))
        return {"v": cur, "messages": hub.messages(rid, after, 500), "state": hub.room_state(rid),
                "tasks": hub.list_tasks(rid, "", 300)}

    @r.post("/api/hub/rooms/{rid}/plan")
    def plan(rid: str, body: PlanIn):
        try:
            return hub.plan_goal(rid, body.goal, body.coordinator, body.auto_run)
        except HubError as e:
            raise _err(e)

    @r.get("/api/hub/tasks")
    def tasks(room_id: str | None = None, status: str = ""):
        return hub.list_tasks(room_id, status)

    @r.post("/api/hub/tasks", status_code=201)
    def create_task(body: TaskIn):
        try:
            return hub.create_task(title=body.title, description=body.description, assignee=body.assignee,
                                   room_id=body.room_id, depends_on=body.depends_on or [])
        except HubError as e:
            raise _err(e)

    @r.post("/api/hub/tasks/{tid}/cancel")
    def cancel_task(tid: str):
        try:
            return hub.cancel_task(tid)
        except HubError as e:
            raise _err(e)

    @r.post("/api/hub/tasks/{tid}/retry")
    def retry_task(tid: str):
        try:
            return hub.retry_task(tid)
        except HubError as e:
            raise _err(e)

    @r.post("/api/hub/tasks/{tid}/complete")
    def complete_task_ui(tid: str, body: CompleteIn):
        try:
            return hub.complete_task(tid, body.result, body.failed, by="User")
        except HubError as e:
            raise _err(e)

    @r.delete("/api/hub/tasks/{tid}")
    def del_task(tid: str):
        return {"ok": hub.delete_task(tid)}

    @r.get("/api/hub/jobs")
    def jobs():
        return [hub.public_job(j) for j in sorted(hub.jobs.values(), key=lambda x: -x["created"])][:100]

    # ---------- external: instance interconnect ----------
    @r.get("/api/hub/v1/card")
    def v1_card(request: Request):
        need_instance(request)
        return hub.card()

    @r.post("/api/hub/v1/invoke")
    def v1_invoke(body: InvokeIn, request: Request, wait: float = 0):
        need_instance(request)
        try:
            job = hub.start_job(body.agent, body.message, instructions=body.instructions,
                                sender=body.sender or request.headers.get("x-kite-hub-from", ""),
                                room=body.room, depth=depth_of(request, body.depth))
        except HubError as e:
            raise _err(e)
        if wait:
            hub.wait_job(job["job_id"], wait)
        return hub.public_job(job)

    @r.get("/api/hub/v1/jobs/{jid}")
    def v1_job(jid: str, request: Request, wait: float = 0):
        need_instance(request)
        job = hub.wait_job(jid, wait)
        if not job:
            raise HTTPException(404, "Job not found or expired")
        return hub.public_job(job)

    @r.post("/api/hub/v1/jobs/{jid}/cancel")
    def v1_job_cancel(jid: str, request: Request):
        need_instance(request)
        job = hub.jobs.get(jid)
        if not job:
            raise HTTPException(404, "Job not found or expired")
        job["cancel"].cancel()
        return {"ok": True}

    # ---------- external: external agents joining a room (REST) ----------
    def room_of(request: Request, room_id: str = ""):
        kind, m = scope(request)
        if kind == "member":
            return hub.get_room(m["room_id"]), m
        room = hub.find_room(room_id) if room_id else None
        if not room:
            raise HTTPException(400, "The instance token requires room_id")
        return room, None

    def room_view(room, me):
        return {"room": {k: room[k] for k in ("id", "name", "topic", "mode")},
                "me": {"id": me["id"], "name": me["name"]} if me else None,
                "members": [{"id": m["id"], "name": m["name"], "kind": m["kind"], "role": m.get("role") or ""}
                            for m in hub.members(room["id"])]}

    @r.get("/api/hub/v1/room")
    def v1_room(request: Request, room_id: str = ""):
        room, me = room_of(request, room_id)
        return room_view(room, me)

    @r.get("/api/hub/v1/rooms")
    def v1_rooms(request: Request):
        need_instance(request)
        return [{"id": x["id"], "name": x["name"], "topic": x["topic"]} for x in hub.list_rooms()]

    def read_msgs(room, me, after, wait, only_mentions):
        v = hub.version_counter
        deadline = time.time() + max(0.0, min(float(wait or 0), 55.0))
        while True:
            items = hub.messages(room["id"], after, 200)
            if me and only_mentions:
                items = [x for x in items if me["id"] in x["mentions"]]
            if items or time.time() >= deadline:
                break
            v = hub.wait_change(v, deadline - time.time())
        return [{"seq": x["seq"], "sender": x["sender_name"], "kind": x["sender_kind"], "content": x["content"],
                 "mentions_me": bool(me and me["id"] in x["mentions"]), "task_id": x["task_id"],
                 "created_at": x["created_at"]} for x in items]

    @r.get("/api/hub/v1/room/messages")
    def v1_messages(request: Request, after: int = 0, wait: float = 0, only_mentions: bool = False,
                    room_id: str = ""):
        room, me = room_of(request, room_id)
        msgs = read_msgs(room, me, after, wait, only_mentions)
        return {"messages": msgs, "next_after": msgs[-1]["seq"] if msgs else after}

    @r.post("/api/hub/v1/room/messages", status_code=201)
    def v1_post(body: V1Post, request: Request):
        room, me = room_of(request, body.room_id)
        try:
            msg = hub.post_message(room["id"], body.content, sender_id=me["id"] if me else "",
                                   sender_name=me["name"] if me else (body.sender_name or "External agent"),
                                   sender_kind="external")
        except HubError as e:
            raise _err(e)
        return {"ok": True, "seq": msg["seq"], "mentions": msg["mentions"]}

    @r.get("/api/hub/v1/room/tasks")
    def v1_tasks(request: Request, status: str = "", room_id: str = ""):
        room, me = room_of(request, room_id)
        return [task_view(t, me) for t in hub.list_tasks(room["id"], status, 200)]

    def task_view(t, me):
        return {"id": t["id"], "title": t["title"], "description": t["description"], "status": t["status"],
                "assignee": t["assignee_name"], "assigned_to_me": bool(me and t["assignee"] == me["id"]),
                "depends_on": t["depends_on"], "result": t["result"], "created_by": t["created_by"]}

    @r.post("/api/hub/v1/room/tasks", status_code=201)
    def v1_create_task(body: V1Task, request: Request):
        room, me = room_of(request, body.room_id)
        try:
            t = hub.create_task(title=body.title, description=body.description, assignee=body.assignee,
                                room_id=room["id"], created_by=me["name"] if me else "External agent",
                                max_mode=hub_mod.INBOUND_MODE, members_only=True)
        except HubError as e:
            raise _err(e)
        return task_view(t, me)

    @r.post("/api/hub/v1/room/tasks/{tid}/claim")
    def v1_claim(tid: str, request: Request):
        kind, me = scope(request)
        if kind != "member":
            raise HTTPException(400, "Claiming a task requires a member token")
        try:
            return task_view(hub.claim_task(tid, me), me)
        except HubError as e:
            raise _err(e)

    @r.post("/api/hub/v1/room/tasks/{tid}/complete")
    def v1_complete(tid: str, body: CompleteIn, request: Request):
        kind, me = scope(request)
        t = hub.get_task(tid)
        if not t:
            raise HTTPException(404, "Task not found")
        if kind == "member" and (t["room_id"] != me["room_id"] or (t["assignee"] and t["assignee"] != me["id"])):
            raise HTTPException(403, "This task is not assigned to you")
        try:
            return task_view(hub.complete_task(tid, body.result, body.failed,
                                               by=me["name"] if me else "External agent"), me)
        except HubError as e:
            raise _err(e)

    # ---------- MCP server ----------
    def mcp_tools(kind):
        S = {"type": "string"}
        I = {"type": "integer"}
        room_tools = [
            ("hub_room_info", "Show the collaboration room you are in: name, topic and members.", {}, []),
            ("hub_read_messages", "Read room messages (after = the last seq you read; wait = seconds to long-poll for new messages, max 55).",
             {"after": I, "wait": I, "only_mentions": {"type": "boolean"}}, []),
            ("hub_post_message", "Post a message in the room; mention members with @name (mentioned agents will reply).", {"content": S}, ["content"]),
            ("hub_list_tasks", "List the room's tasks (optionally filter by status: pending/running/waiting/done/failed/cancelled).",
             {"status": S}, []),
            ("hub_create_task", "Create a task and assign it to a member (empty = open for anyone to claim); tasks assigned to an agent run automatically.",
             {"title": S, "description": S, "assignee": S}, ["title"]),
            ("hub_claim_task", "Claim an open task.", {"task_id": S}, ["task_id"]),
            ("hub_complete_task", "Report a task as done (or failed=true if it failed); result is the complete output.",
             {"task_id": S, "result": S, "failed": {"type": "boolean"}}, ["task_id", "result"]),
        ]
        inst_tools = [
            ("hub_list_agents", "List the agents on this Kite instance that can be called.", {}, []),
            ("hub_ask_agent", "Ask an agent on this Kite instance to handle a message and wait for its reply.",
             {"agent": S, "message": S}, ["message"]),
            ("hub_list_rooms", "List collaboration rooms.", {}, []),
        ]
        lst = list(room_tools)
        if kind == "instance":
            lst = inst_tools + [(n, d, {**p, "room_id": S}, req + ([] if n == "hub_list_rooms" else ["room_id"]))
                                for n, d, p, req in room_tools if n not in ("hub_claim_task",)]
        return [{"name": n, "description": d,
                 "inputSchema": {"type": "object", "properties": p, "required": req}} for n, d, p, req in lst]

    def wait_or_cancel(job) -> None:
        """Wait for a local job; past KITE_HUB_CALL_TIMEOUT_SEC cancel it so a caller never hangs forever."""
        if not job["event"].wait(hub_mod.CALL_TIMEOUT):
            job["cancel"].cancel()
            job["event"].wait(10)
            if job["status"] == "running":
                job["status"], job["error"] = "error", f"Timed out after {hub_mod.CALL_TIMEOUT:g}s"

    def mcp_call(kind, me, name, args, depth: int = 0):
        args = args or {}
        rid = me["room_id"] if me else str(args.get("room_id") or "")
        room = hub.get_room(rid) or (hub.find_room(rid) if rid else None)
        if name == "hub_list_agents" and kind == "instance":
            return hub.card()["agents"]
        if name == "hub_list_rooms" and kind == "instance":
            return [{"id": x["id"], "name": x["name"], "topic": x["topic"]} for x in hub.list_rooms()]
        if name == "hub_ask_agent" and kind == "instance":
            # depth = the caller's X-Kite-Hub-Depth (as for /invoke and A2A), so chained calls hit MAX_DEPTH
            job = hub.start_job(str(args.get("agent") or ""), str(args.get("message") or ""), origin="mcp",
                                depth=depth)
            wait_or_cancel(job)
            return {"ok": job["status"] == "done", "agent": job["agent"], "reply": job["reply"] or job["error"]}
        if not room:
            raise HubError("Room not found (the instance token requires room_id)")
        if name == "hub_room_info":
            return room_view(room, me)
        if name == "hub_read_messages":
            msgs = read_msgs(room, me, int(args.get("after") or 0), float(args.get("wait") or 0),
                             bool(args.get("only_mentions")))
            return {"messages": msgs, "next_after": msgs[-1]["seq"] if msgs else int(args.get("after") or 0)}
        if name == "hub_post_message":
            msg = hub.post_message(room["id"], str(args.get("content") or ""), sender_id=me["id"] if me else "",
                                   sender_name=me["name"] if me else "External agent", sender_kind="external")
            return {"ok": True, "seq": msg["seq"]}
        if name == "hub_list_tasks":
            return [task_view(t, me) for t in hub.list_tasks(room["id"], str(args.get("status") or ""), 100)]
        if name == "hub_create_task":
            t = hub.create_task(title=str(args.get("title") or ""), description=str(args.get("description") or ""),
                                assignee=str(args.get("assignee") or ""), room_id=room["id"],
                                created_by=me["name"] if me else "External agent",
                                max_mode=hub_mod.INBOUND_MODE, members_only=True)
            return task_view(t, me)
        if name == "hub_claim_task" and me:
            return task_view(hub.claim_task(str(args.get("task_id") or ""), me), me)
        if name == "hub_complete_task":
            t = hub.get_task(str(args.get("task_id") or ""))
            if not t or t["room_id"] != room["id"]:
                raise HubError("Task not found")
            if me and t["assignee"] and t["assignee"] != me["id"]:
                raise HubError("This task is not assigned to you")
            return task_view(hub.complete_task(t["id"], str(args.get("result") or ""), bool(args.get("failed")),
                                               by=me["name"] if me else "External agent"), me)
        raise HubError(f"Unknown tool: {name}")

    INSTRUCTIONS = ("You have joined a Kite collaboration room. Start with hub_room_info to learn about the room and its members, "
                    "keep reading new messages with hub_read_messages (pass after and wait), "
                    "post with hub_post_message (@name to mention someone), and use the task tools to claim and report work.")
    SKILL_METHODS = {"skills/list", "skills/get", "resources/list", "resources/read",
                     "resources/directory/read", "resources/templates/list"}

    def capabilities() -> dict:
        caps: dict = {"tools": {"listChanged": False}}
        if hub_skills.enabled():
            caps["resources"] = {"listChanged": False}
            caps["extensions"] = {hub_skills.EXT_ID: {"directoryRead": True}}
        return caps

    def skill_call(method: str, params: dict) -> dict:
        cat = hub_skills.SkillCatalog(hub.folder_skills, hub.db.list_skills())
        cursor = params.get("cursor")
        if method == "skills/list":
            return cat.list(cursor)
        if method == "skills/get":
            return cat.get(str(params.get("uri") or ""))
        if method == "resources/list":
            return {"resources": cat.resources()}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read":
            return cat.read(str(params.get("uri") or ""))
        return cat.read_dir(str(params.get("uri") or ""), cursor)

    @r.get("/mcp/hub")
    def mcp_get():
        return Response(status_code=405, headers={"Allow": "POST"})

    @r.delete("/mcp/hub")
    def mcp_delete():
        return Response(status_code=200)

    @r.post("/mcp/hub")
    async def mcp_post(request: Request):
        import asyncio
        try:
            kind, me = scope(request)
        except HTTPException as e:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": e.detail}},
                                status_code=401, headers={"WWW-Authenticate": "Bearer"})
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                                status_code=400)
        batch = isinstance(payload, list)
        reqs = payload if batch else [payload]

        def handle(msg):
            if not isinstance(msg, dict):
                return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if mid is None:      # notification
                return None
            try:
                if method == "initialize":
                    want = params.get("protocolVersion")
                    ver = want if want in MCP_VERSIONS else MCP_VERSIONS[1]
                    res = {"protocolVersion": ver, "capabilities": capabilities(),
                           "serverInfo": {"name": "kite-hub", "title": f"Kite collaboration hub ({hub.public_name()})",
                                          "version": hub.version},
                           "instructions": INSTRUCTIONS}
                elif method == "ping":
                    res = {}
                elif method == "tools/list":
                    res = {"tools": mcp_tools(kind)}
                elif method == "tools/call":
                    try:
                        out = mcp_call(kind, me, params.get("name"), params.get("arguments"), depth_of(request))
                        text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
                        res = {"content": [{"type": "text", "text": text}], "isError": False}
                    except HubError as e:
                        res = {"content": [{"type": "text", "text": str(e)}], "isError": True}
                elif method == "server/discover":
                    res = {"resultType": "complete", "supportedVersions": list(MCP_VERSIONS),
                           "capabilities": capabilities(),
                           "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "kite-hub",
                                                                            "version": hub.version}},
                           "instructions": INSTRUCTIONS, "ttlMs": 60000, "cacheScope": "private"}
                elif hub_skills.enabled() and method in SKILL_METHODS:
                    try:
                        res = skill_call(method, params)
                    except hub_skills.SkillsError as e:
                        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(e)}}
                elif method in ("resources/list", "resources/templates/list", "prompts/list"):
                    key = {"resources/templates/list": "resourceTemplates"}.get(method, method.split("/")[0])
                    res = {key: []}
                else:
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
                return {"jsonrpc": "2.0", "id": mid, "result": res}
            except Exception as exc:  # noqa: BLE001
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(exc)}}

        outs = []
        for m in reqs:
            o = await asyncio.to_thread(handle, m)
            if o is not None:
                outs.append(o)
        if not outs:
            return Response(status_code=202)
        headers = {}
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in reqs):
            headers["Mcp-Session-Id"] = uuid.uuid4().hex
        return JSONResponse(outs if batch else outs[0], headers=headers)

    # ---------- A2A ----------
    def agent_card(request: Request) -> dict:
        b = base_url(request)
        return {
            "protocolVersion": "0.3.0", "name": f"Kite Agent · {hub.public_name()}",
            "description": "Kite Agent instance: callable agents are listed as skills (choose one with message.metadata.agent; default "
                           f"{hub_mod.DEFAULT_AGENT}).",
            "url": b + "/a2a", "preferredTransport": "JSONRPC", "version": hub.version,
            "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": False},
            "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/plain"],
            "skills": [{"id": a["id"], "name": a["name"], "description": a["description"] or a["name"],
                        "tags": ["kite"]} for a in hub.local_agents(exposed_only=True)],
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "security": [{"bearer": []}],
        }

    @r.get("/.well-known/agent-card.json")
    def card1(request: Request):
        if not hub.token:
            raise HTTPException(404, "A2A is not enabled (KITE_HUB_TOKEN is not set)")
        return agent_card(request)

    @r.get("/.well-known/agent.json")
    def card2(request: Request):
        return card1(request)

    def a2a_task(job) -> dict:
        state = {"running": "working", "done": "completed", "error": "failed",
                 "cancelled": "canceled"}.get(job["status"], "unknown")
        out = {"kind": "task", "id": job["job_id"], "contextId": job["context_id"],
               "status": {"state": state, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
               "metadata": {"agent": job["agent"]}}
        if job["status"] == "done":
            out["artifacts"] = [{"artifactId": job["job_id"] + "-reply", "name": "reply",
                                 "parts": [{"kind": "text", "text": job["reply"]}]}]
        elif job["status"] in ("error", "cancelled"):
            out["status"]["message"] = {"kind": "message", "role": "agent", "messageId": uuid.uuid4().hex,
                                        "parts": [{"kind": "text", "text": job["error"] or job["status"]}]}
        return out

    @r.post("/a2a")
    async def a2a(request: Request):
        import asyncio
        if not instance_ok(request):
            code = 403 if not hub.token else 401
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32001, "message": "Bearer KITE_HUB_TOKEN required"}}, status_code=code)
        try:
            msg = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        if not isinstance(msg, dict) or not isinstance(msg.get("params") or {}, dict):
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}

        def run():
            if method in ("message/send", "tasks/send"):
                m = params.get("message") or {}
                text = Hub.a2a_text(m)
                if not text:
                    return {"error": {"code": -32602, "message": "message has no text content"}}
                meta = {**(params.get("metadata") or {}), **(m.get("metadata") or {})}
                agent = str(meta.get("agent") or meta.get("skill") or "")
                job = hub.start_job(agent, text, origin="a2a", context_id=m.get("contextId") or "",
                                    depth=depth_of(request))
                blocking = (params.get("configuration") or {}).get("blocking", True)
                if blocking:
                    wait_or_cancel(job)
                return {"result": a2a_task(job)}
            if method == "tasks/get":
                job = hub.jobs.get(str(params.get("id") or ""))
                if not job:
                    return {"error": {"code": -32001, "message": "Task not found"}}
                return {"result": a2a_task(job)}
            if method == "tasks/cancel":
                job = hub.jobs.get(str(params.get("id") or ""))
                if not job:
                    return {"error": {"code": -32001, "message": "Task not found"}}
                job["cancel"].cancel()
                job["event"].wait(10)
                return {"result": a2a_task(job)}
            return {"error": {"code": -32601, "message": f"Method not found: {method}"}}

        try:
            out = await asyncio.to_thread(run)
        except HubError as e:
            out = {"error": {"code": -32000, "message": str(e)}}
        return JSONResponse({"jsonrpc": "2.0", "id": mid, **out})

    return r
