import json
import os

from openswarm import progress
from openswarm.harnesses import BACKENDS
from openswarm.store import Swarm


def lines(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


CLAUDE = lines(
    {"type": "system", "subtype": "init", "session_id": "s1"},
    {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": ""}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/w/src/a.py"}},
        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "pytest -q"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "1\tx"},
        {"type": "tool_result", "tool_use_id": "t2", "content": "boom", "is_error": True}]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t3", "name": "mcp__openswarm__post_message",
         "input": {"text": "@coordinator [done] ok", "channel": "conv"}}]}},
    {"type": "assistant", "message": {"content": [{"type": "text", "text": "All done."}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "All done.", "session_id": "s1",
     "duration_ms": 1200, "num_turns": 3},
)


def test_claude_stream():
    r = progress.parse_turn(CLAUDE, "/w")
    assert r["done"] and not r["error"] and r["actions"] == 3
    read, run, post, text = r["steps"]
    assert (read["kind"], read["label"], read["status"]) == ("read", "src/a.py", "done")
    assert (run["kind"], run["label"], run["status"], run["error"]) == ("run", "pytest -q", "failed", "boom")
    assert (post["kind"], post["label"], post["status"]) == ("post", "#conv @coordinator [done] ok", "running")
    assert text == {"kind": "text", "text": "All done."}
    # the backend still reads the outcome from the stream
    res = BACKENDS["claude"].parse(CLAUDE, "", 0)
    assert res.ok and res.session == "s1" and res.final == "All done."


def test_running_and_legacy_turns():
    half = CLAUDE.split("\n")
    r = progress.parse_turn("\n".join(half[:3]) + "\n", "/w")
    assert not r["done"] and [s["status"] for s in r["steps"]] == ["running", "running"]
    legacy = progress.parse_turn(lines({"type": "result", "is_error": False, "result": "final words", "num_turns": 9}))
    assert legacy["done"] and legacy["actions"] == 0 and legacy["steps"] == [{"kind": "text", "text": "final words"}]
    failed = progress.parse_turn(lines({"type": "result", "is_error": True, "result": "API Error: 529"}))
    assert failed["error"] == "API Error: 529"


def test_dsh_and_codex_streams():
    dsh = progress.parse_turn(lines(
        {"type": "session", "sessionId": "x"},
        {"type": "tool_call", "callId": "c1", "tool": "write", "input": {"file_path": "/w/c.py", "content": "x"}},
        {"type": "tool_result", "callId": "c1", "status": "completed", "result": "ok"},
        {"type": "tool_call", "callId": "c2", "tool": "openswarm_swarm_wait", "input": {"since": 3}},
        {"type": "text", "text": "Created c.py"},
        {"type": "final", "sessionId": "x", "reason": {"kind": "completed"}, "text": "Created c.py"},
    ), "/w")
    assert dsh["done"] and [(s["kind"], s.get("label")) for s in dsh["steps"]] == \
        [("write", "c.py"), ("wait", ""), ("text", None)]
    codex = progress.parse_turn(lines(
        {"type": "thread.started", "thread_id": "th"},
        {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "go test ./..."}},
        {"type": "item.completed", "item": {"id": "i1", "type": "command_execution", "command": "go test ./...",
                                            "exit_code": 1, "aggregated_output": "FAIL"}},
        {"type": "item.completed", "item": {"id": "i2", "type": "file_change", "changes": [{"path": "/w/a.go"}]}},
        {"type": "item.completed", "item": {"id": "i3", "type": "agent_message", "text": "fixed"}},
        {"type": "turn.completed"},
    ), "/w")
    assert codex["done"] and [(s["kind"], s.get("status")) for s in codex["steps"]] == \
        [("run", "failed"), ("edit", "done"), ("text", None)]


