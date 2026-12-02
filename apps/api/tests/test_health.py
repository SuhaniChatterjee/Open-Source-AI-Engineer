"""/health reports real dependency round-trips without ever raising."""
from fastapi.testclient import TestClient

from app.main import app


def test_health_reports_database_and_vector_store():
    with TestClient(app) as client:
        body = client.get("/api/v1/health").json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["vector_store"] == "ok"


def test_health_degrades_instead_of_failing(monkeypatch):
    from app.api.routes import health as health_route

    class Broken:
        mode = "qdrant-server"

        class client:  # noqa: N801 - mimics QdrantClient attribute
            @staticmethod
            def get_collections():
                raise ConnectionError("cluster suspended")

    monkeypatch.setattr(health_route, "get_vector_store", lambda: Broken())
    with TestClient(app) as client:
        body = client.get("/api/v1/health").json()
    assert body["status"] == "ok" and body["vector_store"] == "error"
