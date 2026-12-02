"""Gemini provider tests — request shaping and failure handling, no network.

Gemini's API differs from OpenAI's in ways that are easy to get subtly wrong,
so these pin the wire format.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.providers.base import ChatMessage
from app.providers.gemini import (
    GeminiEmbeddingProvider,
    GeminiError,
    GeminiLLMProvider,
)


class _FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)


def _capture(monkeypatch, payload):
    """Patch httpx.post and record what we would have sent."""
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent["url"] = url
        sent["headers"] = headers
        sent["json"] = json
        return _FakeResponse(payload)

    monkeypatch.setattr(httpx, "post", fake_post)
    return sent


def test_chat_maps_system_and_assistant_roles(monkeypatch):
    sent = _capture(
        monkeypatch,
        {"candidates": [{"content": {"parts": [{"text": "an answer"}]}}]},
    )
    out = GeminiLLMProvider(api_key="k", model="gemini-2.0-flash").complete(
        [
            ChatMessage(role="system", content="be grounded"),
            ChatMessage(role="user", content="q1"),
            ChatMessage(role="assistant", content="a1"),
            ChatMessage(role="user", content="q2"),
        ]
    )
    assert out == "an answer"

    body = sent["json"]
    # System text must be hoisted out of contents into systemInstruction.
    assert body["systemInstruction"]["parts"][0]["text"] == "be grounded"
    roles = [c["role"] for c in body["contents"]]
    assert roles == ["user", "model", "user"]  # 'assistant' -> 'model'
    assert all(c["role"] != "system" for c in body["contents"])


def test_api_key_goes_in_header_not_url(monkeypatch):
    sent = _capture(monkeypatch, {"candidates": [{"content": {"parts": [{"text": "x"}]}}]})
    GeminiLLMProvider(api_key="secret-key", model="gemini-2.0-flash").complete([ChatMessage(role="user", content="hi")])
    assert sent["headers"]["x-goog-api-key"] == "secret-key"
    assert "secret-key" not in sent["url"]  # never leak the key into a URL


def test_multiple_system_messages_are_joined(monkeypatch):
    sent = _capture(monkeypatch, {"candidates": [{"content": {"parts": [{"text": "x"}]}}]})
    GeminiLLMProvider(api_key="k", model="gemini-2.0-flash").complete(
        [
            ChatMessage(role="system", content="rules"),
            ChatMessage(role="system", content="CONTEXT: stuff"),
            ChatMessage(role="user", content="q"),
        ]
    )
    system = sent["json"]["systemInstruction"]["parts"][0]["text"]
    assert "rules" in system and "CONTEXT: stuff" in system


def test_blocked_response_raises_clearly(monkeypatch):
    _capture(monkeypatch, {"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(GeminiError, match="SAFETY"):
        GeminiLLMProvider(api_key="k", model="gemini-2.0-flash").complete([ChatMessage(role="user", content="q")])


def test_empty_answer_raises(monkeypatch):
    _capture(monkeypatch, {"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]})
    with pytest.raises(GeminiError, match="MAX_TOKENS"):
        GeminiLLMProvider(api_key="k", model="gemini-2.0-flash").complete([ChatMessage(role="user", content="q")])


def test_embeddings_batch_shape_and_dim(monkeypatch):
    sent = _capture(
        monkeypatch,
        {"embeddings": [{"values": [0.1] * 768}, {"values": [0.2] * 768}]},
    )
    provider = GeminiEmbeddingProvider(api_key="k")
    vectors = provider.embed(["a", "b"])

    assert len(vectors) == 2
    assert len(vectors[0]) == provider.dim == 768
    reqs = sent["json"]["requests"]
    assert len(reqs) == 2
    assert reqs[0]["content"]["parts"][0]["text"] == "a"
    assert reqs[0]["model"].startswith("models/")


def test_embeddings_pin_output_dimensionality(monkeypatch):
    """gemini-embedding-001 returns 3072 dims unless we ask for a size — the
    request must pin it or vectors won't match the Qdrant collection."""
    sent = _capture(monkeypatch, {"embeddings": [{"values": [0.1] * 768}]})
    provider = GeminiEmbeddingProvider(api_key="k")
    provider.embed(["a"])
    assert sent["json"]["requests"][0]["outputDimensionality"] == provider.dim


