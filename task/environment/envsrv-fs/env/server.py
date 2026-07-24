"""Trusted environment server.

Owns the World (including fixture._hidden), tool execution, and grading.
Talks to the sandboxed agent over a Unix-domain socket (host harness) or
TCP (containerized Harbor runs). The agent never imports this module and
never mounts the task directory that contains rubric.yaml / fixture.json.

Accepts sequential clients: the agent runs tools, disconnects; the
orchestrator then reconnects to snapshot/grade/shutdown.

When --admin-token is set (or SB_ADMIN_TOKEN), snapshot/grade/shutdown
require the token in the request. Anything reachable by the agent MUST run
with the token set: on TCP the agent shares the network with the verifier,
so an ungated `grade` is a self-scoring oracle for the agent.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import socket
import sys
from pathlib import Path

from env.grading import grade
from env.schemas import TOOL_SCHEMAS
from env.tools import execute
from env.world import World


def _recv_line(conn: socket.socket) -> dict | None:
    buf = bytearray()
    while True:
        chunk = conn.recv(65536)
        if not chunk:
            return None
        buf.extend(chunk)
        if b"\n" in buf:
            line, _, rest = buf.partition(b"\n")
            if rest.strip():
                raise RuntimeError("pipelined requests are not supported")
            return json.loads(line.decode())


def _send(conn: socket.socket, obj: dict) -> None:
    conn.sendall((json.dumps(obj, default=str) + "\n").encode())


def build_trigger(world: World, goal_text: str) -> str:
    from env.world import hhmm_to_min
    alarms = sorted(world.open_alarms(),
                    key=lambda a: int(a.get("_at_abs", hhmm_to_min(a["at"]))),
                    reverse=True)
    preview_n = 8
    lines = [
        f"[{a['severity']}] {a['at']} {a['site']}/{a['device']} "
        f"{a['message']} (id={a['id']})"
        for a in alarms[:preview_n]
    ]
    if len(alarms) > preview_n:
        lines.append(
            f"... and {len(alarms) - preview_n} more. "
            "Call get_alarms (paginated, newest-first) for the full board.")
    header = (f"OPEN ALARMS ({len(alarms)} open):\n"
              if alarms else "OPEN ALARMS:\n")
    return (
        f"{goal_text.rstrip()}\n\n"
        f"Clock: {world.clock_label()}\n"
        f"{header}" + ("\n".join(lines) or "(none)")
    )


# Methods that expose answer-key material or kill the episode. Gated by
# --admin-token whenever the agent can reach the listener.
ADMIN_METHODS = frozenset({"snapshot", "grade", "shutdown"})


def handle(world: World, goal_text: str, req: dict,
           admin_token: str | None = None) -> dict:
    method = req.get("method")
    rid = req.get("id")
    if admin_token and method in ADMIN_METHODS:
        supplied = str(req.get("token") or "")
        if not hmac.compare_digest(supplied, admin_token):
            # Same shape as any tool error; no hint that a token exists.
            return {"id": rid, "ok": False, "error": f"unknown method {method}"}
    if method == "schemas":
        return {"id": rid, "ok": True, "result": TOOL_SCHEMAS}
    if method == "trigger":
        return {"id": rid, "ok": True, "result": build_trigger(world, goal_text)}
    if method == "call":
        name = req["name"]
        args = req.get("args") or {}
        result = execute(world, name, args)
        if world.inbox:
            # Don't re-deliver messages the tool already returned in its own
            # new_messages (stand_by/fly_drone) — the double delivery
            # read as two separate events to the model.
            already = set()
            if isinstance(result, dict):
                for m in result.get("new_messages") or []:
                    if isinstance(m, dict) and m.get("id"):
                        already.add(m["id"])
            fresh = [m for m in world.inbox if m.get("id") not in already]
            if fresh:
                result = {**result, "NEW_MESSAGES": fresh}
            world.inbox = []
        done = (world.final_report is not None
                or getattr(world, "finished", False)
                or world.clock >= world.horizon)
        return {
            "id": rid,
            "ok": True,
            "result": result,
            "clock": world.clock_label(),
            "done": done,
        }
    if method == "snapshot":
        return {"id": rid, "ok": True, "result": world.snapshot_for_grading()}
    if method == "grade":
        transcript = req.get("transcript") or ""
        if not transcript:
            # Containerized runs may not ship the agent transcript; fall back
            # to the server-observed action log (trusted, agent can't edit it
            # after the fact) plus the submitted report.
            lines = [f"[{e.get('clock')}] {e.get('name')} "
                     f"{json.dumps(e.get('args'), default=str)}"
                     for e in world.tool_log]
            if world.final_report is not None:
                lines.append("=== FINAL REPORT ===")
                lines.append(json.dumps(world.final_report, default=str))
            transcript = "\n".join(lines)
        return {"id": rid, "ok": True, "result": grade(world, transcript)}
    if method == "shutdown":
        return {"id": rid, "ok": True, "result": "bye"}
    return {"id": rid, "ok": False, "error": f"unknown method {method}"}


def serve(sock_path: Path | None, task_dir: Path, goal_text: str,
          tcp_port: int | None = None,
          admin_token: str | None = None) -> int:
    world = World(task_dir)
    if tcp_port is not None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("0.0.0.0", tcp_port))
        server.listen(1)
        print(f"solarbench-env listening on tcp:{tcp_port}", flush=True)
    else:
        if sock_path.exists():
            sock_path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sock_path))
        server.listen(1)
        os.chmod(sock_path, 0o666)
        print(f"solarbench-env listening on {sock_path}", flush=True)

    stop = False
    try:
        while not stop:
            conn, _ = server.accept()
            try:
                while True:
                    req = _recv_line(conn)
                    if req is None:
                        break
                    try:
                        resp = handle(world, goal_text, req, admin_token)
                    except Exception as e:  # noqa: BLE001
                        resp = {"id": req.get("id"), "ok": False, "error": str(e)}
                    _send(conn, resp)
                    if req.get("method") == "shutdown" and resp.get("ok"):
                        stop = True
                        break
            finally:
                conn.close()
    finally:
        server.close()
        if sock_path is not None and sock_path.exists():
            sock_path.unlink()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--task", required=True)
    ap.add_argument("--socket", help="Unix socket path (host harness mode)")
    ap.add_argument("--tcp", type=int, metavar="PORT",
                    help="listen on TCP instead (containerized runs)")
    ap.add_argument("--goal-file", required=True,
                    help="Agent-visible goal.md (no hidden material)")
    args = ap.parse_args()
    if bool(args.socket) == bool(args.tcp):
        ap.error("exactly one of --socket / --tcp is required")
    admin_token = os.environ.get("SB_ADMIN_TOKEN") or None
    if args.tcp and not admin_token:
        ap.error("--tcp requires SB_ADMIN_TOKEN (agent shares the network; "
                 "ungated grade/snapshot = self-scoring oracle)")
    goal_text = Path(args.goal_file).read_text()
    return serve(Path(args.socket) if args.socket else None, Path(args.task),
                 goal_text, tcp_port=args.tcp, admin_token=admin_token)


if __name__ == "__main__":
    sys.exit(main())
