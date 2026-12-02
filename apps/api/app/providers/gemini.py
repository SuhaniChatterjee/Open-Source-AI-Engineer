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

import hashlib
import logging
import re
import threading
import time

import httpx

from app.core.config import settings
from app.providers.base import ChatMessage, EmbeddingProvider, LLMProvider


class GeminiError(RuntimeError):
    status: int | None = None


def _explain_http_error(exc: httpx.HTTPStatusError, model: str) -> GeminiError:
    """Turn an opaque 4xx into something the user can act on (with .status)."""
    err = _explain(exc, model)
    err.status = exc.response.status_code if exc.response is not None else None
    return err


def _explain(exc: httpx.HTTPStatusError, model: str) -> GeminiError:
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


logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Chat model selection
#
# A hard-coded model name broke chat when Google retired it ("gemini-2.5-flash
# is no longer available to new users", 404). And on the free tier, a model
# being *listed* doesn't mean it is *serving*: the newest Flash models often
# answer 503 "high demand" or 429, while Flash-Lite answers in about a second.
# So with GEMINI_CHAT_MODEL=auto we list the key's models, rank them, probe
# with a tiny prompt, and cache the first that answers (per key, per process).
# --------------------------------------------------------------------------- #
_EXCLUDED_TERMS = (
    "image", "tts", "audio", "live", "embedding", "embed", "vision", "preview",
    "exp", "thinking", "learnlm", "aqa", "omni", "transcribe", "robotics",
    "computer", "antigravity", "research", "banana", "customtools", "lyria",
)
_RETRYABLE_STATUS = {404, 408, 429, 500, 502, 503, 504}
_chosen: dict[str, str] = {}             # key fingerprint -> model id
_failed: dict[tuple[str, str], float] = {}  # (fingerprint, model) -> time it failed
_lock = threading.Lock()
_FAILURE_COOLDOWN_S = 300.0


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def _version(model: str) -> tuple:
    found = re.search(r"\d+(?:\.\d+)*", model)
    return tuple(int(x) for x in found.group(0).split(".")) if found else (0,)


def rank_chat_models(model_ids: list[str], prefer_lite: bool = True) -> list[str]:
    """Flash chat models in the order to try them (Lite first by default)."""
    names = [m.split("/", 1)[1] if m.startswith("models/") else m for m in model_ids]
    flash = [
        m for m in set(names)
        if "flash" in m.lower() and not any(t in m.lower() for t in _EXCLUDED_TERMS)
    ]

    def newest_first(models: list[str]) -> list[str]:
        return sorted(models, key=lambda m: (_version(m), -len(m)), reverse=True)

    lite = newest_first([m for m in flash if "lite" in m.lower()])
    standard = newest_first([m for m in flash if "lite" not in m.lower()])
    return lite + standard if prefer_lite else standard + lite


def _list_chat_models(api_key: str) -> list[str]:
    resp = httpx.get(
        f"{settings.gemini_base_url}/models",
        params={"pageSize": 200},
        headers={"x-goog-api-key": api_key},
        timeout=20,
    )
    resp.raise_for_status()
    return [
        m["name"] for m in resp.json().get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
    ]


def _probe(api_key: str, model: str) -> bool:
    try:
        resp = httpx.post(
            f"{settings.gemini_base_url}/models/{model}:generateContent",
            headers={"x-goog-api-key": api_key},
            json={"contents": [{"role": "user", "parts": [{"text": "Reply with: ok"}]}],
                  "generationConfig": {"maxOutputTokens": 8}},
            timeout=settings.gemini_probe_timeout_s,
        )
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def resolve_chat_model(api_key: str) -> str:
    """The chat model to use for this key (configured, cached, or probed)."""
    configured = settings.gemini_chat_model
    if configured and configured != "auto":
        return configured
    fp = _fingerprint(api_key)
    with _lock:
        if fp in _chosen:
            return _chosen[fp]
    try:
        candidates = rank_chat_models(_list_chat_models(api_key), settings.gemini_prefer_lite)
    except httpx.HTTPError as exc:
        raise GeminiError(f"Could not list Gemini models for this key: {type(exc).__name__}") from exc
    if not candidates:
        raise GeminiError("This Gemini API key has no usable chat model.")
    now = time.monotonic()
    usable = [m for m in candidates if now - _failed.get((fp, m), -1e9) > _FAILURE_COOLDOWN_S]
    for model in (usable or candidates)[: settings.gemini_max_probes]:
        if _probe(api_key, model):
            with _lock:
                _chosen[fp] = model
            logger.info("Gemini chat model selected: %s", model)
            return model
    # Nothing answered right now: use the best-ranked model for this request
    # without caching it, so the next request probes again.
    return (usable or candidates)[0]


