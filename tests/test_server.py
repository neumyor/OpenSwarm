import asyncio
import time
import json
import subprocess

import pytest

import openswarm.server as server_mod
from openswarm import compat
from openswarm.harnesses import BACKENDS
from openswarm.store import Swarm, addressed_to, visible, wake_trigger


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENSWARM_BACKEND", "claude")
    for key in ("OPENSWARM_DIR", "OPENSWARM_MEMBER", "OPENSWARM_SWARM"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(server_mod, "ensure_daemon", lambda swarm: None)
    for be in BACKENDS.values():
        monkeypatch.setattr(be, "available", lambda: True)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def call(mcp, tool, **args):
    result = asyncio.run(mcp.call_tool(tool, args))
    blocks = result[0] if isinstance(result, tuple) else result
    text = blocks[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


def as_worker(monkeypatch, swarm, name):
    monkeypatch.setenv("OPENSWARM_DIR", str(swarm.dir))
    monkeypatch.setenv("OPENSWARM_MEMBER", name)
    return server_mod.build_server()


def test_batch_add_kill_group_and_model(env):
    mcp = server_mod.build_server()
    out = call(mcp, "swarm", action="add", title="test swarm", name="tester", brief="Test your slice.", tasks=["api", "ui", "cli"])
    assert [w["name"] for w in out["workers"]] == ["tester-1", "tester-2", "tester-3"]
    swarm = Swarm.find(out["swarm_id"])
    texts = [m["text"] for m in swarm.messages(0)]
    assert texts[1].startswith("@tester-2 Test your slice.") and texts[1].endswith("Your slice: ui")
    assert addressed_to("tester-3", "@tester run everything")

    out = call(mcp, "swarm", action="model", name="tester", model="sonnet")
    assert out["names"] == ["tester-1", "tester-2", "tester-3"]
    assert swarm.read_state()["members"]["tester-1"]["model"] == "sonnet"

    out = call(mcp, "swarm", action="kill", name="tester")
    assert {m["state"] for n, m in swarm.read_state()["members"].items() if n != "coordinator"} == {"killed"}


def test_worker_helpers_and_permissions(env, monkeypatch):
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="lead", brief="Own the parser.")
    call(coord, "swarm", action="add", name="other", brief="Own the docs.")
    swarm = Swarm.find(out["swarm_id"])

    lead = as_worker(monkeypatch, swarm, "lead")
    out = call(lead, "swarm", action="add", name="helper", brief="Write the lexer tests.")
    member = swarm.read_state()["members"]["helper"]
    assert member["parent"] == "lead" and member["backend"] == "claude"
    with pytest.raises(Exception):
        asyncio.run(lead.call_tool("swarm", {"action": "kill", "name": "other"}))
    with pytest.raises(Exception):
        asyncio.run(lead.call_tool("swarm", {"action": "title", "title": "mine"}))
    assert call(lead, "swarm", action="kill", name="helper")["names"] == ["helper"]


def test_channels_view_and_wakeups(env, monkeypatch):
    coord = server_mod.build_server()
    call(coord, "swarm", action="add", title="test swarm", name="seed", brief="x")
    swarm = Swarm.find(Swarm.list_all()[0]["id"])
    call(coord, "swarm", action="channel", op="create", channel="parser", topic="lexer and parser")
    call(coord, "swarm", action="add", name="lexer", brief="Own the lexer.", channels=["parser"])
    call(coord, "swarm", action="add", name="docs", brief="Own the docs.")
    brief = swarm.messages(0)[-2]
    assert brief["channel"] == "parser" and brief["text"].startswith("@lexer")

    lexer = as_worker(monkeypatch, swarm, "lexer")
    posted = call(lexer, "post_message", text="token table is ready")
    assert posted["channel"] == "parser"
    state = swarm.read_state()
    msg = swarm.messages(0)[-1]
    assert not visible(msg, state["members"]["docs"].get("channels", []))
    assert visible(msg, [], everything=True)

    docs = as_worker(monkeypatch, swarm, "docs")
    assert all(m.get("channel", "main") == "main" for m in call(docs, "read_board", since=0)["messages"])
    call(docs, "post_message", text="@#parser is the AST stable?", channel="main")
    assert wake_trigger("lexer", swarm.read_state()["members"]["lexer"], swarm.messages(0)) == swarm.read_state()["head"]

    call(coord, "swarm", action="channel", op="archive", channel="parser")
    with pytest.raises(Exception):
        asyncio.run(lexer.call_tool("post_message", {"text": "late", "channel": "parser"}))


def test_fyi_post_informs_without_waking(env, monkeypatch):
    coord = server_mod.build_server()
    call(coord, "swarm", action="add", title="test swarm", name="docs", brief="Own the docs.")
    swarm = Swarm.find(Swarm.list_all()[0]["id"])
    call(coord, "swarm", action="channel", op="create", channel="parser", topic="lexer and parser")
    call(coord, "swarm", action="add", name="lexer", brief="Own the lexer.", channels=["parser"])
    call(coord, "swarm", action="add", name="ast", brief="Own the AST.", channels=["parser"])

    lexer = as_worker(monkeypatch, swarm, "lexer")
    out = call(lexer, "post_message", text="@ast the token names changed. fyi @docs @coordinator")
    assert out["channel"] == "parser" and out["wakes"] == ["ast"] and out["fyi"] == ["coordinator", "docs"]
    seq = out["seq"]
    state = swarm.read_state()
    assert wake_trigger("docs", state["members"]["docs"], swarm.messages(0)) != seq
    docs = as_worker(monkeypatch, swarm, "docs")  # docs is not in #parser, yet sees the post
    assert seq in [m["seq"] for m in call(docs, "read_board", since=0)["messages"]]

    out = call(lexer, "post_message", text="done. fyi @nobody")
    assert out["wakes"] == [] and "@nobody" in out["warning"]


def test_park_clamps_since_and_refuses_with_pending(env, monkeypatch):
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="w", brief="x")
    swarm = Swarm.find(out["swarm_id"])
    worker = as_worker(monkeypatch, swarm, "w")
    assert "Parked" in call(worker, "swarm_wait", since=999)
    assert swarm.read_state()["members"]["w"]["wait_since"] == swarm.read_state()["head"]
    call(coord, "post_message", text="@w next step")
    out = call(worker, "swarm_wait", since=1)
    assert out["status"].startswith("not parked")