def test_member_progress_and_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    swarm = Swarm.create("demo", cwd=str(tmp_path))
    logs = swarm.logs
    (logs / "w.001.prompt").write_text("You are \"w\", a worker")
    (logs / "w.001.out").write_text(CLAUDE)
    (logs / "w.001.err").write_text("")
    (logs / "w.002.prompt").write_text("[openswarm] The board has new posts")
    (logs / "w.002.out").write_text(CLAUDE.split("\n")[2] + "\n")
    (logs / "w-2.001.prompt").write_text("not this worker")
    member = {"role": "worker", "state": "working", "turns": 1, "cwd": "/w"}

    data = progress.member_progress(logs, "w", member)
    assert [(t["n"], t["status"], t["reason"]) for t in data["turns"]] == [(1, "ok", "brief"), (2, "running", "wake")]
    assert data["turn"]["n"] == 2 and data["turn"]["items"][-1]["status"] == "running"
    assert progress.member_progress(logs, "w", member, turn=1)["turn"]["actions"] == 3

    act = progress.current_activity(logs, "w", member)
    assert act["turn"] == 2 and act["actions"] == 2 and act["last"]["kind"] == "run"
    assert progress.current_activity(logs, "w", dict(member, state="waiting")) is None


def test_paths_in_commands_are_shortened():
    r = progress.parse_turn(lines(
        {"type": "tool_call", "callId": "c", "tool": "bash",
         "input": {"command": "git -C /s/x/workspaces/temps show abc && cat /w/src/a.py"}}), os.pathsep.join(["/w", "/s/x"]))
    assert r["steps"][0]["label"] == "git -C workspaces/temps show abc && cat src/a.py"


def test_agy_stream():
    def su(i, state, stype, **kw):
        return {"event": "step_update", "step_update": dict(step_index=i, state=state, step_type=stype, **kw)}
    r = progress.parse_turn(lines(
        {"event": "init", "conversation_id": "c", "init": {}},
        su(1, "ACTIVE", "tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "pytest -q"}}),
        su(1, "DONE", "tool", tool_name="run_command", tool_info={"parameters": {"CommandLine": "pytest -q"}}),
        su(2, "ERROR", "tool", tool_name="edit_file",
           tool_info={"parameters": {"TargetFile": "/w/a.py"}, "error": {"message": "denied"}}),
        su(3, "DONE", "tool", tool_name="call_mcp_tool", tool_info={"parameters": {
            "ServerName": "openswarm", "ToolName": "post_message", "Arguments": "{\"text\": \"@coordinator [done] ok\"}"}}),
        su(4, "ACTIVE", "agent_response", text_delta="All "),
        su(4, "DONE", "agent_response", text_delta="done.\n"),
        {"event": "result", "result": {"status": "SUCCESS", "response": "All done.", "duration_seconds": 2.5}},
    ), "/w")
    assert r["done"] and not r["error"] and r["actions"] == 3 and r["stats"]["duration_ms"] == 2500
    assert [(s["kind"], s.get("label"), s.get("status")) for s in r["steps"][:3]] == [
        ("run", "pytest -q", "done"), ("edit", "a.py", "failed"), ("post", "@coordinator [done] ok", "done")]
    assert r["steps"][1]["error"] == "denied" and r["steps"][3] == {"kind": "text", "text": "All done."}


def test_agy_truncated_arguments():
    def su(i, state, args):
        return {"event": "step_update", "step_update": {"step_index": i, "state": state, "step_type": "tool",
                "tool_name": "call_mcp_tool", "tool_info": {"parameters": {
                    "ServerName": "openswarm", "ToolName": "post_message", "Arguments": args}}}}
    cut = '{"text": "@reviewer please review\\n\\nsha abc\\…'
    r = progress.parse_turn(lines(su(5, "ACTIVE", "{}"), su(5, "DONE", cut)), "/w")
    assert r["steps"][0]["kind"] == "post" and r["steps"][0]["label"].startswith("@reviewer please review sha abc")


def test_tokens_from_every_harness():
    """Each harness's usage fields become input (cached included), output (thinking included) and the cached part."""
    claude = lines({"type": "result", "is_error": False, "result": "ok", "usage": {
        "input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 300, "output_tokens": 40}})
    codex = lines({"type": "turn.completed", "usage": {"input_tokens": 500, "cached_input_tokens": 400,
                                                       "output_tokens": 60, "reasoning_output_tokens": 20}})
    dsh = lines(*[{"type": "status", "phase": "step_end", "usage": {"inputTokens": 100, "outputTokens": 7,
                                                                  "cacheReadTokens": 900}}] * 2)
    agy = lines(
        {"event": "step_update", "step_update": {"step_index": 3, "state": "RUNNING", "step_type": "agent_response"}},
        {"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "agent_response",
                                                 "usage": {"input_tokens": 50, "output_tokens": 5,
                                                           "thinking_tokens": 3, "cache_read_tokens": 950}}})
    assert progress.parse_turn(claude, backend="claude")["tokens"] == {"input": 330, "output": 40, "cached": 300}
    assert progress.parse_turn(codex, backend="codex")["tokens"] == {"input": 500, "output": 60, "cached": 400}
    assert progress.parse_turn(dsh, backend="dsh")["tokens"] == {"input": 2000, "output": 14, "cached": 1800}
    assert progress.parse_turn(agy, backend="agy")["tokens"] == {"input": 1000, "output": 8, "cached": 950}


def test_usage_counts_running_time_only():
    turns = [
        {"started": 100, "ended": 160, "tokens": {"input": 1000, "output": 600, "cached": 900}},   # 60 s at 10 tok/s
        {"started": 1000, "ended": 1040, "tokens": {"input": 500, "output": 200, "cached": 0}},    # 40 s, long after a wait
        {"started": 2000, "running": True, "tokens": {"input": 0, "output": 0}},    # tokens come at the end
    ]
    u = progress.usage(turns, now=2010)
    assert u == {"seconds": 110.0, "input": 1500, "output": 800, "cached": 900, "cache": 0.6, "speed": 8.0}
    assert progress.usage([{"started": 5, "running": True, "tokens": {}}], now=9)["speed"] is None
    assert progress.usage([])["cache"] is None  # no input, no rate


def plan(call_id, name, *todos):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": call_id, "name": name, "input": {
        "todos": [{"content": text, "status": status} for text, status in todos]}}]}}


