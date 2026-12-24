import json
import subprocess

import pytest

from openswarm import progress
from openswarm.harnesses import BACKENDS
from openswarm.harnesses.opencode import OpenCodeBackend, config


def lines(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


def test_opencode_launch_resume_fork_model_and_effort(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENSWARM_WORKER_MODE", "safe")
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "web,run")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "secret")
    monkeypatch.setenv("OPENCODE_SERVER_USERNAME", "admin")
    server = {"command": "/py", "args": ["-m", "openswarm"], "env": {"OPENSWARM_DIR": "/s", "OPENSWARM_MEMBER": "w"}}
    base_member = {"name": "w", "cwd": str(tmp_path), "model": "anthropic/claude-sonnet-4-5",
                   "effort": "high", "session_ready": False}
    be = OpenCodeBackend()

    first = be.launch(base_member, server, tmp_path)
    assert first.prompt_on_stdin is True
    assert first.argv == ["opencode", "run", "--format", "json",
                          "--model", "anthropic/claude-sonnet-4-5", "--variant", "high"]
    assert "OPENCODE_SERVER_PASSWORD" not in first.env and "OPENCODE_SERVER_USERNAME" not in first.env
    assert first.env["OPENSWARM_DIR"] == "/s" and first.env["OPENSWARM_MEMBER"] == "w"

    cfg = json.loads(first.env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["mcp"]["openswarm"] == {
        "type": "local",
        "command": ["/py", "-m", "openswarm"],
        "enabled": True,
        "environment": {"OPENSWARM_DIR": "/s", "OPENSWARM_MEMBER": "w"},
    }
    assert cfg["permission"]["openswarm_*"] == "allow"
    assert cfg["permission"]["question"] == "deny"
    assert cfg["permission"]["bash"] == "allow"
    assert cfg["permission"]["webfetch"] == "allow"
    assert cfg["permission"]["read"]["~/.ssh/*"] == "deny"

    resumed = be.launch({**base_member, "session_ready": True, "session": "ses_123"}, server, tmp_path)
    assert resumed.argv[:6] == ["opencode", "run", "--format", "json", "--session", "ses_123"]
    assert "--fork" not in resumed.argv

    forked = be.launch({**base_member, "fork_session": "ses_root"}, server, tmp_path)
    assert forked.argv[:7] == ["opencode", "run", "--format", "json", "--session", "ses_root", "--fork"]

    suffixed = be.launch({**base_member, "model": "openai/gpt-5#high", "effort": "high"}, server, tmp_path)
    assert "--variant" not in suffixed.argv


def test_opencode_permissions_modes_and_worktree(tmp_path, monkeypatch):
    server = {"command": "/py", "args": [], "env": {}}
    member = {"name": "w", "cwd": str(tmp_path), "shared_dirs": [str(tmp_path / "shared")]}

    monkeypatch.setenv("OPENSWARM_WORKER_MODE", "safe")
    monkeypatch.setenv("OPENSWARM_WORKER_ALLOW", "")
    monkeypatch.setenv("OPENSWARM_OPENCODE_TOOLS", "tests,ruff *")
    monkeypatch.setattr("openswarm.harnesses.opencode.git_dir_outside", lambda _cwd: "/repo/.git")
    cfg = config(member, server)
    assert cfg["permission"]["webfetch"] == "deny" and cfg["permission"]["websearch"] == "deny"
    assert cfg["permission"]["bash"]["*"] == "deny"
    assert cfg["permission"]["bash"]["git commit *"] == "allow"
    assert cfg["permission"]["bash"]["pytest*"] == "allow"
    assert cfg["permission"]["bash"]["ruff *"] == "allow"
    assert cfg["permission"]["external_directory"]["*"] == "deny"
    assert cfg["permission"]["external_directory"]["/repo/.git/*"] == "allow"
    assert cfg["permission"]["external_directory"][f"{tmp_path / 'shared'}/*"] == "allow"

    monkeypatch.setenv("OPENSWARM_WORKER_MODE", "full")
    full_cfg = config(member, server)
    assert full_cfg["permission"] == {"*": "allow", "question": "deny"}


def test_opencode_parse_and_progress_stream():
    stream = lines(
        {"type": "step_start", "sessionID": "ses_abc", "part": {"type": "step-start"}},
        {"type": "tool_use", "sessionID": "ses_abc", "part": {
            "callID": "c1", "tool": "read",
            "state": {"status": "completed", "input": {"filePath": "/w/src/app.py"}}}},
        {"type": "tool_use", "sessionID": "ses_abc", "part": {
            "callID": "c2", "tool": "bash",
            "state": {"status": "completed", "input": {"command": "pytest -q"},
                      "metadata": {"exit": 1}, "output": "1 failed"}}},
        {"type": "tool_use", "sessionID": "ses_abc", "part": {
            "callID": "c3", "tool": "openswarm_post_message",
            "state": {"status": "completed", "input": {"text": "@coordinator [done] ok"}}}},
        {"type": "step_finish", "sessionID": "ses_abc", "part": {
            "reason": "tool-calls", "cost": 0.002,
            "tokens": {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 400, "write": 50}}}},
        {"type": "reasoning", "sessionID": "ses_abc", "part": {"text": "checking output"}},
        {"type": "text", "sessionID": "ses_abc", "part": {"text": "All done."}},
        {"type": "step_finish", "sessionID": "ses_abc", "part": {
            "reason": "stop", "cost": 0.001,
            "tokens": {"input": 50, "output": 10, "reasoning": 0, "cache": {"read": 200, "write": 0}}}},
    )
    res = BACKENDS["opencode"].parse("non-json banner\n" + stream, "", 0)
    assert res.ok and res.session == "ses_abc" and res.final == "All done."

    parsed = progress.parse_turn(stream, "/w")
    assert parsed["done"] and not parsed["error"] and parsed["actions"] == 3
    assert parsed["tokens"] == {"input": 800, "output": 35}
    assert parsed["stats"]["total_cost_usd"] == 0.003
    read, run, post, think, text = parsed["steps"]
    assert (read["kind"], read["label"], read["status"]) == ("read", "src/app.py", "done")
    assert (run["kind"], run["label"], run["status"], run["error"]) == ("run", "pytest -q", "failed", "1 failed")
    assert (post["kind"], post["label"], post["status"]) == ("post", "@coordinator [done] ok", "done")
    assert think == {"kind": "think", "text": "checking output"}
    assert text == {"kind": "text", "text": "All done."}


