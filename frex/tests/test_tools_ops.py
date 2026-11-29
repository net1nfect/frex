"""Tests for liveness_check / service_check and spec completeness."""
from __future__ import annotations

import json
from types import SimpleNamespace

from frex.dispatcher.runtime.scope import Scope
from frex.dispatcher.runtime.tools import TOOLS_SPEC, ToolExecutor


class FakeContainers:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.executed = []

    def build_exec_process(self, container_name, env, command, timeout_seconds=None):
        result = self.results.pop(0) if self.results else (0, "", "")

        class P:
            def start(self):
                pass

            def communicate(self, timeout=None):
                return SimpleNamespace(
                    returncode=result[0],
                    stdout=result[1],
                    stderr=result[2],
                    timed_out=False,
                    cancelled=False,
                    cancel_reason=None,
                )

        self.executed.append(command)
        return P()


def _run(containers, name, args, **kwargs):
    executor = ToolExecutor(containers, "ctr", **kwargs)
    return executor.run(name, json.dumps(args))


def test_spec_lists_every_handler_backed_tool():
    names = {tool["name"] for tool in TOOLS_SPEC}
    # Regression: run_skill and browser_session had handlers but were
    # missing from the spec, so the model could never call them.
    assert "run_skill" in names
    assert "browser_session" in names
    assert "liveness_check" in names
    assert "service_check" in names


def test_liveness_check_alive():
    containers = FakeContainers([(0, "200 0.0123 https://lab.test/login", "")])
    result = _run(containers, "liveness_check", {"url": "http://lab.test/"})
    assert result.ok is True
    assert result.output["status_code"] == "200"
    assert result.output["alive"] is True
    assert result.output["redirect"] == "https://lab.test/login"
    assert result.output["time_seconds"] == 0.0123


def test_liveness_check_dead_host():
    containers = FakeContainers([(28, "000 10.0000 ", "curl: (28) timeout")])
    result = _run(containers, "liveness_check", {"url": "http://dead.test/"})
    assert result.ok is False
    assert result.output["alive"] is False
    assert "timeout" in result.output["error"]


def test_liveness_check_rejects_non_http():
    result = _run(FakeContainers(), "liveness_check", {"url": "ftp://lab.test/"})
    assert result.output["error"] == "invalid_arguments"


def test_liveness_check_scope():
    executor = ToolExecutor(
        FakeContainers(),
        "ctr",
        scope_checker=Scope(domains=["lab.test"]).checker(),
    )
    result = executor.run("liveness_check", json.dumps({"url": "http://evil.test/"}))
    assert result.output["error"] == "scope"


def test_service_check_reachable():
    containers = FakeContainers([(0, "Ncat: Connected to 10.0.0.5:22.", "")])
    result = _run(containers, "service_check", {"target": "10.0.0.5", "port": 22})
    assert result.ok is True
    assert result.output["reachable"] is True


def test_service_check_unreachable():
    containers = FakeContainers([(1, "", "Ncat: Connection refused.")])
    result = _run(containers, "service_check", {"target": "10.0.0.5", "port": 8443})
    assert result.ok is True
    assert result.output["reachable"] is False


def test_service_check_missing_ncat_is_unavailable():
    containers = FakeContainers([(127, "", "ncat: not found")])
    result = _run(containers, "service_check", {"target": "10.0.0.5", "port": 22})
    assert result.output["error"] == "unavailable"


def test_service_check_validates_port_and_scope():
    bad = _run(FakeContainers(), "service_check", {"target": "10.0.0.5", "port": 0})
    assert bad.output["error"] == "invalid_arguments"

    executor = ToolExecutor(
        FakeContainers(),
        "ctr",
        scope_checker=Scope(domains=["lab.test"]).checker(),
    )
    result = executor.run("service_check", json.dumps({"target": "evil.test", "port": 22}))
    assert result.output["error"] == "scope"


def test_tool_tiers_cover_the_new_tools():
    from frex.dispatcher.runtime.permissions import DEFAULT_TOOL_TIERS

    assert DEFAULT_TOOL_TIERS["liveness_check"] == 0
    assert DEFAULT_TOOL_TIERS["service_check"] == 2
