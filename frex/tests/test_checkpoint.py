"""Tests for checkpoint/resume (4e)."""
from __future__ import annotations

import json

import pytest

from frex.dispatcher.providers.base import Completion, ToolCall, Usage
from frex.dispatcher.runtime.agent_loop import AgentBudget, AgentContext, AgentLoop
from frex.dispatcher.runtime.checkpoint import AgentCheckpoint, CheckpointError
from frex.dispatcher.runtime.engagement import EngagementBudget, EngagementLedger
from frex.dispatcher.runtime.tools import ToolResult


class ScriptedProvider:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def complete(self, model, messages, *, tools=None, **kwargs):
        self.calls.append([dict(m) for m in messages])
        return self.script.pop(0)

    def healthcheck(self, model):
        return True


class Executor:
    def __init__(self):
        self.calls = 0

    def run(self, name, arguments):
        self.calls += 1
        if name == "submit_result":
            return ToolResult(ok=True, output={"result": {"summary": "done"}}, terminal=True)
        return ToolResult(ok=True, output={"ok": True})


def _tool(name, call_id="t1"):
    return Completion(
        text="",
        tool_calls=[ToolCall(id=call_id, name=name, arguments=json.dumps({"url": "http://lab.test/"}))],
        usage=Usage(tokens_in=10, tokens_out=5),
    )


def _final():
    return Completion(
        text="",
        tool_calls=[ToolCall(id="t9", name="submit_result", arguments=json.dumps({"summary": "done"}))],
        usage=Usage(tokens_in=10, tokens_out=5),
    )


def _ctx(provider, executor, max_steps=10, **kwargs):
    events = []
    ctx = AgentContext(
        provider=provider,
        model="m",
        executor=executor,
        budget=AgentBudget(max_steps=max_steps),
        on_event=lambda k, d: events.append((k, d)),
        cost_estimator=lambda ti, to: 0.01,
        **kwargs,
    )
    return ctx, events


# ---------------------------------------------------------- checkpoint file


def test_checkpoint_round_trip(tmp_path):
    cp = AgentCheckpoint(
        messages=[{"role": "user", "content": "hi"}],
        step=3,
        tokens_in=100,
        tokens_out=50,
        cost_usd=0.25,
        tool_calls=2,
    )
    path = tmp_path / "cp.json"
    cp.save(path)
    loaded = AgentCheckpoint.load(path)
    assert loaded.step == 3
    assert loaded.tokens_in == 100
    assert loaded.tool_calls == 2
    assert loaded.messages[0]["content"] == "hi"


def test_checkpoint_missing_file_is_clean_error(tmp_path):
    with pytest.raises(CheckpointError):
        AgentCheckpoint.load(tmp_path / "nope.json")


def test_checkpoint_corrupt_json_is_clean_error(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    with pytest.raises(CheckpointError):
        AgentCheckpoint.load(path)


def test_checkpoint_bad_version_rejected(tmp_path):
    path = tmp_path / "old.json"
    path.write_text(json.dumps({"version": 99, "messages": []}))
    with pytest.raises(CheckpointError):
        AgentCheckpoint.load(path)


# ---------------------------------------------------------- loop behaviour


def test_loop_writes_checkpoint_after_steps(tmp_path):
    provider = ScriptedProvider([_tool("http_probe"), _final()])
    path = tmp_path / "loop.json"
    ctx, _ = _ctx(provider, Executor(), checkpoint_path=path)
    outcome = AgentLoop(ctx).run("go")
    assert outcome.status == "completed"
    cp = AgentCheckpoint.load(path)
    assert cp.step >= 2
    assert cp.tool_calls == 2
    # System + task prompt + assistant/tool messages are all present.
    assert any(m.get("role") == "tool" for m in cp.messages)


def test_resume_continues_without_duplicate_prompts(tmp_path):
    path = tmp_path / "loop.json"
    provider1 = ScriptedProvider([_tool("http_probe")])
    ctx1, _ = _ctx(provider1, Executor(), max_steps=1, checkpoint_path=path, system_prompt="SYSTEM")
    outcome1 = AgentLoop(ctx1).run("go")
    assert outcome1.status == "budget_exhausted"
    cp = AgentCheckpoint.load(path)
    assert cp.step == 1  # stopped after the only step

    provider2 = ScriptedProvider([_final()])
    ctx2, events = _ctx(
        provider2,
        Executor(),
        checkpoint_path=path,
        system_prompt="SYSTEM",
        resume=cp,
    )
    outcome2 = AgentLoop(ctx2).run("go")
    assert outcome2.status == "completed"
    assert [e for e in events if e[0] == "task.resumed"]

    sent = provider2.calls[0]
    system_msgs = [m for m in sent if m["role"] == "system"]
    user_task = [m for m in sent if m["role"] == "user" and m["content"] == "go"]
    assert len(system_msgs) == 1
    assert len(user_task) == 1
    # Usage counters continued, not reset.
    assert outcome2.tokens_in == 20  # 10 before resume + 10 after
    assert outcome2.tool_calls >= 2


def test_resume_restores_engagement_counters(tmp_path):
    path = tmp_path / "loop.json"
    ledger1 = EngagementLedger(EngagementBudget(max_total_tool_calls=10))
    provider1 = ScriptedProvider([_tool("http_probe")])
    ctx1, _ = _ctx(provider1, Executor(), max_steps=1, checkpoint_path=path, engagement=ledger1)
    AgentLoop(ctx1).run("go")
    ledger2 = EngagementLedger(EngagementBudget(max_total_tool_calls=10))
    provider2 = ScriptedProvider([_final()])
    ctx2, _ = _ctx(
        provider2,
        Executor(),
        engagement=ledger2,
        resume=AgentCheckpoint.load(path),
    )
    AgentLoop(ctx2).run("go")
    # One call from the first run + probe? No: first run recorded 1;
    # resumed run records the submit_result.
    assert ledger2.snapshot()["tool_calls"] == 2


def test_checkpoint_failure_does_not_abort(tmp_path):
    # A directory as checkpoint path makes the write fail.
    provider = ScriptedProvider([_final()])
    ctx, events = _ctx(provider, Executor(), checkpoint_path=tmp_path)
    outcome = AgentLoop(ctx).run("go")
    assert outcome.status == "completed"
    assert any(k == "checkpoint.failed" for k, _ in events)
