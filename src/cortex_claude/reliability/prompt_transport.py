"""The per-prompt client uses the standard library only."""
from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

from cortex_claude.reliability.hook_input import HOOK_METADATA_FIELDS

MAX_DAEMON_REQUEST = 1_000_000
PROMPT_TIMEOUT = 1.0  # Leave time for local recovery within the Claude hook's 3 s budget.
HookReply = tuple[dict, str | None]


def forward_prompt(
    home: Path, payload: dict, client: str, input_bytes: int
) -> tuple[HookReply | None, str | None]:
    """Return (hook reply, replay key). A lost reply can be recovered locally."""
    cwd = payload.get("cwd") or "."
    if not isinstance(cwd, str) or client not in {"claude", "codex"}:
        return None, None
    request_id = os.urandom(16).hex()
    # The daemon may have started in a different directory from the editor.
    sent_id = None
    try:
        if not os.path.isabs(cwd):
            cwd = os.path.join(os.getcwd(), cwd)
        fields = {k: payload[k] for k in ("prompt", "session_id", "thread-id", *HOOK_METADATA_FIELDS) if k in payload}
        request = {"action": "prompt_hook", "client": client, "request_id": request_id,
                   "input_bytes": input_bytes, "payload": {**fields, "cwd": cwd}}
        data = json.dumps(request, separators=(",", ":")).encode()
        if len(data) > MAX_DAEMON_REQUEST:
            return None, None
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            deadline = time.monotonic() + PROMPT_TIMEOUT
            sock.settimeout(PROMPT_TIMEOUT)
            sock.connect(str(home / "cortex.sock"))
            sent_id = request_id
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            response = bytearray()
            while len(response) <= MAX_DAEMON_REQUEST:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    decoded = json.loads(response)
                    if isinstance(decoded, dict) and isinstance(decoded.get("hook"), dict):
                        diagnostic = decoded.get("diagnostic")
                        if diagnostic is None or isinstance(diagnostic, str):
                            return (decoded["hook"], diagnostic), request_id
                    if isinstance(decoded, dict) and (decoded.get("busy") is True
                                                       or decoded.get("error") == "unknown action: prompt_hook"):
                        return None, None
                    break
                response.extend(chunk)
    except (OSError, ValueError, RecursionError):
        pass
    return None, sent_id
