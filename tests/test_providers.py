"""Provider adapters, tested with fake HTTP transports (no network, no API keys)."""

import json

import pytest

from anomaly_investigator import cli
from anomaly_investigator.llm import (
    AnthropicLLM,
    GeminiLLM,
    MockLLM,
    OpenAILLM,
    Usage,
    make_llm,
    missing_key,
    parse_spec,
)

KEY_ENVS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
MODEL_ENVS = ("ANTHROPIC_MODEL", "OPENAI_MODEL", "GEMINI_MODEL")
PAYLOAD = {"question": "Why did revenue drop on 2026-10-14?", "metrics": ["revenue"]}


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    for env in KEY_ENVS + MODEL_ENVS:
        monkeypatch.delenv(env, raising=False)


class FakeTransport:
    """Records each request and returns a canned provider response."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, url, body, headers):
        self.calls.append((url, body, headers))
        reply = self.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


ANTHROPIC_REPLY = {
    "content": [{"type": "text", "text": '{"ok": true, '}, {"type": "text", "text": '"metric": "revenue"}'}],
    "usage": {"input_tokens": 120, "output_tokens": 15},
}
OPENAI_REPLY = {
    "choices": [{"message": {"role": "assistant", "content": '{"ok": true}'}}],
    "usage": {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240},
}
GEMINI_REPLY = {
    "candidates": [{"content": {"parts": [{"text": '{"ok": '}, {"text": "true}"}]}}],
    "usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 10, "thoughtsTokenCount": 25},
}


def test_anthropic_request_text_and_usage():
    t = FakeTransport(ANTHROPIC_REPLY)
    llm = AnthropicLLM("claude-haiku-4-5", api_key="sk-test", transport=t)
    assert llm.complete("clarify", "You clarify.", PAYLOAD) == '{"ok": true, "metric": "revenue"}'
    url, body, headers = t.calls[0]
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers == {"x-api-key": "sk-test", "anthropic-version": "2023-06-01"}
    assert body["model"] == "claude-haiku-4-5" and body["system"] == "You clarify."
    assert json.loads(body["messages"][0]["content"]) == PAYLOAD
    assert llm.last_usage == Usage(120, 15)
    assert llm.name == "anthropic:claude-haiku-4-5"


def test_openai_request_text_and_usage():
    t = FakeTransport(OPENAI_REPLY)
    llm = OpenAILLM("gpt-5-mini", api_key="sk-oa", transport=t)
    assert llm.complete("plan", "You plan.", PAYLOAD) == '{"ok": true}'
    url, body, headers = t.calls[0]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert headers == {"authorization": "Bearer sk-oa"}
    assert body["messages"][0] == {"role": "system", "content": "You plan."}
    assert json.loads(body["messages"][1]["content"]) == PAYLOAD
    assert llm.last_usage == Usage(200, 40)


def test_gemini_request_text_and_usage_counts_thinking_tokens_as_output():
    t = FakeTransport(GEMINI_REPLY)
    llm = GeminiLLM("gemini-2.5-flash", api_key="g-key", transport=t)
    assert llm.complete("summarize", "You summarize.", PAYLOAD) == '{"ok": true}'
    url, body, headers = t.calls[0]
    assert url.endswith("/v1beta/models/gemini-2.5-flash:generateContent")
    assert headers == {"x-goog-api-key": "g-key"}
    assert body["systemInstruction"] == {"parts": [{"text": "You summarize."}]}
    assert json.loads(body["contents"][0]["parts"][0]["text"]) == PAYLOAD
    assert llm.last_usage == Usage(90, 35)


def test_missing_usage_counts_as_zero():
    llm = OpenAILLM(api_key="k", transport=FakeTransport({"choices": [{"message": {"content": "hi"}}]}))
    assert llm.complete("plan", "s", {}) == "hi" and llm.last_usage == Usage(0, 0)


def test_failed_call_resets_usage():
    t = FakeTransport(ANTHROPIC_REPLY, OSError("connection reset"))
    llm = AnthropicLLM(api_key="k", transport=t)
    llm.complete("clarify", "s", {})
    with pytest.raises(OSError):
        llm.complete("clarify", "s", {})
    assert llm.last_usage == Usage()


def test_keys_and_models_come_from_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g2")
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5-mini")
    assert GeminiLLM(transport=FakeTransport()).api_key == "g2"
    assert OpenAILLM(transport=FakeTransport()).name == "openai:gpt-5-mini"
    assert OpenAILLM("gpt-5", transport=FakeTransport()).name == "openai:gpt-5"  # explicit model wins
    assert AnthropicLLM(api_key="a").name == "anthropic:claude-sonnet-5-5"  # default model


def test_missing_key_raises_a_clear_error():
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        AnthropicLLM()
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY or GOOGLE_API_KEY"):
        make_llm("gemini")


def test_specs(monkeypatch):
    assert parse_spec("mock") == ("mock", None)
    assert parse_spec(" Anthropic:claude-opus-5-5 ") == ("anthropic", "claude-opus-5-5")
    assert parse_spec("openai") == ("openai", None)
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        parse_spec("llama:3")
    assert missing_key("mock") is None
    assert missing_key("openai:gpt-5") == "OPENAI_API_KEY"
    monkeypatch.setenv("OPENAI_API_KEY", "o")
    assert missing_key("openai:gpt-5") is None
    assert isinstance(make_llm("mock"), MockLLM)
    llm = make_llm("openai:gpt-5-mini", transport=FakeTransport(OPENAI_REPLY))
    assert isinstance(llm, OpenAILLM) and llm.name == "openai:gpt-5-mini"
    assert llm.complete("plan", "s", {}) == '{"ok": true}'


def test_cli_accepts_specs_and_rejects_unknown_providers(capsys):
    assert cli._spec(" gemini:gemini-2.5-pro ") == "gemini:gemini-2.5-pro"
    with pytest.raises(SystemExit):
        cli.main(["--llm", "llama", "seed"])
    assert "Unknown LLM provider" in capsys.readouterr().err
