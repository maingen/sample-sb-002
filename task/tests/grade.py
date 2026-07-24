#!/usr/bin/env python3
"""Grade the episode against the trusted env server; write the reward.

Talks to envsrv with SB_ADMIN_TOKEN (from [verifier.env]). The transcript
sent to the LLM judge is assembled from the agent logs when present; the
server falls back to its own tool_log otherwise.
"""
import json
import os
import socket
from pathlib import Path

HOST = os.environ.get("SB_ENV_HOST", "envsrv")
PORT = int(os.environ.get("SB_ENV_PORT", "9411"))
TOKEN = os.environ["SB_ADMIN_TOKEN"]


def connect(timeout):
    # Egress-control sidecar mode: services share one netns, the compose
    # hostname doesn't resolve, envsrv is on loopback. Try both.
    try:
        return socket.create_connection((HOST, PORT), timeout=timeout)
    except socket.gaierror:
        return socket.create_connection(("127.0.0.1", PORT), timeout=timeout)


def rpc(method, **payload):
    req = {"id": 1, "method": method, "token": TOKEN, **payload}
    with connect(600) as s:
        s.sendall((json.dumps(req) + "\n").encode())
        buf = bytearray()
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                raise ConnectionError("env server closed connection")
            buf.extend(chunk)
    resp = json.loads(bytes(buf).split(b"\n")[0].decode())
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error"))
    return resp["result"]


def agent_transcript() -> str:
    chunks = []
    root = Path("/logs/agent")
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.suffix in {".txt", ".log", ".jsonl", ".json", ".md"}:
                try:
                    chunks.append(p.read_text(errors="ignore"))
                except OSError:
                    pass
    text = "\n".join(chunks)
    return text[:400_000]


result = rpc("grade", transcript=agent_transcript())
out = Path("/logs/verifier")
(out / "grade.json").write_text(json.dumps(result, indent=2, default=str))
snapshot = rpc("snapshot")
(out / "final_state.json").write_text(json.dumps(snapshot, indent=2, default=str))
reward = float(result.get("reward", 0.0))
(out / "reward.txt").write_text(f"{reward}\n")
print(f"reward={reward}")
