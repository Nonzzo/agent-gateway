"""Text embeddings over any OpenAI-style /embeddings API (Ollama, OpenAI, vLLM, ...)."""
from __future__ import annotations

import math

import httpx

from ..providers.http_util import bad_response, error_from_exception, error_from_response


class Embedder:
    def __init__(self, base_url: str, model: str, api_key: str | None = None, timeout_s: float = 5.0,
                 client: httpx.AsyncClient | None = None):
        self.model = model
        self._url = f"{base_url.rstrip('/')}/embeddings"
        self._headers = {"authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Unit-length vectors, in the order of texts. Raises ProviderError."""
        try:
            r = await self._client.post(self._url, json={"model": self.model, "input": texts}, headers=self._headers)
        except httpx.HTTPError as exc:
            raise error_from_exception(exc) from exc
        if r.status_code >= 400:
            raise error_from_response(r)
        try:
            rows = sorted(r.json()["data"], key=lambda row: row["index"])
            if len(rows) != len(texts):
                raise ValueError(f"asked for {len(texts)} embeddings, got {len(rows)}")
            return [_unit(row["embedding"]) for row in rows]
        except (ValueError, KeyError, TypeError, ZeroDivisionError) as exc:
            raise bad_response(exc) from exc

    async def aclose(self) -> None:
        await self._client.aclose()


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector]


def similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity of two unit vectors."""
    if len(a) != len(b):
        raise ValueError(f"vectors differ in length: {len(a)} vs {len(b)}")
    return math.sumprod(a, b)
