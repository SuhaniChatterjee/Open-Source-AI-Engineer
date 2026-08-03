"""Google Gemini provider.

Gemini's free tier covers both chat and embeddings, which makes it the
cheapest way to run this app for real (as opposed to the offline mocks).

Notes on the API shape, which differs from OpenAI's:
- The key goes in an `x-goog-api-key` header, never a URL query param.
- There is no "system" role: system text goes in `systemInstruction`, and the
  assistant role is called "model".
- Embeddings are batched via `:batchEmbedContents`.
"""
from __future__ import annotations

import httpx

from app.core.config import settings
from app.providers.base import ChatMessage, EmbeddingProvider, LLMProvider


class GeminiError(RuntimeError):
    pass


def _explain_http_error(exc: httpx.HTTPStatusError, model: str) -> GeminiError:
    """Turn an opaque 4xx into something the user can act on."""
    status = exc.response.status_code if exc.response is not None else "?"
    if status == 404:
        return GeminiError(
            f"Gemini model '{model}' is not available to this API key (404). "
            "Model names change — list the ones your key can use with:  "
            'curl -H "x-goog-api-key: $KEY" '
            '"https://generativelanguage.googleapis.com/v1beta/models?pageSize=200"'
        )
    if status in (401, 403):
        return GeminiError(f"Gemini rejected the API key ({status}). Check the key in Settings.")
    if status == 429:
        return GeminiError("Gemini rate limit hit (429). Wait a moment and retry.")
    body = exc.response.text[:200] if exc.response is not None else ""
    return GeminiError(f"Gemini request failed ({status}): {body}")


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = sum(v * v for v in vec) ** 0.5
    return [v / norm for v in vec] if norm else vec


class GeminiEmbeddingProvider(EmbeddingProvider):
    def __init__(self, api_key: str, model: str | None = None, dim: int | None = None):
        self.api_key = api_key
        self.model = model or settings.gemini_embedding_model
        # gemini-embedding-001 defaults to 3072 dims; we pin the size so the
        # vectors always match the collection we created.
        self.dim = dim or settings.gemini_embedding_dim

    @property
    def name(self) -> str:
        return f"gemini:{self.model}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        resp = httpx.post(
            f"{settings.gemini_base_url}/models/{self.model}:batchEmbedContents",
            headers={"x-goog-api-key": self.api_key},
            json={
                "requests": [
                    {
                        "model": f"models/{self.model}",
                        "content": {"parts": [{"text": t}]},
                        "outputDimensionality": self.dim,
                    }
                    for t in texts
                ]
            },
            timeout=90,
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _explain_http_error(exc, self.model) from exc

        vectors = [e["values"] for e in resp.json()["embeddings"]]
        # Truncated Matryoshka embeddings are no longer unit-length; renormalize
        # so magnitudes stay comparable across batches.
        return [_l2_normalize(v) for v in vectors]


class GeminiLLMProvider(LLMProvider):
    def __init__(self, api_key: str, model: str | None = None):
        self.api_key = api_key
        self.model = model or settings.gemini_chat_model

    @property
    def name(self) -> str:
        return f"gemini:{self.model}"

    def complete(self, messages: list[ChatMessage], *, temperature: float = 0.2) -> str:
        # Gemini has no system role — hoist system text into systemInstruction.
        system = "\n\n".join(m.content for m in messages if m.role == "system")
        contents = [
            {
                "role": "model" if m.role == "assistant" else "user",
                "parts": [{"text": m.content}],
            }
            for m in messages
            if m.role != "system"
        ]
        payload: dict = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        resp = httpx.post(
            f"{settings.gemini_base_url}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self.api_key},
            json=payload,
            timeout=120,
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _explain_http_error(exc, self.model) from exc
        data = resp.json()

        candidates = data.get("candidates") or []
        if not candidates:
            # Safety filters (or an empty prompt) can yield zero candidates.
            reason = (data.get("promptFeedback") or {}).get("blockReason", "no candidates")
            raise GeminiError(f"Gemini returned no answer ({reason}).")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts).strip()
        if not text:
            finish = candidates[0].get("finishReason", "unknown")
            raise GeminiError(f"Gemini returned an empty answer (finishReason: {finish}).")
        return text