def test_embeddings_are_l2_normalized(monkeypatch):
    # Truncated Matryoshka vectors are not unit length; we renormalize.
    _capture(monkeypatch, {"embeddings": [{"values": [3.0, 4.0]}]})
    vec = GeminiEmbeddingProvider(api_key="k", dim=2).embed(["a"])[0]
    assert abs(sum(v * v for v in vec) ** 0.5 - 1.0) < 1e-9
    assert vec == [0.6, 0.8]


def test_custom_dim_is_respected(monkeypatch):
    sent = _capture(monkeypatch, {"embeddings": [{"values": [0.1] * 1536}]})
    provider = GeminiEmbeddingProvider(api_key="k", dim=1536)
    assert len(provider.embed(["a"])[0]) == 1536
    assert sent["json"]["requests"][0]["outputDimensionality"] == 1536


def test_404_gives_actionable_error(monkeypatch):
    """A retired model name must explain how to list valid ones, not just 404."""

    class _Resp:
        status_code = 404
        text = "not found"

    def fake_post(url, headers=None, json=None, timeout=None):
        r = _FakeResponse({}, status=404)

        def boom():
            raise httpx.HTTPStatusError("404", request=None, response=_Resp())

        r.raise_for_status = boom
        return r

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(GeminiError, match="not available to this API key"):
        GeminiEmbeddingProvider(api_key="k", model="text-embedding-004").embed(["a"])


# --------------------------------------------------------------------------- #
# Chat model selection (GEMINI_CHAT_MODEL=auto)
# --------------------------------------------------------------------------- #
from app.providers import gemini as gemini_mod  # noqa: E402

_LISTED = [
    "models/gemini-3.8-flash", "models/gemini-3.6-flash", "models/gemini-3.5-flash-lite",
    "models/gemini-3.1-flash-lite", "models/gemini-3.8-flash-tts", "models/gemini-omni-1.2-flash",
    "models/gemini-3.9-flash-preview", "models/gemini-4-argon",
]


def test_rank_prefers_lite_and_drops_non_chat_models():
    assert gemini_mod.rank_chat_models(_LISTED) == [
        "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash",
    ]
    assert gemini_mod.rank_chat_models(_LISTED, prefer_lite=False)[0] == "gemini-3.8-flash"


@pytest.fixture
def fresh_selection(monkeypatch):
    monkeypatch.setattr(gemini_mod, "_chosen", {})
    monkeypatch.setattr(gemini_mod, "_failed", {})
    monkeypatch.setattr(gemini_mod.settings, "gemini_chat_model", "auto")
    monkeypatch.setattr(gemini_mod, "_list_chat_models", lambda key: list(_LISTED))


def test_auto_picks_first_model_that_answers_and_caches_it(monkeypatch, fresh_selection):
    probed = []

    def probe(key, model):
        probed.append(model)
        return model == "gemini-3.1-flash-lite"   # newest Lite is down, older Lite serves

    monkeypatch.setattr(gemini_mod, "_probe", probe)
    assert gemini_mod.resolve_chat_model("k") == "gemini-3.1-flash-lite"
    assert gemini_mod.resolve_chat_model("k") == "gemini-3.1-flash-lite"
    assert probed == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]   # probed once


def test_overloaded_model_falls_back_and_is_marked_failed(monkeypatch, fresh_selection):
    monkeypatch.setattr(gemini_mod, "_probe", lambda key, model: True)
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        model = url.split("/models/")[1].split(":")[0]
        calls.append(model)
        if model == "gemini-3.5-flash-lite":
            return _FakeResponse({}, status=503)
        return _FakeResponse({"candidates": [{"content": {"parts": [{"text": f"from {model}"}]}}]})

    def raise_with_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=self)

    monkeypatch.setattr(_FakeResponse, "raise_for_status", raise_with_status)
    monkeypatch.setattr(httpx, "post", fake_post)
    provider = GeminiLLMProvider(api_key="k")
    assert provider.complete([ChatMessage(role="user", content="q")]) == "from gemini-3.1-flash-lite"
    assert calls == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]


