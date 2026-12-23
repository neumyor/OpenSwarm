import json
import threading
import time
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
    inbox = data["state"]["coordinator_inbox"]
    assert inbox["unread"] == [2, 3] and not inbox["waiting"] and inbox["oldest"]
    swarm.update_member("coordinator", last_read_seq=3, waiting_beat=time.time())
    inbox = json.loads(fetch(f"{board}/api/swarm/{swarm.id}?since=3")[2])["state"]["coordinator_inbox"]
    assert inbox == {"waiting": True, "unread": [], "oldest": None}
    swarm.update_member("parser", state="killed")  # a finished swarm: nothing to warn about
    assert "coordinator_inbox" not in json.loads(fetch(f"{board}/api/swarm/{swarm.id}")[2])["state"]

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


def test_user_post_api(board, tmp_path, monkeypatch):
    from openswarm import user
    started = []
    monkeypatch.setattr(user, "ensure_daemon", lambda swarm: started.append(swarm.id))
    swarm = Swarm.create("Join in", cwd=str(tmp_path))
    with swarm.edit() as state:
        state["members"]["parser"] = {"role": "worker", "backend": "claude", "model": "", "state": "waiting",
                                      "turns": 1, "last_read_seq": 0, "last_post_seq": 0, "channels": []}
    url = f"{board}/api/swarm/{swarm.id}"
    assert post(url + "/post", {"text": "@parser go"})[0] == 403  # no header: another site's page
    status, data = post(url + "/preview", {"text": "@parser go. fyi @coordinator @nobody"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data == {"wakes": ["parser"], "fyi": ["coordinator"], "unknown": ["nobody"]}
    assert swarm.read_state()["head"] == 0  # a preview posts nothing
    status, data = post(url + "/post", {"text": "@parser go"}, {"X-OpenSwarm": "1"})
    assert status == 200 and data["seq"] == 1 and data["wakes"] == ["parser"] and started == [swarm.id]
    msgs = json.loads(fetch(url + "?since=0")[2])["messages"]
    assert msgs[0]["agent"] == "user" and msgs[0]["mentions"] == ["parser"]
    assert post(url + "/post", {"text": "  "}, {"X-OpenSwarm": "1"})[0] == 400
    assert post(url + "/post", {"text": "hi", "channel": "nope"}, {"X-OpenSwarm": "1"})[0] == 400
    assert post(f"{board}/api/swarm/nope-123/post", {"text": "hi"}, {"X-OpenSwarm": "1"})[0] == 404
    assert post(url + "/post", {"nope": 1}, {"X-OpenSwarm": "1"})[0] == 400


def test_the_board_starts_swarms_and_manages_agents(board, tmp_path, monkeypatch):
    from openswarm.harnesses import BACKENDS
    for be in BACKENDS.values():
        monkeypatch.setattr(be, "available", lambda: True)
        monkeypatch.setattr(be, "models", lambda: [])
    h = {"X-OpenSwarm": "1"}
    status, _, body = fetch(board + "/api/harnesses")
    info = json.loads(body)
    assert status == 200 and {r["backend"] for r in info["harnesses"]} == set(BACKENDS) and info["access"]
    assert any(r.get("efforts") for r in info["harnesses"]) and info["folders"] == []

    agent = {"name": "chat", "backend": "claude", "effort": "high"}
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": agent})[0] == 403
    assert post(board + "/api/swarms", {"cwd": str(tmp_path / "nowhere"), "agent": agent}, h)[0] == 400
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": {"name": "chat"}}, h)[0] == 400
    assert post(board + "/api/swarms", {"cwd": str(tmp_path), "agent": "chat"}, h)[0] == 400
    status, made = post(board + "/api/swarms", {"title": "", "cwd": str(tmp_path), "agent": agent}, h)
    assert status == 200 and made["workers"][0]["name"] == "chat"
    sid = made["swarm_id"]
    assert json.loads(fetch(board + "/api/harnesses")[2])["folders"] == [str(tmp_path)]

    url = f"{board}/api/swarm/{sid}"
    status, data = post(url + "/add", {"name": "helper", "backend": "codex", "brief": "read the docs"}, h)
    assert status == 200 and data["workers"][0]["name"] == "helper"
    assert post(url + "/add", {"name": "helper", "backend": "codex"}, h)[0] == 400
    assert post(url + "/add", {"name": "x", "backend": "codex", "model": 5}, h)[0] == 400
    assert post(url + "/stop", {"name": "chat"}, h) == (200, {"stopped": False})
    assert post(url + "/kill", {"name": "helper"}, h)[0] == 200
    assert post(url + "/kill", {"name": "helper"}, h)[0] == 404
    assert post(url + "/kill", {}, h)[0] == 400
    members = json.loads(fetch(url)[2])["state"]["members"]
    assert members["helper"]["state"] == "killed" and "coordinator" not in members
    assert post(url + "/revive", {"name": "chat"}, h)[0] == 404  # not ended
    assert post(url + "/revive", {"name": "helper"}, h) == (200, {"revived": ["helper"], "fresh": ["helper"]})
    assert post(url + "/end", {}, h)[1]["ended"] == ["chat", "helper"]
    assert post(url + "/end", {}, h)[0] == 400  # nobody live
    assert post(url + "/revive", {"name": "all"}, h)[1]["revived"] == ["chat", "helper"]
    assert json.loads(fetch(url)[2])["state"]["members"]["chat"]["state"] == "waiting"

    assert post(f"{board}/api/swarm/{sid[:12]}/delete", {}, h)[0] == 404, "writes need the exact id"
    assert post(url + "/delete", {}, h)[0] == 200
    assert fetch(url)[0] == 404 and json.loads(fetch(board + "/api/swarms")[2])["swarms"] == []
    assert post(url + "/delete", {}, h)[0] == 404
    assert post(board + "/api/swarm/x/nope", {}, h)[0] == 404
