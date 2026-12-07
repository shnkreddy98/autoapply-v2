"""common.llm_cli: OpenAI-shaped chat turns run through `claude -p` / `codex exec`.
No DB, no network: fake CLIs on PATH (common.testcli) stand in for the real ones."""

import asyncio
import json

import pytest

from common import llm_cli, testcli

TOOLS = [{
    "type": "function",
    "function": {
        "name": "replace",
        "description": "Replace text in the resume",
        "parameters": {"type": "object", "properties": {"search_text": {"type": "string"}}},
    },
}]


def _chat(*args, **kw):
    return asyncio.run(llm_cli.chat(*args, **kw))


def test_provider_defaults_to_openrouter_and_rejects_typos(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert llm_cli.provider() == "openrouter" and not llm_cli.is_cli()
    monkeypatch.setenv("LLM_PROVIDER", " Claude ")
    assert llm_cli.provider() == "claude" and llm_cli.is_cli()
    monkeypatch.setenv("LLM_PROVIDER", "chatgpt")
    with pytest.raises(ValueError, match="openrouter, claude, codex"):
        llm_cli.provider()


def test_openrouter_model_ids_fall_back_to_the_clis_default(monkeypatch):
    monkeypatch.delenv("CLAUDE_CLI_MODEL", raising=False)
    monkeypatch.delenv("CODEX_CLI_MODEL", raising=False)
    assert llm_cli.cli_model("claude", "anthropic/claude-haiku-4-5") == "sonnet"
    assert llm_cli.cli_model("claude", "haiku") == "haiku"
    assert llm_cli.cli_model("codex", "google/gemini-3-flash-preview") is None
    monkeypatch.setenv("CODEX_CLI_MODEL", "gpt-5-codex")
    assert llm_cli.cli_model("codex", None) == "gpt-5-codex"


def test_render_carries_tools_and_the_whole_tool_exchange():
    messages = [
        {"role": "system", "content": "You tailor resumes."},
        {"role": "user", "content": "Tailor it."},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "replace", "arguments": '{"search_text": "old"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "Successfully replaced"},
    ]
    system, prompt = llm_cli.render(messages, TOOLS)
    assert system.startswith("You tailor resumes.")
    assert "## replace" in system and '"search_text"' in system
    assert '"tool_calls": [{"id": "c1", "name": "replace", "arguments": {"search_text": "old"}}]' in prompt
    assert "[tool result c1]\nSuccessfully replaced" in prompt
    assert prompt.index("[user]") < prompt.index("[assistant]") < prompt.index("[tool result c1]")


@pytest.mark.parametrize("reply", [
    '{"content": "editing", "tool_calls": [{"name": "replace", "arguments": {"search_text": "x"}}]}',
    'Sure:\n```json\n{"tool_calls": [{"name": "replace", "arguments": {"search_text": "x"}}]}\n```',
])
def test_a_protocol_reply_becomes_openai_tool_calls(reply):
    msg = llm_cli.parse_reply(reply, TOOLS)
    (call,) = msg["tool_calls"]
    assert call["type"] == "function" and call["id"].startswith("call_")
    assert call["function"]["name"] == "replace"
    assert json.loads(call["function"]["arguments"]) == {"search_text": "x"}


def test_a_final_reply_is_content_and_a_json_answer_stays_json():
    assert llm_cli.parse_reply('{"content": "done", "tool_calls": []}', TOOLS) == {
        "role": "assistant", "content": "done"}
    # a structured answer in "content" comes back as the JSON text the caller parses
    msg = llm_cli.parse_reply('{"content": {"score": 80}, "tool_calls": []}', TOOLS)
    assert json.loads(msg["content"]) == {"score": 80}
    # prose that ignores the protocol is still an answer, not a crash
    assert llm_cli.parse_reply("All done.", TOOLS)["content"] == "All done."
    assert llm_cli.parse_reply('  {"a": 1} ', None)["content"] == '{"a": 1}'


def test_claude_runs_headless_isolated_and_toolless(tmp_path, monkeypatch):
    calls = testcli.install(tmp_path, monkeypatch, "claude", [
        '{"tool_calls": [{"name": "replace", "arguments": {"search_text": "x"}}]}'])
    monkeypatch.delenv("CLAUDE_CLI_MODEL", raising=False)
    resp = _chat([{"role": "system", "content": "SYS"}, {"role": "user", "content": "go"}],
                 TOOLS, "anthropic/claude-haiku-4-5", p="claude")

    (run,) = calls()
    argv = run["argv"]
    assert argv[:3] == ["-p", "--output-format", "json"]
    # no built-in tools, no MCP servers, no user settings (hooks, plugins, CLAUDE.md)
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv and argv[argv.index("--setting-sources") + 1] == ""
    assert argv[argv.index("--system-prompt") + 1].startswith("SYS")
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert run["cwd_files"] == [] and "autoapply-claude-" in run["cwd"]
    assert run["stdin"].startswith("[user]\ngo")

    msg = resp["choices"][0]["message"]
    assert resp["choices"][0]["finish_reason"] == "tool_calls"
    assert msg["tool_calls"][0]["function"]["name"] == "replace"
    # the subscription is not billed per call; tokens are still counted
    assert resp["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15, "cost": 0.0}


def test_codex_reads_the_last_message_not_stdout(tmp_path, monkeypatch):
    calls = testcli.install(tmp_path, monkeypatch, "codex", ["the answer"])
    monkeypatch.setenv("CODEX_CLI_MODEL", "gpt-5-codex")
    resp = _chat([{"role": "system", "content": "SYS"}, {"role": "user", "content": "q"}], p="codex")

    assert resp["choices"][0]["message"] == {"role": "assistant", "content": "the answer"}
    (run,) = calls()
    argv = run["argv"]
    assert argv[0] == "exec" and argv[-1] == "-"
    assert argv[argv.index("--sandbox") + 1] == "read-only" and "--skip-git-repo-check" in argv
    assert argv[argv.index("--model") + 1] == "gpt-5-codex"
    # no system-prompt flag on codex: the instructions lead the prompt
    assert run["stdin"].startswith("SYS\n\n---\n\n[user]\nq")


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_a_cli_failure_is_an_llm_cli_error(tmp_path, monkeypatch, name):
    testcli.install(tmp_path, monkeypatch, name, [{"error": "You've hit your usage limit"}])
    with pytest.raises(llm_cli.LLMCLIError, match="usage limit"):
        _chat([{"role": "user", "content": "q"}], p=name)


def test_a_missing_cli_says_how_to_install_it(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(llm_cli.LLMCLIError, match="codex login"):
        _chat([{"role": "user", "content": "q"}], p="codex")