def test_pinned_model_is_never_swapped(monkeypatch, fresh_selection):
    def fake_post(url, headers=None, json=None, timeout=None):
        return _FakeResponse({}, status=503)

    monkeypatch.setattr(httpx, "post", fake_post)
    with pytest.raises(GeminiError):
        GeminiLLMProvider(api_key="k", model="gemini-3.8-flash").complete(
            [ChatMessage(role="user", content="q")]
        )


# --------------------------------------------------------------------------- #
# Embedding quota handling (free tier: 30k tokens/minute)
# --------------------------------------------------------------------------- #
def test_texts_are_packed_under_the_token_budget():
    texts = ["x" * 3500] * 10            # ~1000 tokens each
    batches = gemini_mod._token_batches(texts, budget=2500)
    assert [len(b) for b in batches] == [2, 2, 2, 2, 2]
    assert sum(len(b) for b in batches) == 10


def test_long_chunks_are_clipped_before_embedding(monkeypatch):
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.extend(r["content"]["parts"][0]["text"] for r in json["requests"])
        return _FakeResponse({"embeddings": [{"values": [1.0, 0.0]} for _ in json["requests"]]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(gemini_mod, "_embed_budget", gemini_mod._TokenBudget())
    GeminiEmbeddingProvider(api_key="k", dim=2).embed(["a" * 10_000])
    assert len(seen[0]) == gemini_mod.settings.gemini_embed_max_chars


def test_quota_429_waits_for_retry_delay_then_succeeds(monkeypatch):
    calls = {"n": 0}
    slept = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FakeResponse({"error": {"code": 429, "details": [
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "24s"}]}}, status=429)
        return _FakeResponse({"embeddings": [{"values": [3.0, 4.0]}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(gemini_mod, "_embed_budget", gemini_mod._TokenBudget())
    vectors = GeminiEmbeddingProvider(api_key="k", dim=2).embed(["def f(): pass"])
    assert vectors == [[0.6, 0.8]] and calls["n"] == 2 and slept == [25.0]


def test_budget_paces_requests_within_a_minute(monkeypatch):
    clock = {"now": 100.0}
    slept = []
    monkeypatch.setattr(gemini_mod.time, "monotonic", lambda: clock["now"])

    def fake_sleep(s):
        slept.append(s)
        clock["now"] += s

    monkeypatch.setattr(gemini_mod.time, "sleep", fake_sleep)
    monkeypatch.setattr(gemini_mod.settings, "gemini_embed_tokens_per_minute", 1000)
    budget = gemini_mod._TokenBudget()
    budget.wait_for("k", 800)
    budget.wait_for("k", 800)          # would exceed 1000 in the same minute
    assert slept and clock["now"] >= 160.0


def test_daily_quota_fails_fast_with_a_clear_message(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        return _FakeResponse({"error": {"code": 429, "details": [
            {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
                {"quotaId": "EmbedContentRequestsPerDayPerProjectPerModel-FreeTier"}]},
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "41202s"}]}}, status=429)

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(gemini_mod, "_embed_budget", gemini_mod._TokenBudget())
    with pytest.raises(GeminiError, match="daily embedding quota"):
        GeminiEmbeddingProvider(api_key="k", dim=2).embed(["def f(): pass"])
    assert calls["n"] == 1          # no pointless retries


def test_requests_respect_the_items_per_minute_limit(monkeypatch):
    monkeypatch.setattr(gemini_mod.settings, "gemini_embed_items_per_minute", 10)
    batches = gemini_mod._token_batches(["x"] * 25, budget=100_000)
    assert [len(b) for b in batches] == [10, 10, 5]


def test_transient_network_errors_are_retried(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("nodename nor servname provided")
        return _FakeResponse({"embeddings": [{"values": [3.0, 4.0]}]})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(gemini_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(gemini_mod, "_embed_budget", gemini_mod._TokenBudget())
    assert GeminiEmbeddingProvider(api_key="k", dim=2).embed(["x"]) == [[0.6, 0.8]]
    assert calls["n"] == 2
