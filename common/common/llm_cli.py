"""Subscription LLM backends: `claude -p` (Claude Code) and `codex exec` (Codex CLI).

OpenRouter bills per token; these run on a Claude or ChatGPT subscription the user
is already signed in to on this machine. Pick one with LLM_PROVIDER:

    LLM_PROVIDER=openrouter   # default: the OpenAI-compatible HTTP API
    LLM_PROVIDER=claude       # claude -p   (model: CLAUDE_CLI_MODEL, default sonnet)
    LLM_PROVIDER=codex        # codex exec  (model: CODEX_CLI_MODEL, default: the CLI's)

Every caller speaks OpenAI chat completions (messages, tools, JSON mode), so this
module does the translation in one place: the conversation is rendered into one
prompt, one CLI run answers it, and the reply is parsed back into an OpenAI-shaped
assistant message, tool calls included. The CLIs cannot call our tools (the
browser MCP, the docx editor), so tool use is a text protocol: the model answers
with a JSON object naming the calls, the caller runs them and sends the results
back on the next turn, exactly as with native tool calling. Each turn is a fresh,
stateless run; nothing is kept in a CLI session.

The CLI runs in an empty temp directory with user settings off, so the user's own
CLAUDE.md / AGENTS.md, hooks and plugins never reach the prompt, and with every
built-in tool disabled (claude) or a read-only sandbox (codex): the model only
answers, it never touches files.

OpenRouter-style model ids ("anthropic/claude-haiku-4-5") mean nothing to the CLIs,
so a requested model containing "/" is replaced by the provider's default; a bare
alias ("haiku", "gpt-5-codex") is passed through.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import uuid
from typing import Any

PROVIDERS = ("openrouter", "claude", "codex")
CLI_PROVIDERS = ("claude", "codex")

# A tailoring turn on a long resume, or a browser page, can take minutes.
CLI_TIMEOUT_S = float(os.getenv("LLM_CLI_TIMEOUT", "600"))


class LLMCLIError(RuntimeError):
    """The CLI failed: not installed, not signed in, usage limit, timeout, bad exit."""


def provider() -> str:
    p = (os.getenv("LLM_PROVIDER") or "openrouter").strip().lower()
    if p not in PROVIDERS:
        raise ValueError(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}; got {p!r}")
    return p


def is_cli(p: str | None = None) -> bool:
    return (p or provider()) in CLI_PROVIDERS


def cli_model(p: str, requested: str | None) -> str | None:
    if requested and "/" not in requested:
        return requested
    if p == "claude":
        # sonnet, not the CLI's own default (the largest model): every tailoring and
        # every browser step is one call, and they all count against the plan's limits
        return os.getenv("CLAUDE_CLI_MODEL") or "sonnet"
    return os.getenv("CODEX_CLI_MODEL") or None


# ---------------------------------------------------------------- rendering


def _text(content: Any) -> str:
    """Message content as text; OpenAI allows a list of typed parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p.get("text", "") if isinstance(p, dict) else str(p) for p in content
        )
    return str(content)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


_PROTOCOL = """\
# How to use tools

You cannot run tools yourself. To use them, reply with ONE JSON object and nothing
else (no prose, no code fences):

{"content": "<optional short note>", "tool_calls": [{"name": "<tool name>", "arguments": {<arguments matching the tool's parameters>}}]}

You may request several calls at once; they run in order and their results come
back in the next message. When you are finished and need no more tools, reply with

{"content": "<your final answer>", "tool_calls": []}

If the task asks for a JSON answer, put that JSON object (not a string) in "content".

# Tools
"""


def render(messages: list, tools: list | None = None, json_mode: bool = False) -> tuple[str, str]:
    """(system prompt, conversation prompt) for one CLI run."""
    system = "\n\n".join(_text(_get(m, "content")) for m in messages if _get(m, "role") == "system")
    if tools:
        catalog = "\n\n".join(
            f"## {_get(t, 'function')['name']}\n"
            f"{_get(t, 'function').get('description') or ''}\n"
            f"parameters: {json.dumps(_get(t, 'function').get('parameters') or {})}"
            for t in tools
        )
        system = f"{system}\n\n{_PROTOCOL}\n{catalog}".strip()
    elif json_mode:
        system = f"{system}\n\nReply with a single JSON object and nothing else.".strip()

    turns = []
    for m in messages:
        role = _get(m, "role")
        if role == "system":
            continue
        if role == "tool":
            turns.append(f"[tool result {_get(m, 'tool_call_id')}]\n{_text(_get(m, 'content'))}")
        elif role == "assistant":
            calls = [
                {"id": _get(tc, "id"), "name": _get(_get(tc, "function"), "name"),
                 "arguments": _args(_get(_get(tc, "function"), "arguments"))}
                for tc in (_get(m, "tool_calls") or [])
            ]
            body = _text(_get(m, "content"))
            if calls:
                body = json.dumps({"content": body, "tool_calls": calls})
            turns.append(f"[assistant]\n{body}")
        else:
            turns.append(f"[user]\n{_text(_get(m, 'content'))}")
    ask = (
        "Reply now as the assistant, with the JSON object described above."
        if tools
        else "Reply now as the assistant."
    )
    return system, "\n\n".join(turns) + f"\n\n{ask}"


