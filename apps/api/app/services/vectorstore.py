"""Thin wrapper over Qdrant with an automatic in-memory fallback.

Each repository gets its own collection so retrieval is naturally scoped and a
repo can be re-indexed or deleted independently.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

from qdrant_client import QdrantClient
from qdrant_client.http import models as qm

from app.core.config import settings

logger = logging.getLogger(__name__)


@dataclass
class SearchHit:
    path: str
    start_line: int
    end_line: int
    kind: str
    text: str
    score: float


class VectorStore:
    def __init__(self) -> None:
        self.client, self.mode = self._connect()

    def _connect(self) -> tuple[QdrantClient, str]:
        # 1. Prefer a running Qdrant server (shared across processes — this is
        #    what a Celery worker + API should use in production).
        try:
            client = QdrantClient(
                url=settings.qdrant_url,
                api_key=settings.qdrant_api_key,  # Qdrant Cloud requires this
                # A batch upsert carries vectors *and* chunk text (~1 MB), so a
                # 5 s timeout failed whole indexing jobs on a slow link.
                timeout=settings.qdrant_timeout_s,
            )
            client.get_collections()  # connectivity probe
            return client, "qdrant-server"
        except Exception as exc:  # pragma: no cover - env dependent
            logger.info("Qdrant server not reachable (%s)", exc)

        # 2. Embedded on-disk store — persistent across restarts, no server
        #    needed. Single-process only (holds a file lock), which is why
        #    multi-process deployments should run the server instead.
        if settings.qdrant_path:
            try:
                client = QdrantClient(path=settings.qdrant_path)
                logger.info("Using embedded on-disk Qdrant at %s", settings.qdrant_path)
                return client, "qdrant-local"
            except Exception as exc:  # pragma: no cover
                logger.warning("Embedded Qdrant unavailable (%s); using in-memory", exc)

        # 3. Last resort: ephemeral in-memory (lost on restart).
        logger.warning("Using in-memory vector store — data will not persist")
        return QdrantClient(location=":memory:"), "memory"

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:  # pragma: no cover
            pass

    def _collection(self, repo_id: str) -> str:
        return f"{settings.qdrant_collection_prefix}{repo_id.replace('-', '')}"

    def ensure_collection(self, repo_id: str, dim: int) -> None:
        name = self._collection(repo_id)
        if self.client.collection_exists(name):
            self.client.delete_collection(name)
        self.client.create_collection(
            collection_name=name,
            vectors_config=qm.VectorParams(size=dim, distance=qm.Distance.COSINE),
        )

    def upsert(self, repo_id: str, vectors: list[list[float]], payloads: list[dict]) -> None:
        name = self._collection(repo_id)
        points = [
            qm.PointStruct(id=_point_id(repo_id, payload), vector=vec, payload=payload)
            for vec, payload in zip(vectors, payloads)
        ]
        # Batch to keep request sizes sane, and retry transient failures: ids
        # are deterministic, so a retried batch overwrites instead of
        # duplicating points.
        for i in range(0, len(points), 64):
            batch = points[i : i + 64]
            for attempt in range(3):
                try:
                    self.client.upsert(collection_name=name, points=batch)
                    break
                except Exception as exc:  # noqa: BLE001 - qdrant-client wraps transport errors
                    if attempt == 2:
                        raise
                    logger.info("Qdrant upsert failed (%s); retrying.", type(exc).__name__)
                    time.sleep(2 * (attempt + 1))

    def search(self, repo_id: str, query_vector: list[float], limit: int = 8) -> list[SearchHit]:
        name = self._collection(repo_id)
        if not self.client.collection_exists(name):
            return []
        results = self.client.search(
            collection_name=name, query_vector=query_vector, limit=limit
        )
        hits: list[SearchHit] = []
        for r in results:
            p = r.payload or {}
            hits.append(
                SearchHit(
                    path=p.get("path", "?"),
                    start_line=p.get("start_line", 0),
                    end_line=p.get("end_line", 0),
                    kind=p.get("kind", "chunk"),
                    text=p.get("text", ""),
                    score=r.score,
                )
            )
        return hits

    def delete_repo(self, repo_id: str) -> None:
        name = self._collection(repo_id)
        if self.client.collection_exists(name):
            self.client.delete_collection(name)


_store: VectorStore | None = None


def _point_id(repo_id: str, payload: dict) -> str:
    """Stable id per (repo, file, line range): re-indexing or retrying an
    upsert overwrites a chunk rather than storing a duplicate of it."""
    key = f"{repo_id}:{payload.get('path')}:{payload.get('start_line')}:{payload.get('end_line')}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def get_vector_store() -> VectorStore:
    global _store
    if _store is None:
        _store = VectorStore()
    return _store
