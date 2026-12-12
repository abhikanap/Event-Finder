"""The Codex CLI as an OpenAI-compatible HTTP provider on 127.0.0.1 (adapted from the Kartify repo's bridge), so
LangWatch Scenario's simulated user and judge (through litellm) can use your ChatGPT subscription.

    POST /v1/chat/completions   messages (+ response_format json_schema) (+ tools / tool_choice) -> one codex exec
    GET  /v1/models, /health

Every call goes through event_finder.llm.call_json (same binary, env, profile, effort and model fallback as the
agent), always with a strict JSON schema:
  * plain chat        -> {"content": "..."} and the content is returned as the assistant message;
  * json_schema       -> the caller's schema, returned as the message text;
  * tools (EMULATED)  -> {"tool_name": <one of the tools>, "arguments_json": "<JSON object>", "content": ""}
                         (tool_name "none" + content when the tool is optional), returned as an OpenAI `tool_calls`
                         message. That is what Scenario's JudgeAgent (`finish_test`, tool_choice="required") needs.

Only requests carrying the bridge's random local token are served. Port 8778 by default (Kartify uses 8777).

    python -m event_finder.bridge --port 8778 --token-file runs/bridge/.bridge_token
    from event_finder import bridge; base = bridge.start(); ...; bridge.stop()   # start/stop by our own pid
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from event_finder import llm

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "runs" / "bridge"
STATE = STATE_DIR / "bridge.json"
TOKEN_FILE = STATE_DIR / ".bridge_token"
PORT = int(os.environ.get("EVENT_FINDER_BRIDGE_PORT", "8778"))
CALL_TIMEOUT = int(os.environ.get("EVENT_FINDER_BRIDGE_TIMEOUT", "150"))
TEXT_SCHEMA = {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"],
               "additionalProperties": False}


# ── request translation ───────────────────────────────────────────────────────────────────────────────────────
def _content(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, list):
        c = "\n".join(p.get("text", "") for p in c if isinstance(p, dict))
    return c or ""


def messages_to_prompt(messages: list[dict]) -> str:
    """Codex takes one prompt: the chat becomes labelled sections, in order (tool calls and results included)."""
    parts = []
    for m in messages:
        role = m.get("role", "user").upper()
        body = _content(m)
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            body += f"\n[called tool {fn.get('name')} with {fn.get('arguments')}]"
        if role == "TOOL":
            role = f"TOOL RESULT ({m.get('tool_call_id', '')})"
        parts.append(f"### {role}\n{body}")
    return "\n\n".join(parts)


def tool_prompt_and_schema(tools: list[dict], tool_choice) -> tuple[str, dict, bool]:
    fns = [t["function"] for t in tools if t.get("type") == "function"]
    forced = (tool_choice.get("function") or {}).get("name") if isinstance(tool_choice, dict) else None
    required = tool_choice == "required" or forced is not None
    names = [forced] if forced else [f["name"] for f in fns]
    lines = ["\n\n### TOOLS",
             "You can call exactly one of these tools. Reply with JSON: {\"tool_name\": ..., \"arguments_json\": \"<a "
             "JSON object, as a string, matching the tool's parameters>\", \"content\": \"\"}."]
    if not required:
        lines.append("If no tool is needed, reply with tool_name \"none\", arguments_json \"{}\" and your answer in "
                     "content.")
    for f in fns:
        if f["name"] in names:
            lines.append(f"- {f['name']}: {f.get('description', '')}\n  parameters (JSON schema): "
                         f"{json.dumps(f.get('parameters', {}))}")
    schema = {"type": "object", "additionalProperties": False, "required": ["tool_name", "arguments_json", "content"],
              "properties": {"tool_name": {"type": "string", "enum": names + ([] if required else ["none"])},
                             "arguments_json": {"type": "string"}, "content": {"type": "string"}}}
    return "\n".join(lines), schema, required


def chat_reply(body: dict, call=None) -> dict:
    """One OpenAI chat.completions request -> one response dict. `call(prompt, schema, timeout)` (tests) defaults to
    llm.call_json."""
    call = call or llm.call_json
    prompt = messages_to_prompt(body.get("messages") or [])
    fmt = body.get("response_format") or {}
    tools = [t for t in (body.get("tools") or []) if t.get("type") == "function"]
    use_tools = bool(tools) and body.get("tool_choice") != "none"
    kind, schema = "text", TEXT_SCHEMA
    if use_tools:
        extra, schema, _ = tool_prompt_and_schema(tools, body.get("tool_choice", "auto"))
        prompt += extra
        kind = "tools"
    elif fmt.get("type") == "json_schema" and (fmt.get("json_schema") or {}).get("schema"):
        schema, kind = fmt["json_schema"]["schema"], "json"
    else:
        prompt += "\n\n### FORMAT\nReply as the next ASSISTANT message, inside the JSON field `content`."
        if fmt.get("type") == "json_object":
            prompt += " The content must itself be a single JSON object."
    data = call(prompt, schema, CALL_TIMEOUT)
    message: dict = {"role": "assistant", "content": data.get("content", "") if kind != "json" else json.dumps(data)}
    finish = "stop"
    if kind == "tools":
        if data.get("tool_name") not in (None, "", "none"):
            try:
                args = json.loads(data.get("arguments_json") or "{}")
            except json.JSONDecodeError:
                args = {}
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": f"call_{uuid.uuid4().hex[:20]}", "type": "function",
                "function": {"name": data["tool_name"], "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": data.get("content", "")}
    return {"id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion", "created": int(time.time()),
            "model": llm.model_name() or "codex", "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}


class Handler(BaseHTTPRequestHandler):
    token = ""

    def log_message(self, fmt, *args):
        print(f"{time.strftime('%H:%M:%S')} {self.command} {self.path} {args[1] if len(args) > 1 else ''}", flush=True)

    def _send(self, status: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorised(self) -> bool:
        sent = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return bool(self.token) and hmac.compare_digest(sent, self.token)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"status": "ok", "service": "event-finder-bridge"})
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            return self._send(200, {"object": "list", "data": [{"id": llm.model_name() or "codex", "object": "model"}]})
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        if not self._authorised():
            return self._send(401, {"error": {"message": "missing or wrong bridge token"}})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path.rstrip("/") in ("/v1/chat/completions", "/chat/completions"):
                return self._send(200, chat_reply(body))
            self._send(404, {"error": {"message": f"unknown path {self.path}"}})
        except Exception as e:
            self._send(500, {"error": {"message": f"{type(e).__name__}: {str(e)[:500]}"}})


# ── lifecycle: start / stop exactly the process we started ────────────────────────────────────────────────────
def token() -> str:
    """A random local value in a mode-600 file (NOT a credential): the bridge's request token."""
    if not TOKEN_FILE.exists():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def base_url(port: int = PORT) -> str:
    return f"http://127.0.0.1:{port}/v1"


