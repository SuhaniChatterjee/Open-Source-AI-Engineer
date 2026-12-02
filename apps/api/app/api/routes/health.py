from __future__ import annotations

import logging

from fastapi import APIRouter
from sqlalchemy import text

from app.core.config import settings
from app.db.session import engine
from app.providers.registry import get_embedding_provider, get_llm_provider
from app.services.vectorstore import get_vector_store

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)


def _check(name: str, fn) -> str:
    try:
        fn()
        return "ok"
    except Exception as exc:  # noqa: BLE001 - report, never raise from /health
        logger.warning("health: %s check failed: %s", name, type(exc).__name__)
        return "error"


@router.get("/health")
def health() -> dict:
    """Liveness plus a real round-trip to Postgres and the vector store.

    The round-trips matter beyond monitoring: free-tier Qdrant Cloud clusters
    are suspended (and later deleted) when nothing touches them, which is how
    the production index was lost once. A scheduled ping of this endpoint
    (.github/workflows/keep-alive.yml) keeps every dependency active.
    """
    store = get_vector_store()

    def ping_db() -> None:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))

    return {
        "status": "ok",
        "environment": settings.environment,
        "llm_provider": get_llm_provider().name,
        "embedding_provider": get_embedding_provider().name,
        "vector_store_mode": store.mode,
        "database": _check("database", ping_db),
        "vector_store": _check("vector_store", store.client.get_collections),
    }
