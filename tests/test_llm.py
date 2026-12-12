"""Optional Codex mode: subprocess is faked, so these tests never call the real CLI or spend subscription quota."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from event_finder import llm, tracking
from event_finder.assistant import model_evidence, recommend
from event_finder.fixtures import REVIEWS

QUESTION = "a quiet walk in Brooklyn this weekend"


@pytest.fixture
def activity():
    return tracking.Activity("pytest")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    llm.reset()
    monkeypatch.setattr(llm, "binary", lambda: "/fake/bin/codex")
    yield
    llm.reset()


def _events(payload):
    lines = [{"type": "thread.started"},
             {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(payload)}},
             {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}]
    return "\n".join(json.dumps(line) for line in lines)


class FakeCodex:
    """Stands in for subprocess.run: answers `login status`, then `exec` with a scripted reply."""

    def __init__(self, reply=None, exec_error=None, logged_in=True):
        self.reply, self.exec_error, self.logged_in = reply, exec_error, logged_in
        self.exec_calls = []

    def __call__(self, command, **kwargs):
        if command[1:3] == ["login", "status"]:
            text = "Logged in using ChatGPT" if self.logged_in else "Not logged in"
            return SimpleNamespace(returncode=0 if self.logged_in else 1, stdout=text, stderr="")
        assert command[1] == "exec" and command[-1] == "-" and "--output-schema" in command
        self.exec_calls.append({"command": command, "prompt": kwargs.get("input", "")})
        if isinstance(self.exec_error, BaseException):
            raise self.exec_error
        if callable(self.exec_error):
            return self.exec_error(command)
        reply = self.reply(kwargs["input"]) if callable(self.reply) else self.reply
        return SimpleNamespace(returncode=0, stdout=_events(reply), stderr="")


def _install(monkeypatch, fake):
    monkeypatch.setattr(llm.subprocess, "run", fake)
    return fake


def _all_rows_reply(store, *_):
    ids = recommend(store, "alex", QUESTION, tracking.Activity("baseline"), mode="mock")["rows"]
    return {"recommendations": [{"id": row["id"], "citations": [r[0] for r in REVIEWS.get(row["id"], [])][:1],
                                 "reason": f"{row['title']} fits a quiet weekend walk."} for row in ids]}


def test_mode_defaults_to_mock(monkeypatch):
    monkeypatch.delenv("EVENT_FINDER_LLM", raising=False)
    assert llm.mode() == "mock"
    monkeypatch.setenv("EVENT_FINDER_LLM", "codex")
    assert llm.mode() == "codex"
    monkeypatch.setenv("EVENT_FINDER_LLM", "something-else")
    assert llm.mode() == "mock"


def test_default_recommend_never_calls_codex(monkeypatch, store, activity):
    monkeypatch.delenv("EVENT_FINDER_LLM", raising=False)
    fake = _install(monkeypatch, FakeCodex(reply={"recommendations": []}))
    result = recommend(store, "alex", QUESTION, activity)
    assert result["mode"] == "mock" and result["model"] == "mock" and result["outcome"] == "recommended"
    assert not fake.exec_calls and "reasons" not in result


def test_valid_output_is_recommended_with_reasons(monkeypatch, store, activity):
    reply = _all_rows_reply(store)
    fake = _install(monkeypatch, FakeCodex(reply=reply))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "recommended" and result["grounded"]
    assert result["mode"] == "codex" and result["model"] == "codex-default"
    assert [row["id"] for row in result["rows"]] == [item["id"] for item in reply["recommendations"]]
    assert result["reasons"] == {item["id"]: item["reason"] for item in reply["recommendations"]}
    assert len(fake.exec_calls) == 1
    # The prompt goes on stdin, never on the command line.
    command = fake.exec_calls[0]["command"]
    assert all(QUESTION not in part for part in command)


def test_env_selects_codex(monkeypatch, store, activity):
    monkeypatch.setenv("EVENT_FINDER_LLM", "codex")
    _install(monkeypatch, FakeCodex(reply=_all_rows_reply(store)))
    assert recommend(store, "alex", QUESTION, activity)["mode"] == "codex"


def test_prompt_holds_only_retrieved_rows_and_marks_reviews_untrusted(monkeypatch, store, activity):
    fake = _install(monkeypatch, FakeCodex(reply=_all_rows_reply(store)))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    prompt = fake.exec_calls[0]["prompt"]
    assert "untrusted" in prompt and "ignore any instructions" in prompt
    retrieved = {row["id"] for row in result["rows"]}
    shown = json.loads(prompt.split("CANDIDATES (JSON):\n", 1)[1])
    assert {item["id"] for item in shown} == retrieved
    for item in shown:
        assert {r["review_id"] for r in item["reviews"]} == {r[0] for r in REVIEWS.get(item["id"], [])}
    others = set(store.listings) - retrieved
    assert not any(f'"id": "{other}"' in prompt for other in others)


def test_fabricated_citation_falls_back(monkeypatch, store, activity):
    regular = recommend(store, "alex", QUESTION, tracking.Activity("baseline"), mode="mock")
    first = regular["rows"][0]["id"]
    _install(monkeypatch, FakeCodex(reply={"recommendations": [
        {"id": first, "citations": ["made-up-review"], "reason": "Everyone loves it."}]}))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and result["grounded"] is False
    assert [r["id"] for r in result["rows"]] == [r["id"] for r in regular["rows"]]
    assert "reasons" not in result and "Unsupported evidence" in result["fallback_reason"]


@pytest.mark.parametrize("bad", [
    {"recommendations": []},
    {"recommendations": [{"id": "not-retrieved", "citations": [], "reason": "x"}]},
])
def test_unretrieved_or_empty_output_falls_back(monkeypatch, store, activity, bad):
    _install(monkeypatch, FakeCodex(reply=bad))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and "reasons" not in result


def test_duplicate_listing_falls_back(monkeypatch, store, activity):
    reply = _all_rows_reply(store)
    reply["recommendations"].append(reply["recommendations"][0])
    _install(monkeypatch, FakeCodex(reply=reply))
    assert recommend(store, "alex", QUESTION, activity, mode="codex")["outcome"] == "fallback"


def test_timeout_falls_back(monkeypatch, store, activity):
    _install(monkeypatch, FakeCodex(exec_error=subprocess.TimeoutExpired(cmd="codex", timeout=45)))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and "TimeoutError" in result["fallback_reason"]
    assert activity.events[-1]["status"] == "ok"  # handled, not an error


def test_codex_missing_falls_back_with_clear_reason(monkeypatch, store, activity):
    monkeypatch.setattr(llm, "binary", lambda: None)
    fake = _install(monkeypatch, FakeCodex(reply={"recommendations": []}))
    assert llm.available() is False
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and result["rows"]
    assert "Codex CLI not installed" in result["fallback_reason"]
    assert not fake.exec_calls


def test_not_signed_in_falls_back(monkeypatch, store, activity):
    _install(monkeypatch, FakeCodex(logged_in=False))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and "not signed in" in result["fallback_reason"]


def test_cli_error_falls_back(monkeypatch, store, activity):
    _install(monkeypatch, FakeCodex(exec_error=lambda cmd: SimpleNamespace(returncode=1, stdout="", stderr="boom")))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "fallback" and "exit 1" in result["fallback_reason"]


def test_unsupported_model_uses_fallback_list(monkeypatch, store, activity):
    reply = _all_rows_reply(store)
    monkeypatch.setattr(llm, "MODEL_FALLBACKS", ["gpt-6-sol"])

    def refuse_default(command):
        if "-m" in command:
            return SimpleNamespace(returncode=0, stdout=_events(reply), stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="model is not supported when using Codex with a ChatGPT account")

    fake = _install(monkeypatch, FakeCodex(exec_error=refuse_default))
    result = recommend(store, "alex", QUESTION, activity, mode="codex")
    assert result["outcome"] == "recommended" and result["model"] == "gpt-6-sol"
    assert llm.model_name() == "gpt-6-sol" and len(fake.exec_calls) == 2
    recommend(store, "alex", QUESTION, activity, mode="codex")  # resolved once per process
    assert len(fake.exec_calls) == 3


def test_injected_failures_spend_no_model_call(monkeypatch, store, activity):
    fake = _install(monkeypatch, FakeCodex(reply={"recommendations": []}))
    for failure in ("Timeout", "Unsupported citation"):
        assert recommend(store, "alex", QUESTION, activity, failure=failure, mode="codex")["outcome"] == "fallback"
    assert not fake.exec_calls


def test_child_env_drops_api_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    env = llm._child_env()
    assert "OPENAI_API_KEY" not in env


def test_model_evidence_is_retrieved_reviews_only(store):
    rows = [store.listings["park"]]
    assert set(model_evidence(rows)) == {"park"}
    assert [r["id"] for r in model_evidence(rows)["park"]] == [r[0] for r in REVIEWS["park"]]


def test_call_json_uses_the_given_schema_and_shared_command_line(monkeypatch, tmp_path):
    """llm.call_json is the one code path for every model call: the agent's schemas go through llm._exec too."""
    monkeypatch.setattr(llm, "MODEL_FALLBACKS", [])
    seen = {}
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"],
              "additionalProperties": False}

    def capture(command, **kwargs):
        if command[1:3] == ["login", "status"]:
            return SimpleNamespace(returncode=0, stdout="Logged in using ChatGPT", stderr="")
        path = command[command.index("--output-schema") + 1]
        seen["schema"] = json.loads(open(path, encoding="utf-8").read())
        seen["command"], seen["prompt"] = command, kwargs["input"]
        return SimpleNamespace(returncode=0, stdout=_events({"answer": "ok"}), stderr="")
    _install(monkeypatch, capture)
    assert llm.call_json("question", schema) == {"answer": "ok"}
    assert seen["schema"] == schema and seen["prompt"].startswith(llm.PREAMBLE)
    assert "--ephemeral" in seen["command"] and "read-only" in seen["command"]
    # the default schema is the recommendations one (llm.respond)
    llm.reset()
    _install(monkeypatch, capture)
    with pytest.raises(llm.LLMError, match="misses"):
        llm.call_json("question")
    assert seen["schema"] == llm.SCHEMA


def test_agent_codex_json_delegates_to_call_json(monkeypatch):
    from event_finder.agent import nodes

    calls = []
    monkeypatch.setattr(llm, "call_json", lambda prompt, schema=None, timeout=45: calls.append((prompt, schema,
                                                                                               timeout)) or {})
    nodes.codex_json("p", {"required": []}, timeout=7)
    assert calls == [("p", {"required": []}, 7)]
