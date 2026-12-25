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


SWARMLESS = ("list", "models", "guide", "lessons")


def call(mcp, tool, **args):
    """Call a tool. For a coordinator's server, name the swarm the way a coordinator does:
    "new" for an add with a title, then the id that add returned."""
    if not getattr(mcp, "is_worker", False) and "swarm_id" not in args and args.get("action") not in SWARMLESS:
        new = tool == "swarm" and args.get("action") == "add" and "title" in args and not getattr(mcp, "swarm_id", None)
        if new or getattr(mcp, "swarm_id", None):
            args["swarm_id"] = "new" if new else mcp.swarm_id
    result = asyncio.run(mcp.call_tool(tool, args))
    blocks = result[0] if isinstance(result, tuple) else result
    text = blocks[0].text
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if isinstance(data, dict) and tool == "swarm" and args.get("swarm_id") == "new":
        mcp.swarm_id = data["swarm_id"]
    return data


def as_worker(monkeypatch, swarm, name):
    monkeypatch.setenv("OPENSWARM_DIR", str(swarm.dir))
    monkeypatch.setenv("OPENSWARM_MEMBER", name)
    mcp = server_mod.build_server()
    mcp.is_worker = True
    return mcp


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


def test_a_new_swarm_needs_a_title(env):
    coord = server_mod.build_server()
    with pytest.raises(Exception, match="title"):
        asyncio.run(coord.call_tool("swarm", {"action": "add", "swarm_id": "new", "name": "w", "brief": "x"}))
    out = call(coord, "swarm", action="add", title="trend survey", name="w", brief="x")
    assert Swarm.find(out["swarm_id"]).read_state()["title"] == "trend survey"
    call(coord, "swarm", action="add", name="v", brief="y", title="renamed")
    assert Swarm.find(out["swarm_id"]).read_state()["title"] == "renamed"
    assert call(coord, "swarm", action="title", title="final")["title"] == "final"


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
    assert "swarm{action:'lessons'}" in note["next"] and "only when the user says so" in note["next"]
    assert "next" not in call(coord, "post_message", text="@w [done]? not yet")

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


def test_coordinator_wait_marks_itself_reachable_and_says_why_to_wait_again(env, monkeypatch):
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="w", brief="x")
    swarm = Swarm.find(out["swarm_id"])
    swarm.update_member("w", state="working")
    marks = []
    original = Swarm.update_member

    def spy(self, name, **fields):
        if name == "coordinator" and "waiting_beat" in fields:
            marks.append(fields["waiting_beat"])
        original(self, name, **fields)

    monkeypatch.setattr(Swarm, "update_member", spy)
    out = call(coord, "swarm_wait", since=1, timeout=5)
    assert out["status"].startswith("[timeout]") and "w is still working" in out["status"]
    assert "cannot reach you" in out["status"] and f'swarm_wait{{swarm_id: "{swarm.id}", since: 1}} again now' in out["status"]
    assert isinstance(marks[0], float) and marks[-1] is None
    assert swarm.read_state()["members"]["coordinator"]["waiting_beat"] is None


def test_coordinator_hears_of_posts_it_missed(env, monkeypatch):
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="w", brief="x")
    swarm = Swarm.find(out["swarm_id"])
    assert "for_you" not in call(coord, "swarm", action="status")
    worker = as_worker(monkeypatch, swarm, "w")
    seq = call(worker, "post_message", text="@coordinator [done] built it")["seq"]
    call(worker, "post_message", text="fyi @coordinator also tidied the docs")  # informs only
    assert "for_you" not in call(worker, "swarm", action="status")  # workers are woken instead

    monkeypatch.delenv("OPENSWARM_DIR")
    monkeypatch.delenv("OPENSWARM_MEMBER")
    out = call(coord, "swarm", action="status")
    assert out["for_you"].startswith(f"1 post for you that you have not read (#{seq})")
    assert f"#{seq}" in call(coord, "post_message", text="@w thanks")["for_you"]
    call(coord, "read_board")
    assert "for_you" not in call(coord, "swarm", action="status")