def _mark_failed(api_key: str, model: str) -> None:
    fp = _fingerprint(api_key)
    with _lock:
        _failed[(fp, model)] = time.monotonic()
        if _chosen.get(fp) == model:
            del _chosen[fp]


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
        """Embed texts within the free tier's tokens-per-minute budget.

        The free tier allows 30,000 embedding tokens per minute per project. The
        indexer used to send 64 chunks (up to ~64k tokens) in one request, which
        can never succeed: every real repository failed at the embedding stage
        with 429. Texts are now packed into requests under a token budget, a
        rolling one-minute window paces the requests, and a 429 waits for the
        server's retryDelay before trying again.
        """
        limit = settings.gemini_embed_max_chars
        clipped = [t[:limit] if len(t) > limit else t for t in texts]
        vectors: list[list[float]] = []
        for batch in _token_batches(clipped, settings.gemini_embed_tokens_per_request):
            vectors.extend(self._embed_batch(batch))
        return vectors

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        tokens = sum(_estimate_tokens(t) for t in texts)
        for attempt in range(settings.gemini_embed_max_retries + 1):
            _embed_budget.wait_for(self.api_key, tokens, len(texts))
            try:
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
            except httpx.TransportError as exc:
                # DNS hiccups, dropped connections, timeouts: transient, so a
                # multi-minute indexing job should not die on one of them.
                if attempt >= settings.gemini_embed_max_retries:
                    raise GeminiError(f"Gemini embedding request failed: {type(exc).__name__}") from exc
                delay = min(30.0, 2.0 * (2 ** attempt))
                logger.info("Gemini embedding network error (%s); retrying in %.0fs.",
                            type(exc).__name__, delay)
                time.sleep(delay)
                continue
            if resp.status_code == 429 and _is_daily_quota(resp):
                # Waiting cannot help: the per-day quota resets hours later.
                hours = _raw_retry_delay_s(resp) / 3600
                err = GeminiError(
                    "Gemini's free daily embedding quota is used up "
                    f"(resets in about {hours:.0f}h). Try again later, or use an "
                    "OpenAI / Ollama embedding provider in Settings."
                )
                err.status = 429
                raise err
            if resp.status_code == 429 and attempt < settings.gemini_embed_max_retries:
                delay = _retry_delay_s(resp)
                logger.info("Gemini embedding quota reached; waiting %.0fs (attempt %d).",
                            delay, attempt + 1)
                time.sleep(delay)
                continue
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise _explain_http_error(exc, self.model) from exc
            vectors = [e["values"] for e in resp.json()["embeddings"]]
            # Truncated Matryoshka embeddings are no longer unit-length; renormalize
            # so magnitudes stay comparable across batches.
            return [_l2_normalize(v) for v in vectors]
        raise GeminiError("Gemini embedding quota still exhausted after retries.")


# --------------------------------------------------------------------------- #
# Embedding rate limiting (free tier: 30k tokens/minute/project/model)
# --------------------------------------------------------------------------- #
_MAX_BATCH_ITEMS = 100   # API limit per batchEmbedContents call


def _estimate_tokens(text: str) -> int:
    # Code tokenises densely; ~3.5 chars/token errs on the high side.
    return max(1, int(len(text) / 3.5) + 1)


