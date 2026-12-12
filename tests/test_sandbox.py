"""Docker sandbox: the agent's commands cannot reach the host. Skipped when Docker is not available."""
import json
import os
from pathlib import Path

import pytest

from harness.agent import Agent
from harness.metrics import Metrics
from harness.sandbox import DockerSandbox, docker_available
from harness.tools.base import ToolError
from harness.tools.builtin import Workspace, builtin_tools

from conftest import FakeLLM, call

pytestmark = pytest.mark.skipif(not docker_available(), reason="Docker is not available")


@pytest.fixture
def box(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("hello", encoding="utf-8")
    b = DockerSandbox(work)
    yield work, b
    b.close()


def tools_for(work, b):
    return {t.name: t.handler for t in builtin_tools(Workspace(work, sandbox=b))}


def test_commands_run_in_the_container_not_on_the_host(box, tmp_path):
    work, b = box
    secret = tmp_path / "host_secret.txt"  # next to the workspace on the host
    secret.write_text("TOP-SECRET", encoding="utf-8")
    T = tools_for(work, b)
    out = T["bash"](command="pwd; id -u; cat a.txt; echo made > new.txt")
    assert "/workspace" in out and "1000" in out and "hello" in out
    assert (work / "new.txt").read_text().strip() == "made"          # writes land in the mounted workspace
    leak = T["bash"](command=f"cat ../host_secret.txt; ls /; cat '{secret}' 2>&1; echo $HOME")
    assert "TOP-SECRET" not in leak                                   # nothing outside the workspace is mounted
    assert "Read-only file system" in T["bash"](command="touch /usr/x 2>&1; true")
    assert "CapEff:\t0000000000000000" in T["bash"](command="grep CapEff /proc/self/status")
    net = T["run_python"](code="import socket\ntry:\n    socket.create_connection(('1.1.1.1', 53), 3)\n    print('NET-OK')\n"
                               "except OSError as e:\n    print('NO-NET', e)")
    assert "NO-NET" in net and "NET-OK" not in net
    with pytest.raises(ToolError, match="Network access is disabled"):
        T["http_get"](url="https://example.com")


def test_file_tools_stay_confined_even_through_container_symlinks(box):
    work, b = box
    T = tools_for(work, b)
    T["bash"](command="ln -s / root_link; ln -s /etc/passwd pw")
    for path in ("root_link/etc/hostname", "pw", "/workspace/../etc/passwd"):
        with pytest.raises(ToolError):
            T["read_file"](path=path)
    assert "hello" in T["read_file"](path="/workspace/a.txt")      # container paths map to the workspace


def test_timeout_and_git_run_in_the_container(box):
    work, b = box
    T = tools_for(work, b)
    out = T["bash"](command="sleep 30", timeout=2)
    assert "timed out" in out
    T["bash"](command="git init -q && git add -A && git commit -qm init")
    # a hook planted by the agent runs inside the container, never on the host
    hook = work / ".git" / "hooks" / "pre-commit"
    hook.write_bytes(b"#!/bin/sh\nuname -s > hook_ran_on.txt\n")
    T["bash"](command="chmod +x .git/hooks/pre-commit")
    (work / "a.txt").write_text("changed", encoding="utf-8")
    T["git_commit"](message="second")
    assert (work / "hook_ran_on.txt").read_text().strip() == "Linux"


def test_agent_uses_the_sandbox_and_removes_it(settings, tmp_path):
    settings.sandbox = "docker"
    agent = Agent(settings, llm=FakeLLM(lambda m, t, n: [call("bash", command="uname -s; pwd")] if n == 1 else "ok"),
                  metrics=Metrics(tmp_path / "run"))
    name = agent.sandbox.name
    try:
        agent.run("where am I")
        assert "/workspace" in agent.system_prompt() and "Docker sandbox" in agent.system_prompt()
        result = next(m["content"] for m in agent.messages if m["role"] == "tool")
        assert "Linux" in result and "/workspace" in result
    finally:
        agent.close()
    assert name not in os.popen("docker ps -a --format {{.Names}}").read()


def test_http_get_refuses_local_addresses(workspace):
    T = {t.name: t.handler for t in builtin_tools(Workspace(workspace))}
    for url in ("http://127.0.0.1:8765/api/runs", "http://localhost/", "http://169.254.169.254/latest/meta-data"):
        with pytest.raises(ToolError, match="not allowed"):
            T["http_get"](url=url)