def test_user_posts_wake_members_and_posts_to_user_wake_no_one(env, monkeypatch):
    from openswarm import user
    started = []
    monkeypatch.setattr(user, "ensure_daemon", lambda swarm: started.append(swarm.id))
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="test swarm", name="w", brief="x")
    call(coord, "swarm", action="add", name="v", brief="y")
    swarm = Swarm.find(out["swarm_id"])
    for n in ("w", "v"):
        swarm.update_member(n, state="waiting")
    with pytest.raises(Exception, match="user"):
        asyncio.run(coord.call_tool("swarm", {"action": "add", "swarm_id": swarm.id, "name": "user", "brief": "x"}))

    sent = user.post(swarm, "@w please also cover the empty case. fyi @coordinator")
    assert sent["wakes"] == ["w"] and sent["fyi"] == ["coordinator"] and started == [swarm.id]
    msg = swarm.messages(0)[-1]
    assert msg["agent"] == "user" and msg["seq"] == sent["seq"]
    state = swarm.read_state()
    assert wake_trigger("w", state["members"]["w"], swarm.messages(0)) == sent["seq"]
    assert wake_trigger("v", state["members"]["v"], swarm.messages(0)) is None
    assert "user" not in state["members"]

    assert user.preview(swarm, "@v and @ghost")["unknown"] == ["ghost"]
    assert user.post(swarm, "just a note")["wakes"] == [] and started == [swarm.id]  # wakes no one: no daemon
    with pytest.raises(ValueError, match="empty"):
        user.post(swarm, "   ")
    with pytest.raises(ValueError, match="no channel"):
        user.post(swarm, "@w hi", channel="nope")

    worker = as_worker(monkeypatch, swarm, "w")
    out = call(worker, "post_message", text="@user which edge cases matter most?")
    assert out["wakes"] == [] and "do not wait" in out["user"] and "warning" not in out and "note" not in out
    head = swarm.read_state()["head"]
    for n in ("v", "coordinator"):
        assert wake_trigger(n, dict(swarm.read_state()["members"][n], wake_mode="mentions"),
                            swarm.messages(head - 1)) is None
    out = call(worker, "post_message", text="@coordinator [done] fyi @user")
    assert out["wakes"] == ["coordinator"] and "user" in out


def test_coordinator_names_its_swarm_on_every_call(env):
    coord = server_mod.build_server()
    for tool, args in [("post_message", {"text": "@w hi"}), ("read_board", {}), ("swarm_wait", {"since": 0})]:
        with pytest.raises(Exception, match="swarm_id"):
            asyncio.run(coord.call_tool(tool, args))
    with pytest.raises(Exception, match="swarm_id"):
        asyncio.run(coord.call_tool("swarm", {"action": "add", "title": "t", "name": "w", "brief": "x"}))
    out = call(coord, "swarm", action="add", title="first", name="w", brief="x")
    for action in ("status", "kill", "title", "add"):
        with pytest.raises(Exception, match="swarm_id"):
            asyncio.run(coord.call_tool("swarm", {"action": action, "name": "w", "title": "t", "brief": "x"}))
    assert call(coord, "swarm", action="list")["swarms"][0]["id"] == out["swarm_id"]  # needs no swarm
    with pytest.raises(Exception, match="no swarm"):
        asyncio.run(coord.call_tool("swarm", {"action": "status", "swarm_id": "nope"}))


def test_two_coordinators_on_one_server_do_not_cross(env):
    """Some harnesses start one MCP server for all their chats: two coordinators then share it."""
    server = server_mod.build_server()
    a = call(server, "swarm", action="add", swarm_id="new", title="first", name="agy", brief="x")["swarm_id"]
    b = call(server, "swarm", action="add", swarm_id="new", title="second", name="agy", brief="y")["swarm_id"]
    assert a != b
    out = call(server, "swarm", action="kill", swarm_id=a, name="agy")
    assert out["swarm_id"] == a and out["title"] == "first" and out["names"] == ["agy"]
    assert Swarm.find(a).read_state()["members"]["agy"]["state"] == "killed"
    assert Swarm.find(b).read_state()["members"]["agy"]["state"] != "killed"
    call(server, "swarm", action="title", swarm_id=a, title="renamed")
    assert Swarm.find(b).read_state()["title"] == "second"
    posted = call(server, "post_message", swarm_id=b, text="@agy go on")
    assert posted["swarm_id"] == b and Swarm.find(a).read_state()["head"] == 1
    with pytest.raises(Exception, match="already taken"):  # names stay taken, killed or not
        asyncio.run(server.call_tool("swarm", {"action": "add", "swarm_id": a, "name": "agy", "brief": "z"}))
    out = call(server, "swarm_wait", swarm_id=a, since=1, timeout=5)
    assert out["swarm_id"] == a and out["status"].startswith("[idle]")