def test_a_turn_keeps_its_latest_todo_list(tmp_path, monkeypatch):
    first = plan("p1", "mcp__openswarm__todo", ("read the spec", "in_progress"), ("write the parser", "pending"))
    # the second call replaces the first; agy spells the tool name with single underscores
    second = plan("p2", "mcp_openswarm_todo", ("read the spec", "completed"), ("write the parser", "in_progress"),
                  ("add tests", "pending"), ("", "pending"), ("odd status", "later"))
    r = progress.parse_turn(lines(first, second), "/w")
    assert [s["kind"] for s in r["steps"]] == ["plan", "plan"]
    assert r["todo"] == [{"text": "read the spec", "status": "completed"},
                         {"text": "write the parser", "status": "in_progress"},
                         {"text": "add tests", "status": "pending"},
                         {"text": "odd status", "status": "pending"}]
    assert progress.parse_turn(lines({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": "a"}}]}}))["todo"] == []

    monkeypatch.setenv("OPENSWARM_HOME", str(tmp_path / "home"))
    swarm = Swarm.create("demo", cwd=str(tmp_path))
    (swarm.logs / "w.001.prompt").write_text("[openswarm] wake")
    (swarm.logs / "w.001.out").write_text(lines(first, second))
    member = {"role": "worker", "state": "working", "turns": 0, "cwd": "/w"}
    assert progress.current_activity(swarm.logs, "w", member)["todo"] == {
        "done": 1, "total": 4, "doing": "write the parser"}
    assert progress.member_progress(swarm.logs, "w", member)["turn"]["todo"][1]["status"] == "in_progress"
    (swarm.logs / "w.001.out").write_text(lines(plan("p3", "mcp__openswarm__todo")))
    assert "todo" not in progress.current_activity(swarm.logs, "w", member)  # an emptied list shows nothing