def _args(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return raw
    return raw or {}


# ---------------------------------------------------------------- parsing

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def _json_object(text: str) -> dict | None:
    """The first JSON object in the reply: models wrap it in fences or a sentence."""
    s = _FENCE.sub("", text.strip())
    try:
        v = json.loads(s)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        pass
    start = s.find("{")
    while start != -1:
        try:
            v, _ = json.JSONDecoder().raw_decode(s[start:])
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
        start = s.find("{", start + 1)
    return None


def parse_reply(text: str, tools: list | None) -> dict:
    """An OpenAI assistant message from the CLI's reply text."""
    if not tools:
        return {"role": "assistant", "content": text.strip()}
    obj = _json_object(text)
    if obj is None or not ({"content", "tool_calls"} & obj.keys()):
        # not the protocol: plain prose (or the caller's own JSON) is a final answer
        return {"role": "assistant", "content": text.strip()}
    content = obj.get("content")
    if content is not None and not isinstance(content, str):
        content = json.dumps(content)
    calls = []
    for c in obj.get("tool_calls") or []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        args = c.get("arguments")
        calls.append({
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "type": "function",
            "function": {"name": c["name"],
                         "arguments": args if isinstance(args, str) else json.dumps(args or {})},
        })
    msg: dict = {"role": "assistant", "content": content or None}
    if calls:
        msg["tool_calls"] = calls
    return msg


# ---------------------------------------------------------------- running


def _command(p: str, system: str, model: str | None, out_file: str) -> list[str]:
    if p == "claude":
        cmd = ["claude", "-p", "--output-format", "json", "--tools", "",
               "--strict-mcp-config", "--setting-sources", "",
               "--no-session-persistence", "--system-prompt", system]
        return cmd + (["--model", model] if model else [])
    cmd = ["codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only",
           "--color", "never", "--output-last-message", out_file]
    return cmd + (["--model", model] if model else []) + ["-"]


async def run_cli(p: str, system: str, prompt: str, model: str | None,
                  timeout: float = CLI_TIMEOUT_S) -> tuple[str, dict]:
    """(reply text, usage) from one CLI run."""
    with tempfile.TemporaryDirectory(prefix=f"autoapply-{p}-") as cwd:
        out_file = os.path.join(cwd, "last_message.txt")
        # codex has no system-prompt flag: the instructions lead the prompt instead
        stdin = prompt if p == "claude" else f"{system}\n\n---\n\n{prompt}"
        try:
            proc = await asyncio.create_subprocess_exec(
                *_command(p, system, model, out_file), cwd=cwd,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            hint = ("npm i -g @anthropic-ai/claude-code, then `claude` to sign in" if p == "claude"
                    else "npm i -g @openai/codex, then `codex login`")
            raise LLMCLIError(f"LLM_PROVIDER={p} but the `{p}` CLI is not installed ({hint})")
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise LLMCLIError(f"{p} CLI timed out after {timeout:.0f}s")
        out_s, err_s = out.decode(errors="replace"), err.decode(errors="replace")
        if p == "claude":
            try:
                res = json.loads(out_s)
            except json.JSONDecodeError:
                raise LLMCLIError(f"claude exited {proc.returncode}: {(err_s or out_s).strip()[:500]}")
            if res.get("is_error") or proc.returncode:
                raise LLMCLIError(f"claude: {str(res.get('result') or err_s).strip()[:500]}")
            u = res.get("usage") or {}
            prompt_toks = sum(u.get(k) or 0 for k in
                              ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            return res.get("result") or "", {"prompt_tokens": prompt_toks,
                                             "completion_tokens": u.get("output_tokens") or 0}
        if proc.returncode:
            raise LLMCLIError(f"codex exited {proc.returncode}: {(err_s or out_s).strip()[-500:]}")
        try:
            with open(out_file, encoding="utf-8") as f:
                return f.read(), {}
        except FileNotFoundError:
            return out_s, {}


async def chat(messages: list, tools: list | None = None, model: str | None = None,
               json_mode: bool = False, p: str | None = None) -> dict:
    """One turn, as an OpenAI chat.completions response dict."""
    p = p or provider()
    system, prompt = render(messages, tools, json_mode)
    resolved = cli_model(p, model)
    text, usage = await run_cli(p, system, prompt, resolved)
    msg = parse_reply(text, tools)
    pt, ct = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
    return {
        "id": f"cli-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": resolved or p,
        "choices": [{"index": 0, "message": msg,
                     "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
        # the subscription is not billed per call: cost 0 keeps the per-run cost
        # guards (sized for OpenRouter spend) from tripping on token counts
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct, "cost": 0.0},
    }


# ---------------------------------------------------------------- OpenAI-SDK shim


class _Completions:
    def __init__(self, p: str, sync: bool):
        self._p, self._sync = p, sync

    def create(self, *, messages, model=None, tools=None, response_format=None, **_ignored):
        # temperature, max_tokens, tool_choice, extra_body: the CLIs take none of them
        json_mode = bool(response_format) and _get(response_format, "type") in ("json_object", "json_schema")
        coro = self._create(messages, model, tools, json_mode)
        return asyncio.run(coro) if self._sync else coro

    async def _create(self, messages, model, tools, json_mode):
        from openai.types.chat import ChatCompletion  # the callers already depend on openai

        return ChatCompletion.model_validate(await chat(messages, tools, model, json_mode, self._p))


class Client:
    """Stands in for `openai.AsyncOpenAI` / `openai.OpenAI` where the code only calls
    `client.chat.completions.create(...)`; returns real ChatCompletion objects, so
    `tool_call.model_dump()` and `.usage` work as they do against the HTTP API."""

    def __init__(self, p: str | None = None, sync: bool = False):
        self.provider = p or provider()
        self.base_url = f"cli:{self.provider}"
        self.chat = type("Chat", (), {})()
        self.chat.completions = _Completions(self.provider, sync)