def test_a_worker_stays_in_its_own_swarm(env, monkeypatch):
    coord = server_mod.build_server()
    first = call(coord, "swarm", action="add", title="first", name="w", brief="x")["swarm_id"]
    other = call(coord, "swarm", action="add", swarm_id="new", title="second", name="v", brief="y")["swarm_id"]
    worker = as_worker(monkeypatch, Swarm.find(first), "w")
    with pytest.raises(Exception, match="own swarm"):
        asyncio.run(worker.call_tool("swarm", {"action": "status", "swarm_id": other}))
    assert call(worker, "swarm", action="status")["swarm_id"] == first


def test_effort_in_add_model_and_status(env, monkeypatch):
    from openswarm.harnesses import DshBackend
    monkeypatch.setattr(DshBackend, "models", lambda self: [])  # any provider/model, whatever this machine has
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="effort", name="writer", backend="claude", model="sonnet",
               effort="HIGH", brief="x")
    swarm = Swarm.find(out["swarm_id"])
    assert swarm.read_state()["members"]["writer"]["effort"] == "high"
    status = call(coord, "swarm", action="status")
    row = [m for m in status["members"] if m["name"] == "writer"][0]
    assert row["model"] == "sonnet" and row["effort"] == "high"
    models = call(coord, "swarm", action="models")
    hints = {b["backend"]: b.get("effort") for b in models["backends"]}
    assert all(hints[b] for b in ("claude", "codex", "dsh", "agy"))

    out = call(coord, "swarm", action="model", name="writer", effort="low")  # effort alone keeps the model
    assert out["model"] == "sonnet" and out["effort"] == "low"
    out = call(coord, "swarm", action="model", name="writer", effort="")
    assert out["effort"] == "" and swarm.read_state()["members"]["writer"]["model"] == "sonnet"
    with pytest.raises(Exception, match="model or effort"):
        asyncio.run(coord.call_tool("swarm", {"action": "model", "swarm_id": swarm.id, "name": "writer"}))

    # harness rules run on add and on a later switch
    out = call(coord, "swarm", action="add", name="neon", backend="agy", model="gemini-x", effort="low",
               brief="y")
    assert swarm.read_state()["members"]["neon"]["effort"] == "low"
    with pytest.raises(Exception, match="already sets"):
        asyncio.run(coord.call_tool("swarm", {"action": "add", "swarm_id": swarm.id, "name": "n2", "backend": "agy",
                                              "model": "gemini-x-high", "effort": "low", "brief": "z"}))
    with pytest.raises(Exception, match="already sets"):
        asyncio.run(coord.call_tool("swarm", {"action": "model", "swarm_id": swarm.id, "name": "neon",
                                              "model": "gemini-x-high"}))  # the old effort would conflict
    with pytest.raises(Exception, match="with effort"):  # dsh sets the effort on the model
        asyncio.run(coord.call_tool("swarm", {"action": "add", "swarm_id": swarm.id, "name": "d", "backend": "dsh",
                                              "effort": "high", "brief": "w"}))
    out = call(coord, "swarm", action="add", name="d", backend="dsh", model="p/m", effort="high", brief="w")
    assert swarm.read_state()["members"]["d"]["effort"] == "high"
    d = [m for m in call(coord, "swarm", action="status")["members"] if m["name"] == "d"][0]
    assert d["model"] == "p/m" and d["effort"] == "high"


# ---- swarms the user leads from the board ---------------------------------------