def _token_batches(texts: list[str], budget: int) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    used = 0
    for text in texts:
        cost = _estimate_tokens(text)
        max_items = min(_MAX_BATCH_ITEMS, settings.gemini_embed_items_per_minute)
        if current and (used + cost > budget or len(current) >= max_items):
            batches.append(current)
            current, used = [], 0
        current.append(text)
        used += cost
    if current:
        batches.append(current)
    return batches


def _error_details(resp) -> list[dict]:
    try:
        return resp.json().get("error", {}).get("details", []) or []
    except Exception:  # noqa: BLE001
        return []


def _raw_retry_delay_s(resp) -> float:
    for detail in _error_details(resp):
        if str(detail.get("@type", "")).endswith("RetryInfo"):
            try:
                return float(str(detail.get("retryDelay", "20s")).rstrip("s"))
            except ValueError:
                break
    return 20.0


def _retry_delay_s(resp) -> float:
    """Seconds to wait from a 429 body's RetryInfo ("24s"), capped, plus 1s."""
    return min(90.0, _raw_retry_delay_s(resp) + 1)


def _is_daily_quota(resp) -> bool:
    for detail in _error_details(resp):
        for violation in detail.get("violations", []) or []:
            if "PerDay" in str(violation.get("quotaId", "")):
                return True
    return False


class _TokenBudget:
    """Rolling one-minute token window per API key."""

    def __init__(self) -> None:
        self._sent: dict[str, list[tuple[float, int, int]]] = {}
        self._lock = threading.Lock()

    def wait_for(self, api_key: str, tokens: int, items: int = 1) -> None:
        """Block until sending ``tokens`` / ``items`` stays within both
        per-minute limits (tokens and embeddings), then record the send."""
        tok_limit = settings.gemini_embed_tokens_per_minute
        item_limit = settings.gemini_embed_items_per_minute
        fp = _fingerprint(api_key)
        while True:
            with self._lock:
                now = time.monotonic()
                window = [e for e in self._sent.get(fp, []) if now - e[0] < 60]
                used_tok = sum(e[1] for e in window)
                used_items = sum(e[2] for e in window)
                if not window or (used_tok + tokens <= tok_limit and used_items + items <= item_limit):
                    window.append((now, tokens, items))
                    self._sent[fp] = window
                    return
                wait = 60 - (now - window[0][0]) + 0.5
            time.sleep(max(0.5, wait))


_embed_budget = _TokenBudget()


class GeminiLLMProvider(LLMProvider):
    def __init__(self, api_key: str, model: str | None = None):
        self.api_key = api_key
        self._pinned = model
        self.model = model or settings.gemini_chat_model

    @property
    def name(self) -> str:
        return f"gemini:{self.model}"

    def complete(self, messages: list[ChatMessage], *, temperature: float = 0.2) -> str:
        """Generate, moving to another model if this one is retired (404),
        rate-limited (429) or overloaded (5xx). Auth errors are not retried."""
        attempts = 1 if self._pinned else max(1, settings.gemini_max_attempts)
        last: Exception | None = None
        for _ in range(attempts):
            self.model = self._pinned or resolve_chat_model(self.api_key)
            try:
                return self._complete_once(messages, temperature)
            except GeminiError as exc:
                last = exc
                status = getattr(exc, "status", None)
                if self._pinned or status not in _RETRYABLE_STATUS:
                    raise
                logger.warning("Gemini model %s failed (%s); trying another.", self.model, status)
                _mark_failed(self.api_key, self.model)
        assert last is not None
        raise last

    def _complete_once(self, messages: list[ChatMessage], temperature: float) -> str:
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

        try:
            resp = httpx.post(
                f"{settings.gemini_base_url}/models/{self.model}:generateContent",
                headers={"x-goog-api-key": self.api_key},
                json=payload,
                timeout=settings.gemini_request_timeout_s,
            )
        except httpx.TimeoutException as exc:
            err = GeminiError(f"Gemini model '{self.model}' timed out.")
            err.status = 408
            raise err from exc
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
