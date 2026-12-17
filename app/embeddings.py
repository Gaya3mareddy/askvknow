"""Smart (semantic) search: turns text into vectors so questions match documents by
meaning, not only by shared words ("unused holidays next year" finds "carry forward").

Providers (EMBEDDING_PROVIDER):
  none          - default. No vectors; search uses keywords + HR synonyms (no key needed).
  gemini        - Google gemini-embedding-001 (GEMINI_API_KEY; has a free tier).
  openai        - OpenAI text-embedding-3-small (OPENAI_API_KEY; paid, very cheap).
  azure_openai  - Azure OpenAI embedding deployment (AZURE_OPENAI_ENDPOINT/KEY/EMBEDDING_DEPLOYMENT).

Only document text and questions are sent - already PII-masked at ingestion. If a call
fails, search silently falls back to keywords, so answers keep working.
"""
from __future__ import annotations

import json
import logging
import math
from functools import lru_cache

import httpx

from .config import get_settings

log = logging.getLogger("askvknow.embeddings")

DEFAULT_MODELS = {"gemini": "gemini-embedding-001", "openai": "text-embedding-3-small"}


class EmbeddingError(Exception):
    pass


def enabled() -> bool:
    s = get_settings()
    return (s.embedding_provider == "gemini" and bool(s.gemini_api_key)) or \
           (s.embedding_provider == "openai" and bool(s.openai_api_key)) or \
           (s.embedding_provider == "azure_openai" and bool(s.azure_openai_key and s.azure_openai_endpoint
                                                              and s.azure_openai_embedding_deployment))


def model_id() -> str:
    """Identifies the vectors' model; chunks made with another model are re-embedded."""
    s = get_settings()
    if not enabled():
        return ""
    if s.embedding_provider == "azure_openai":
        name = s.azure_openai_embedding_deployment
    else:
        name = s.embedding_model or DEFAULT_MODELS[s.embedding_provider]
    return f"{s.embedding_provider}:{name}:{s.embedding_dimensions}"


def _normalise(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / n, 6) for x in v]


def _gemini(texts: list[str], task: str) -> list[list[float]]:
    s = get_settings()
    model = s.embedding_model or DEFAULT_MODELS["gemini"]
    out: list[list[float]] = []
    for i in range(0, len(texts), 100):  # API batch limit
        batch = texts[i:i + 100]
        body = {"requests": [{"model": f"models/{model}", "content": {"parts": [{"text": t[:8000]}]},
                              "taskType": task, "outputDimensionality": s.embedding_dimensions} for t in batch]}
        r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents",
                       headers={"x-goog-api-key": s.gemini_api_key}, json=body, timeout=60)
        if r.status_code >= 400:
            raise EmbeddingError(f"Gemini {r.status_code}: {r.text[:200]}")
        out += [e["values"] for e in r.json()["embeddings"]]
    return out


def _openai_like(texts: list[str], azure: bool) -> list[list[float]]:
    s = get_settings()
    out: list[list[float]] = []
    for i in range(0, len(texts), 100):
        batch = [t[:8000] for t in texts[i:i + 100]]
        if azure:
            url = (f"{s.azure_openai_endpoint.rstrip('/')}/openai/deployments/{s.azure_openai_embedding_deployment}"
                   "/embeddings?api-version=2024-10-21")
            r = httpx.post(url, headers={"api-key": s.azure_openai_key},
                           json={"input": batch, "dimensions": s.embedding_dimensions}, timeout=60)
        else:
            r = httpx.post("https://api.openai.com/v1/embeddings", headers={"Authorization": f"Bearer {s.openai_api_key}"},
                           json={"model": s.embedding_model or DEFAULT_MODELS["openai"], "input": batch,
                                 "dimensions": s.embedding_dimensions}, timeout=60)
        if r.status_code >= 400:
            raise EmbeddingError(f"{'Azure OpenAI' if azure else 'OpenAI'} {r.status_code}: {r.text[:200]}")
        out += [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
    return out


def embed_texts(texts: list[str], task: str = "RETRIEVAL_DOCUMENT") -> list[list[float]]:
    """Vectors for texts (unit length). Raises EmbeddingError when the provider fails."""
    if not texts:
        return []
    if not enabled():
        raise EmbeddingError("Smart search is not configured (EMBEDDING_PROVIDER/API key)")
    p = get_settings().embedding_provider
    try:
        vecs = _gemini(texts, task) if p == "gemini" else _openai_like(texts, azure=(p == "azure_openai"))
    except httpx.HTTPError as exc:
        raise EmbeddingError(f"{p} request failed: {exc}") from exc
    return [_normalise(v) for v in vecs]


@lru_cache(maxsize=512)
def _query_vec_cached(model: str, text: str) -> tuple[float, ...]:
    return tuple(embed_texts([text], task="RETRIEVAL_QUERY")[0])


def query_vector(text: str) -> list[float] | None:
    """The question's vector, or None (search then uses keywords only)."""
    if not enabled():
        return None
    try:
        return list(_query_vec_cached(model_id(), text.strip()[:2000]))
    except EmbeddingError as exc:
        log.warning("Question embedding failed, using keyword search: %s", exc)
        return None


def dumps(v: list[float]) -> str:
    return json.dumps(v, separators=(",", ":"))


def loads(s: str | None) -> list[float] | None:
    if not s:
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))  # both unit length