def test_the_user_starts_a_swarm_and_adds_agents(env):
    from openswarm import user
    with pytest.raises(ValueError, match="does not exist"):
        user.create("", str(env / "nowhere"), {"name": "a", "backend": "claude"})
    with pytest.raises(ValueError, match="backend must be one of"):
        user.create("", str(env), {"name": "a", "backend": "nope"})
    with pytest.raises(ValueError, match="name must be"):
        user.create("", str(env), {"name": "user", "backend": "claude"})
    assert Swarm.list_all() == [], "a failed check creates nothing"

    made = user.create("", str(env), {"name": "chat", "backend": "claude", "model": "sonnet", "effort": "high"})
    swarm = Swarm.find(made["swarm_id"])
    state = swarm.read_state()
    assert made["title"] == "chat · sonnet" and state["cwd"] == str(env) and set(state["members"]) == {"chat"}
    chat = state["members"]["chat"]
    assert (chat["state"], chat["parent"], chat["model"], chat["effort"]) == ("waiting", "user", "sonnet", "high")
    assert chat["wait_since"] == chat["brief_seq"] == 1

    user.add(swarm, {"name": "Helper", "backend": "codex", "brief": "summarize the README"})
    helper = swarm.read_state()["members"]["helper"]
    assert helper["state"] == "starting" and helper["parent"] == "user"
    brief = swarm.messages(0)[-1]
    assert brief["agent"] == "user" and brief["text"] == "@helper summarize the README"
    with pytest.raises(ValueError, match="already taken"):
        user.add(swarm, {"name": "helper", "backend": "codex"})
    with pytest.raises(ValueError, match="cwd"):
        user.add(swarm, {"name": "x", "backend": "codex", "cwd": str(env / "nowhere")})

    assert user.stop(swarm, "chat") == {"stopped": False}
    user.kill(swarm, "helper")
    assert swarm.read_state()["members"]["helper"]["state"] == "killed"
    with pytest.raises(LookupError):
        user.kill(swarm, "helper")
    with pytest.raises(LookupError):
        user.stop(swarm, "ghost")


def test_an_agent_the_user_adds_to_a_led_swarm_reports_to_the_user(env):
    from openswarm import user
    mcp = server_mod.build_server()
    call(mcp, "swarm", action="add", name="w", brief="work", title="job")
    swarm = Swarm.find(mcp.swarm_id)
    user.add(swarm, {"name": "side", "backend": "claude", "brief": "look into X"})
    post = swarm.messages(0)[-1]
    assert post["text"].endswith("fyi @coordinator") and swarm.read_state()["members"]["side"]["parent"] == "user"
    user.add(swarm, {"name": "quiet", "backend": "claude"})
    assert swarm.messages(0)[-1]["text"].endswith("fyi @coordinator")


def test_a_coordinator_takes_over_a_swarm_the_user_started(env):
    from openswarm import user
    made = user.create("research", str(env), {"name": "chat", "backend": "claude"})
    sid = made["swarm_id"]
    mcp = server_mod.build_server()
    for tool, args in (("swarm", {"action": "status"}), ("post_message", {"text": "hi"}), ("read_board", {})):
        with pytest.raises(Exception, match="has no coordinator.*resume"):
            asyncio.run(mcp.call_tool(tool, {"swarm_id": sid, **args}))

    out = call(mcp, "swarm", action="resume", swarm_id=sid)
    assert "You now lead this swarm" in out["note"]
    state = Swarm.find(sid).read_state()
    assert state["members"]["coordinator"]["role"] == "coordinator"
    assert state["members"]["chat"]["parent"] == ""
    notice = Swarm.find(sid).messages(0)[-1]
    assert notice["agent"] == "openswarm" and notice["text"].endswith("fyi @all")
    assert "now leads" not in call(mcp, "swarm", action="resume", swarm_id=sid).get("note", "")
    mcp.swarm_id = sid
    assert call(mcp, "post_message", text="@chat carry on")["wakes"] == ["chat"]


