"""Fake `claude` / `codex` executables for tests of common.llm_cli and its callers.

CI has neither CLI nor a subscription, and a real call costs plan usage, so tests put
a stand-in on PATH that answers like the real one: `claude -p --output-format json`
prints a result object, `codex exec --output-last-message F` writes the reply to F.
Each run is recorded (argv, cwd, stdin) so a test can assert on what was sent.

    calls = install(tmp_path, monkeypatch, "claude", ['{"content": "hi"}'])
    ...
    assert calls()[0]["stdin"] ...

Replies are used in order; the last one repeats. A reply {"error": "..."} makes the
CLI fail the way the real one does (claude: is_error result; codex: exit 1).
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

_SCRIPT = r'''#!{python}
import json, os, sys
state_path = {state!r}
with open(state_path) as f:
    data = json.load(f)
stdin = sys.stdin.read()
data["calls"].append({{"argv": sys.argv[1:], "cwd": os.getcwd(), "cwd_files": sorted(os.listdir(".")),
                      "stdin": stdin}})
reply = data["replies"][min(len(data["calls"]), len(data["replies"])) - 1]
with open(state_path, "w") as f:
    json.dump(data, f)
name = os.path.basename(sys.argv[0])
err = reply.get("error") if isinstance(reply, dict) else None
if name == "claude":
    print(json.dumps({{"type": "result", "is_error": bool(err), "result": err or reply,
                      "usage": {{"input_tokens": 7, "cache_read_input_tokens": 3, "output_tokens": 5}}}}))
    sys.exit(1 if err else 0)
if err:
    print(err, file=sys.stderr)
    sys.exit(1)
out = sys.argv[sys.argv.index("--output-last-message") + 1]
with open(out, "w") as f:
    f.write(reply)
print("[codex] progress noise that is not the answer")
'''


def install(tmp_path: Path, monkeypatch, name: str, replies: list):
    """Put a fake `name` CLI first on PATH; returns calls() -> the recorded runs."""
    bindir = tmp_path / f"fake-{name}-bin"
    bindir.mkdir(exist_ok=True)
    state = tmp_path / f"fake-{name}.json"
    state.write_text(json.dumps({"replies": replies, "calls": []}))
    exe = bindir / name
    exe.write_text(_SCRIPT.format(python=sys.executable, state=str(state)))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return lambda: json.loads(state.read_text())["calls"]
