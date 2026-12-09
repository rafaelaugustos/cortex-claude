import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from cortex_claude import daemon as daemon_module
from cortex_claude.learning.extraction import Observation
from cortex_claude.learning.store import LearningStore
from cortex_claude.reliability.prompt_transport import MAX_DAEMON_REQUEST


@pytest.fixture
def home(monkeypatch):
    # macOS limits Unix socket paths to 103 bytes.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="cx-prompt-") as tmp:
        root = Path(tmp).resolve()
        (root / "config.json").write_text('{"learning":{"semantic_enabled":false}}')
        (root / "project").mkdir()
        guard = root / "guard"
        guard.mkdir()
        (guard / "sitecustomize.py").write_text(
            "import sys\n"
            "class Guard:\n"
            "    def find_spec(self, fullname, path=None, target=None):\n"
            "        if fullname in {'tiktoken','cortex_claude.learning.store','torch','numpy'}:\n"
            "            raise ImportError('heavy import in prompt client: ' + fullname)\n"
            "sys.meta_path.insert(0, Guard())\n"
        )
        monkeypatch.setattr(daemon_module, "CORTEX_HOME", root)
        with LearningStore(root) as store:
            store.observe(Observation("Use pytest for database tests", "testing", "personal", "tests", True),
                          str(root / "project"), "seed")
        yield root


def make_daemon():
    daemon = object.__new__(daemon_module.CortexDaemon)
    daemon._prompt_slots = asyncio.Semaphore(2)
    return daemon


async def invoke(home, client="codex", *, sid="example", turn=None, guard=False, **fields):
    payload = {"session_id": sid, "prompt": "How should I run the tests?", **fields}
    if turn:
        payload["turn_id"] = turn
    env = {**os.environ, "CORTEX_HOME": str(home)}
    if guard:
        env["PYTHONPATH"] = os.pathsep.join([str(home / "guard"), env.get("PYTHONPATH", "")])
    proc = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "cortex_claude", "hook", "UserPromptSubmit", client],
        input=json.dumps(payload).encode(), capture_output=True, timeout=8, cwd=home / "project", env=env)
    assert proc.returncode == 0 and not proc.stderr, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout) if proc.stdout else {}


@pytest.mark.asyncio
@pytest.mark.parametrize("client", ["claude", "codex"])
async def test_installed_command_returns_same_context_without_loading_store(home, client):
    expected = await invoke(home, client, sid="offline")
    assert "Use pytest" in expected["hookSpecificOutput"]["additionalContext"]
    server = await asyncio.start_unix_server(make_daemon().handle_client, path=str(home / "cortex.sock"))
    async with server:
        assert await invoke(home, client, guard=True) == expected
        assert await invoke(home, client, guard=True) == {}
        assert await invoke(home, client, sid="other", prompt="Beach vacation plans", guard=True,
                            metadata="x" * MAX_DAEMON_REQUEST) == {}
    with LearningStore(home) as store:
        sid = client + ":example"
        assert store.conn.execute("SELECT origin FROM sessions WHERE id=?", (sid,)).fetchone()[0] == str(home / "project")
        assert store.conn.execute("SELECT count(*) FROM deliveries WHERE session_id=?", (sid,)).fetchone()[0] == 1
    assert len(list((home / "recovery/receipts").glob("*.json"))) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "turn"), [("disconnect", None), ("disconnect", "identified"), ("timeout", None)])
async def test_lost_response_after_durable_delivery_replays_reply_once(home, fault, turn):
    daemon = make_daemon()
    remote_replies = []
    release = asyncio.Event()
    closed = asyncio.Event()

    async def drop_reply(reader, writer):
        try:
            request = json.loads(await reader.read())
            remote_replies.append(await daemon._dispatch(request["action"], request))
            if fault == "timeout":
                await release.wait()
        finally:
            writer.close()
            await writer.wait_closed()
            closed.set()

    server = await asyncio.start_unix_server(drop_reply, path=str(home / "cortex.sock"))
    async with server:
        try:
            recovered = await invoke(home, turn=turn)
        finally:
            release.set()
        await asyncio.wait_for(closed.wait(), timeout=2)
    assert "Use pytest" in recovered["hookSpecificOutput"]["additionalContext"]
    assert [r["hook"] for r in remote_replies] == [recovered]
    with LearningStore(home) as store:
        tokens = store.conn.execute("SELECT injected_tokens FROM sessions WHERE id='codex:example'").fetchone()[0]
        saved = store.conn.execute("SELECT result FROM prompt_replies").fetchone()[0]
        assert tokens == json.loads(saved)["tokens"] > 0
        assert store.conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
        with store.conn:
            store.conn.execute("UPDATE prompt_replies SET expires_at=0")
    with LearningStore(home) as store:
        assert store.conn.execute("SELECT count(*) FROM prompt_replies").fetchone()[0] == 0
    assert len(list((home / "recovery/receipts").glob("*.json"))) == 1


@pytest.mark.asyncio
async def test_older_busy_and_oversized_transport_requests_use_local_hook(home):
    calls = []

    async def decline(reader, writer):
        request = json.loads(await reader.read())
        calls.append(request["action"])
        response = {"busy": True} if len(calls) == 1 else {"error": "unknown action: prompt_hook"}
        writer.write(json.dumps(response).encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(decline, path=str(home / "cortex.sock"))
    async with server:
        first = await invoke(home, sid="busy", cwd=".")
        assert "Use pytest" in first["hookSpecificOutput"]["additionalContext"]
        assert await invoke(home, sid="previous-version") == first
        assert await invoke(home, sid="large", transcript_path="x" * MAX_DAEMON_REQUEST) == first
    assert calls == ["prompt_hook", "prompt_hook"]
    assert len(list((home / "recovery/receipts").glob("*.json"))) == 3


@pytest.mark.asyncio
async def test_concurrent_attempts_share_one_delivery_and_one_event(home):
    daemon = make_daemon()
    request = {"action": "prompt_hook", "client": "claude", "request_id": "b" * 32, "input_bytes": 100,
               "payload": {"cwd": str(home / "project"), "session_id": "same", "prompt": "How should I run the tests?"}}
    replies = await asyncio.gather(*(daemon._dispatch("prompt_hook", request) for _ in range(2)))
    contexts = [r["hook"]["hookSpecificOutput"]["additionalContext"] for r in replies]
    assert contexts[0] == contexts[1] and "Use pytest" in contexts[0]
    with LearningStore(home) as store:
        assert store.conn.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
        assert store.conn.execute("SELECT count(*) FROM prompt_replies").fetchone()[0] == 1
    assert len(list((home / "recovery/receipts").glob("*.json"))) == 1