def test_the_user_deletes_a_swarm(env, monkeypatch):
    from openswarm import team, user
    made = user.create("tmp", str(env), {"name": "chat", "backend": "claude", "brief": "hi"})
    swarm = Swarm.find(made["swarm_id"])
    started = []
    monkeypatch.setattr(team, "ensure_daemon", lambda s: started.append(s.id))
    out = user.delete(swarm)
    assert started == [], "deleting must not start a daemon that would race the move"
    assert out["deleted"] == made["swarm_id"] and not swarm.dir.exists()
    assert Swarm.list_all() == []
    with pytest.raises(LookupError):
        Swarm.find(made["swarm_id"])


def test_a_new_swarm_is_created_only_when_its_first_worker_checks_out(env):
    mcp = server_mod.build_server()
    with pytest.raises(Exception, match="workspace must be"):
        asyncio.run(mcp.call_tool("swarm", {"action": "add", "swarm_id": "new", "title": "job", "name": "w",
                                            "brief": "b", "workspace": "bogus"}))
    with pytest.raises(Exception, match="backend must be"):
        asyncio.run(mcp.call_tool("swarm", {"action": "add", "swarm_id": "new", "title": "job", "name": "w",
                                            "brief": "b", "backend": "nope"}))
    assert Swarm.list_all() == []


def test_end_and_revive_keep_the_conversation(env, monkeypatch):
    coord = server_mod.build_server()
    out = call(coord, "swarm", action="add", title="redo", name="author", brief="x")
    call(coord, "swarm", action="add", name="reviewer", brief="y")
    swarm = Swarm.find(out["swarm_id"])
    with swarm.edit() as st:  # the author has a conversation, the reviewer never finished a turn
        st["members"]["author"].update(state="waiting", session="s-1", session_ready=True)
        st["members"]["reviewer"]["state"] = "waiting"

    out = call(coord, "swarm", action="kill", name="all")
    assert out["names"] == ["author", "reviewer"] and "revive" in out["note"]
    state = swarm.read_state()
    assert {state["members"][n]["state"] for n in ("author", "reviewer")} == {"killed"}
    with pytest.raises(Exception, match="no worker is live"):
        asyncio.run(coord.call_tool("swarm", {"action": "kill", "swarm_id": swarm.id, "name": "all"}))

    posted = call(coord, "post_message", text="@author please redo the intro")
    assert posted["wakes"] == [] and "revive it first" in posted["warning"]

    out = call(coord, "swarm", action="revive", name="all")
    assert out["names"] == ["author", "reviewer"] and "reviewer" in out["fresh"] and "author" not in out["fresh"]
    state = swarm.read_state()
    author = state["members"]["author"]
    assert author["state"] == "waiting" and author["session"] == "s-1" and author["session_ready"]
    # the post made while it was ended does not wake it; the next one does
    assert wake_trigger("author", author, swarm.messages(0)) is None
    seq = call(coord, "post_message", text="@author please redo the intro")["seq"]
    assert wake_trigger("author", swarm.read_state()["members"]["author"], swarm.messages(0)) == seq
    with pytest.raises(Exception, match="not ended"):
        asyncio.run(coord.call_tool("swarm", {"action": "revive", "swarm_id": swarm.id, "name": "author"}))

    # a worker manages only its own helpers, never "all"
    worker = as_worker(monkeypatch, swarm, "author")
    for action in ("kill", "revive"):
        with pytest.raises(Exception, match="only the coordinator"):
            asyncio.run(worker.call_tool("swarm", {"action": action, "name": "all"}))


def test_only_a_worker_has_the_todo_tool(env, monkeypatch):
    lead = server_mod.build_server()
    assert "todo" not in [x.name for x in asyncio.run(lead.list_tools())]
    call(lead, "swarm", action="add", title="t", name="w", brief="x")
    swarm = Swarm.find(lead.swarm_id)
    worker = as_worker(monkeypatch, swarm, "w")
    assert "todo" in [x.name for x in asyncio.run(worker.list_tools())]
    plan = [{"content": "a", "status": "completed"}, {"content": "b", "status": "in_progress"}]
    assert call(worker, "todo", todos=plan).startswith("ok: 1 of 2 done")
    with pytest.raises(Exception):
        call(worker, "todo", todos=[{"content": "a", "status": "later"}])
