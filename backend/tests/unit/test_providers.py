"""Provider call log: every HTTP attempt is recorded, so rate-limit time can
be separated from model time. Offline: httpx.post is monkeypatched."""

import json

import httpx

from slackline.llm import providers


def test_429_then_fallback_is_logged(monkeypatch):
    def fake_post(url, **kwargs):
        req = httpx.Request("POST", url)
        if "googleapis" in url:
            return httpx.Response(429, request=req, json={"error": "quota"})
        body = {"choices": [{"message": {"content": json.dumps({"items": [{"id": "a", "rank": 1}]})}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "openai/gpt-oss-120b"}
        return httpx.Response(200, request=req, json=body)

    monkeypatch.setattr(providers.httpx, "post", fake_post)
    p = providers.ModelProvider(gemini_key="g", groq_key="q")
    res = p.complete_json("rank")
    assert res.provider == "groq" and res.model == "openai/gpt-oss-120b"
    assert [(c["provider"], c["status"]) for c in p.call_log] == [("gemini", "429"), ("groq", "ok")]
    assert all(c["ms"] >= 0 for c in p.call_log)
    assert p.fallback_engaged


def test_failed_call_does_not_inherit_previous_usage(monkeypatch):
    """Regression: a failed narration was credited with the previous call's
    tokens and model, hiding the template fallback and inflating cost."""
    p = providers.ModelProvider(gemini_key="g", groq_key="")
    p.last_usage, p.last_model = providers.Usage(17000, 150), "gemini-3.5-flash-lite"

    def boom(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(providers.httpx, "stream", boom)
    try:
        list(p.stream_text("narrate"))
    except Exception:
        pass
    assert p.last_usage is None and p.last_model is None


def test_thinking_config_matches_model_family():
    """Regression: gemini-3.x returns HTTP 400 for thinkingBudget."""
    assert providers._no_thinking("gemini-3.5-flash-lite") == {"thinkingLevel": "minimal"}
    assert providers._no_thinking("gemini-2.5-flash") == {"thinkingBudget": 0}
