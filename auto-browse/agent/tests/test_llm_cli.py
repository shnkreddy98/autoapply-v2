"""LLM_PROVIDER=claude / codex across auto-browse: the browser agent, the det
resolver, resume parsing and the ai-assist subprocesses all reach the subscription
CLI through common.llm_cli. Fake CLIs on PATH (common.testcli); no network, no DB."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from mcp.types import TextContent

from agent import det_apply, loop
from cli import main as cli
from cli import onboard
from common import llm_cli, testcli


class OneToolSession:
    """MCP session with a single browser tool."""

    def __init__(self):
        self.calls = []

    async def list_tools(self):
        return SimpleNamespace(tools=[SimpleNamespace(
            name="browser_click", description="Click an element",
            inputSchema={"type": "object", "properties": {"ref": {"type": "string"}}})])

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        return SimpleNamespace(content=[TextContent(type="text", text="clicked Submit")])


@pytest.mark.parametrize("name", ["claude", "codex"])
async def test_the_browser_agent_runs_on_a_subscription_cli(tmp_path, monkeypatch, name):
    monkeypatch.setenv("LLM_PROVIDER", name)
    calls = testcli.install(tmp_path, monkeypatch, name, [
        json.dumps({"content": "SAW: a Submit button", "tool_calls": [
            {"name": "browser_click", "arguments": {"ref": "e7"}}]}),
        "Submitted. SUBMITTED: yes",
    ])
    client = loop.create_openrouter_client()
    assert isinstance(client, llm_cli.Client)  # no OPENROUTER_API_KEY needed
    session = OneToolSession()
    usage = loop._new_usage()

    result = await loop.agent_loop(
        "google/gemini-3-flash-preview", "task",
        [{"role": "system", "content": "SYSTEM"}, {"role": "user", "content": "Apply: http://x"}],
        session, client, usage, trace=None,
    )

    assert result == "Submitted. SUBMITTED: yes"
    assert session.calls == [("browser_click", {"ref": "e7"})]
    first, second = calls()
    assert "browser_click" in json.dumps(first)  # the tool catalog reached the model
    assert "clicked Submit" in second["stdin"]  # and so did the tool's result
    # tokens are counted, but the subscription is not billed: the cost guard stays quiet
    assert usage["total_tokens"] > 0 if name == "claude" else usage["total_tokens"] == 0
    assert usage["cost"] == 0


async def test_the_det_resolver_answers_on_the_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "codex")
    calls = testcli.install(tmp_path, monkeypatch, "codex", ['{"q1": "Yes"}'])
    complete = det_apply.openrouter_complete("google/gemini-3-flash-preview")
    assert await complete([{"role": "user", "content": "Authorized to work?"}]) == '{"q1": "Yes"}'
    assert "Authorized to work?" in calls()[0]["stdin"]


def test_resume_parsing_runs_on_the_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    parsed = {"contact": {"full_name": "Jane Doe", "email": "j@ex.dev"}, "summary": "Engineer",
              "work_experiences": [], "education": [], "skill_groups": []}
    testcli.install(tmp_path, monkeypatch, "claude", ["```json\n" + json.dumps(parsed) + "\n```"])
    out = onboard.parse_resume_llm("Jane Doe\nEngineer")
    assert out.contact.full_name == "Jane Doe" and out.summary == "Engineer"


def test_a_cli_failure_during_parsing_is_a_clean_error(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    testcli.install(tmp_path, monkeypatch, "claude", [{"error": "Not logged in · Please run /login"}])
    with pytest.raises(SystemExit, match="Not logged in"):
        onboard.parse_resume_llm("Jane Doe")


def test_llm_flag_reaches_the_ai_assist_subprocesses(monkeypatch):
    """tailor / ask / cover run ai-assist as a subprocess; the provider has to travel
    in its environment, while this package's OpenRouter creds still must not."""
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "auto-browse-key")
    seen = {}
    monkeypatch.setattr(cli, "cmd_jobs_list", lambda args: seen.setdefault("provider", llm_cli.provider()) and 0)
    monkeypatch.setattr("sys.argv", ["autoapply", "--llm", "codex", "jobs", "list"])
    with pytest.raises(SystemExit) as done:
        cli.main()
    assert done.value.code == 0 and seen["provider"] == "codex"

    # after the command name works too, including on nested commands
    for argv, want in ((["tailor", "--llm", "codex", "--label", "swe", "--retry-failed"], "codex"),
                       (["--llm", "claude", "jobs", "list"], "claude"),
                       (["jobs", "list", "--llm", "claude"], "claude"),
                       (["tailor"], None)):
        assert cli.build_parser().parse_args(argv).__dict__.get("llm") == want, argv

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, cwd, env: seen.update(env=env) or SimpleNamespace(returncode=0))
    cli.run_tailor_worker()
    assert seen["env"]["LLM_PROVIDER"] == "codex"
    assert "OPENROUTER_API_KEY" not in seen["env"]