def test_opencode_parse_errors_and_stderr_fallback():
    be = OpenCodeBackend()
    err_stream = lines(
        {"type": "step_start", "sessionID": "ses_err", "part": {"type": "step-start"}},
        {"type": "error", "sessionID": "ses_err", "error": {"name": "APIError", "data": {"message": "rate limited"}}},
    )
    res = be.parse(err_stream, "", 1)
    assert not res.ok and res.session == "ses_err" and "rate limited" in res.error
    parsed = progress.parse_turn(err_stream, backend="opencode")
    assert parsed["done"] and parsed["error"] == "rate limited"

    fallback = be.parse("", "Error: Session not found\n", 1)
    assert not fallback.ok and "Session not found" in fallback.error


def test_opencode_model_effort_and_cli_discovery(monkeypatch):
    be = OpenCodeBackend()
    be.check_model("anthropic/claude-sonnet-4-5")
    be.check_model("openrouter/anthropic/claude-sonnet-4-5#high")
    with pytest.raises(ValueError, match="<provider>/<model>"):
        be.check_model("claude-sonnet")
    be.check_effort("openai/gpt-5#high", "high")
    with pytest.raises(ValueError, match="already sets variant"):
        be.check_effort("openai/gpt-5#high", "low")

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 0, stdout="anthropic/claude-sonnet-4-5\nopenai/gpt-5\nheader line\n", stderr=""))
    be._models = None
    assert be.models() == ["anthropic/claude-sonnet-4-5", "openai/gpt-5"]
    assert "opencode auth login" in be.hint("401 Unauthorized")
    assert "opencode models" in be.hint("Provider not found")
