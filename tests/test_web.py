import json
import threading
import urllib.error
import urllib.request

import pytest

from openswarm.store import Swarm
from openswarm.web import BRIEF_LIMIT, make_server


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def board():
    server = make_server("127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("Content-Type", ""), err.read()


def test_page_and_empty_list(board):
    status, ctype, body = fetch(board + "/")
    assert status == 200 and ctype.startswith("text/html")
    assert b"/api/swarm/" in body and b"<svg" in body

    status, ctype, body = fetch(board + "/api/swarms")
    assert status == 200 and ctype.startswith("application/json")
    assert json.loads(body)["swarms"] == []


def test_swarm_api(board, tmp_path):
    swarm = Swarm.create("Web demo", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["parser"] = {
            "role": "worker", "backend": "claude", "model": "", "state": "working",
            "brief": "x" * (BRIEF_LIMIT + 500), "turns": 1, "wake_mode": "mentions", "error": "",
            "last_read_seq": 0, "last_post_seq": 0, "parent": "coordinator", "channels": ["main"],
        }
    swarm.post("coordinator", "@parser please parse; see #1 and cc @all")
    swarm.post("parser", "@coordinator [done] parsed")
    swarm.post("openswarm", "@coordinator [error] parser crashed. fyi @parser")

    status, _, body = fetch(board + "/api/swarms")
    assert status == 200
    swarms = json.loads(body)["swarms"]
    assert [s["id"] for s in swarms] == [swarm.id]
    assert swarms[0]["head"] == 3 and swarms[0]["live_workers"] == ["parser"]
    assert swarms[0]["working"] == ["parser"] and swarms[0]["workers"] == 1

    status, ctype, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert status == 200 and ctype.startswith("application/json")
    data = json.loads(body)
    assert data["state"]["id"] == swarm.id and data["state"]["head"] == 3
    assert data["harnesses"]["claude"] == "Claude Code"
    assert len(data["state"]["members"]["parser"]["brief"]) == BRIEF_LIMIT
    assert [m["seq"] for m in data["messages"]] == [1, 2, 3]
    assert data["messages"][0]["mentions"] == ["all", "parser"]
    assert data["messages"][1]["mentions"] == ["coordinator"]
    assert {"seq", "agent", "text", "time", "mentions"} <= set(data["messages"][2])
    assert data["messages"][2]["fyi"] == ["parser"] and "fyi" not in data["messages"][1]

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=2")
    assert status == 200 and [m["seq"] for m in json.loads(body)["messages"]] == [3]

    # a unique id prefix resolves like everywhere else
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id[:15]}?since=3")
    assert status == 200 and json.loads(body)["messages"] == []

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=abc")
    assert status == 400 and "error" in json.loads(body)


def test_member_progress_api(board, tmp_path):
    swarm = Swarm.create("Progress", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["w"] = {"role": "worker", "backend": "claude", "model": "", "state": "working",
                                 "turns": 0, "cwd": str(tmp_path), "brief": "b", "error": ""}
    (swarm.logs / "w.001.prompt").write_text("You are w")
    (swarm.logs / "w.001.out").write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}]}}) + "\n")

    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}/member/w")
    data = json.loads(body)
    assert status == 200 and data["turn"]["running"] and data["turn"]["items"][0]["label"] == "ls"
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert json.loads(body)["state"]["members"]["w"]["activity"]["last"]["kind"] == "run"
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/nobody")[0] == 404
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/coordinator")[0] == 404
    assert fetch(f"{board}/api/swarm/{swarm.id}/member/w?turn=x")[0] == 400


def test_unknown_and_bad_ids(board, tmp_path):
    Swarm.create("Other", cwd=str(tmp_path))
    for bad in ("no-such-swarm", "..%2F..%2Fetc", "%2Ftmp"):
        status, ctype, body = fetch(f"{board}/api/swarm/{bad}?since=0")
        assert status == 404, bad
        assert ctype.startswith("application/json") and "error" in json.loads(body)
    status, _, _ = fetch(board + "/nope")
    assert status == 404


def test_half_written_state_does_not_kill_server(board, tmp_path):
    swarm = Swarm.create("Broken", cwd=str(tmp_path))
    swarm.state_path.write_text("{not json", encoding="utf-8")
    status, _, body = fetch(f"{board}/api/swarm/{swarm.id}?since=0")
    assert status == 503 and "error" in json.loads(body)
    status, _, body = fetch(board + "/api/swarms")  # list_all skips the broken swarm
    assert status == 200 and json.loads(body)["swarms"] == []


def post(url, data, headers=None):
    req = urllib.request.Request(url, data=json.dumps(data).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def test_lessons_api(board):
    from openswarm import lessons
    status, _, body = fetch(board + "/api/lessons")
    assert status == 200 and json.loads(body) == {"text": "", "limit": lessons.LIMIT, "editable": True}
    # another site's page cannot add the header, so it cannot write
    assert post(board + "/api/lessons", {"text": "- injected"})[0] == 403
    status, data = post(board + "/api/lessons", {"text": "- split by files\n"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data["text"] == "- split by files" and lessons.read() == "- split by files\n"
    status, data = post(board + "/api/lessons", {"text": "x" * (lessons.LIMIT + 1)}, {"X-OpenSwarm": "1"})
    assert status == 400 and "under" in data["error"]
    assert post(board + "/api/lessons", {"nope": 1}, {"X-OpenSwarm": "1"})[0] == 400
    assert json.loads(fetch(board + "/api/lessons")[2])["text"] == "- split by files"