def test_worktree_workspace(env):
    repo = env / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=repo, check=True)
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="author", brief="x", cwd=str(repo), workspace="worktree")
    worker = out["workers"][0]
    assert worker["branch"].startswith("openswarm/") and (env / worker["cwd"] / "a.txt").exists()
    out = call(coord, "swarm", action="add", name="other", brief="x", cwd=str(repo), workspace="clone")
    assert (env / out["workers"][0]["cwd"] / ".git").is_dir()


def test_coordinator_wait_reports_idle(env, monkeypatch):
    monkeypatch.setattr(server_mod, "IDLE_CONFIRM_SECONDS", 0.1)
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="w", brief="x")
    swarm = Swarm.find(out["swarm_id"])
    swarm.update_member("w", state="waiting")
    swarm.post("w", "result nobody was told about")
    out = call(coord, "swarm_wait", since=1, timeout=5)
    assert out["status"].startswith("[idle]") and out["messages"][-1]["text"] == "result nobody was told about"
    swarm.update_member("w", last_reply="I don't have access to the openswarm tools.")
    out = call(coord, "swarm_wait", since=2, timeout=5)
    assert "w ended its last turn without posting; it said: I don't have access" in out["status"]


def test_first_add_needs_a_title(env):
    coord = server_mod.build_server()
    with pytest.raises(Exception, match="title"):
        asyncio.run(coord.call_tool("swarm", {"action": "add", "name": "w", "brief": "x"}))
    assert call(coord, "swarm", action="title", title="trend survey")["status"] == "titled"
    out = call(coord, "swarm", action="add", name="w", brief="x")
    assert Swarm.find(out["swarm_id"]).read_state()["title"] == "trend survey"
    call(coord, "swarm", action="add", name="v", brief="y", title="renamed")
    assert Swarm.find(out["swarm_id"]).read_state()["title"] == "renamed"


def test_string_arguments_are_accepted():
    line = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                       "params": {"name": "read_board", "arguments": "{\"since\": 0}"}})
    fixed = json.loads(compat.lenient_line(line))
    assert fixed["params"]["arguments"] == {"since": 0}
    same = json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "x", "arguments": {"a": 1}}})
    assert compat.lenient_line(same) == same
    assert compat.lenient_line("not json") == "not json"


def test_coordinator_sets_limits(env):
    mcp = server_mod.build_server()
    call(mcp, "swarm", action="add", title="t", name="w", brief="b", limits={"stall_minutes": 45})
    swarm = Swarm.find(Swarm.list_all()[0]["id"])
    assert swarm.read_state()["members"]["w"]["limits"] == {"stall_minutes": 45}
    out = call(mcp, "swarm", action="limits", name="w", limits={"max_minutes": 0})
    assert out["limits"]["w"]["stall_minutes"] == 45 and out["limits"]["w"]["max_minutes"] == 0
    assert call(mcp, "swarm", action="limits", name="w")["status"] == "current"
    row = [m for m in call(mcp, "swarm", action="status")["members"] if m["name"] == "w"][0]
    assert row["limits"]["stall_minutes"] == 45 and row["limits"]["max_minutes"] == 0
    with pytest.raises(Exception, match="unknown limit"):
        call(mcp, "swarm", action="limits", name="w", limits={"stall": 1})
    with pytest.raises(Exception, match="name is required"):
        call(mcp, "swarm", action="limits", limits={"stall_minutes": 5})


def test_lessons_carry_from_one_swarm_to_the_next(env, monkeypatch):
    from openswarm import lessons
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="first", name="w", brief="x")
    assert out["lessons"] == "(none yet)" and "lessons_note" in out
    assert "lessons" not in call(coord, "swarm", action="add", name="v", brief="y")  # only when a swarm starts

    note = call(coord, "post_message", text="[done] all merged")
    assert "swarm{action:'lessons'}" in note["lessons"]
    assert "lessons" not in call(coord, "post_message", text="@w [done]? not yet")

    text = "- 2026-12-10 (first): brief goals, not steps."
    assert call(coord, "swarm", action="lessons", text=text)["status"] == "saved"
    assert call(coord, "swarm", action="lessons")["lessons"] == text
    assert text in call(coord, "swarm", action="guide")

    swarm = Swarm.find(out["swarm_id"])
    worker = as_worker(monkeypatch, swarm, "w")
    with pytest.raises(Exception, match="coordinator"):
        asyncio.run(worker.call_tool("swarm", {"action": "lessons", "text": "mine"}))

    monkeypatch.delenv("OPENSWARM_DIR")
    monkeypatch.delenv("OPENSWARM_MEMBER")
    nxt = server_mod.build_server()
    assert call(nxt, "swarm", action="add", title="second", name="w", brief="x")["lessons"] == text

    call(nxt, "swarm", action="lessons", text="- merged into one lesson")
    assert [p.read_text() for p in lessons.history().glob("*.md")] == [text + "\n"]
    with pytest.raises(Exception, match="under"):
        asyncio.run(nxt.call_tool("swarm", {"action": "lessons", "text": "x" * (lessons.LIMIT + 1)}))
    assert lessons.read().strip() == "- merged into one lesson"