def _busy(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ours(pid: int) -> bool:
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    except OSError:
        return False
    return "event_finder.bridge" in cmd


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def start(port: int = PORT, timeout: float = 60) -> tuple[str, bool]:
    """Start the bridge unless ours is already running. Returns (base_url, started_now)."""
    token()
    old = _load()
    if old.get("pid") and old.get("port") == port and _ours(old["pid"]) and _busy(port):
        return base_url(port), False
    if _busy(port):
        raise RuntimeError(f"Port {port} is used by another program. Set EVENT_FINDER_BRIDGE_PORT.")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log = STATE_DIR / "bridge.log"
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen([sys.executable, "-m", "event_finder.bridge", "--port", str(port), "--token-file",
                             str(TOKEN_FILE)], stdout=open(log, "w"), stderr=subprocess.STDOUT, env=env,
                            start_new_session=True, cwd=str(ROOT))
    started = time.time()
    while time.time() - started < timeout:
        if proc.poll() is not None:
            raise RuntimeError("bridge exited:\n" + log.read_text()[-1500:])
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                if r.status == 200:
                    STATE.write_text(json.dumps({"pid": proc.pid, "port": port, "log": str(log),
                                                 "started": time.strftime("%Y-%m-%d %H:%M:%S")}))
                    return base_url(port), True
        except OSError:
            time.sleep(0.3)
    proc.terminate()
    raise RuntimeError(f"bridge not healthy after {timeout:.0f}s; see {log}")


def stop() -> str:
    """Stop the bridge recorded in runs/bridge/bridge.json (only if that pid is still our bridge)."""
    info = _load()
    pid = info.get("pid")
    action = "not running"
    if pid and _ours(pid):
        try:
            os.killpg(pid, 15)
        except ProcessLookupError:
            pass
        for _ in range(40):
            if not _ours(pid):
                break
            time.sleep(0.25)
        if _ours(pid):
            try:
                os.killpg(pid, 9)
            except ProcessLookupError:
                pass
        action = "stopped"
    if STATE.exists():
        STATE.unlink()
    return action


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--token-file", default=str(TOKEN_FILE))
    a = ap.parse_args()
    Handler.token = Path(a.token_file).read_text(encoding="utf-8").strip()
    print(f"event-finder codex bridge on 127.0.0.1:{a.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
