"""
Security, CORS & Healthcheck contract tests for Stage 3/3 (v0.8.7):
  1. GET /health returns 200 on healthy DB and 503 when DB check fails
  2. X-API-Key dependency allows requests when SOLO_QUANT_API_KEY is unset and
     enforces 401/200 strictly when configured, while keeping read endpoints open
  3. _parse_cors_origins() strips wildcards ('*') and falls back to localhost origins
"""
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.db.database import Base


def _make_sqlite_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def _factory():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    return _factory


def test_health_endpoint_ok_and_db_failure_503(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import api.main as api_main

    factory = _make_sqlite_factory()
    monkeypatch.setattr(api_main, "SessionLocal", factory)

    client = TestClient(api_main.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"

    @contextmanager
    def _broken_factory():
        raise RuntimeError("simulated DB outage")
        yield  # pragma: no cover

    monkeypatch.setattr(api_main, "SessionLocal", _broken_factory)
    err_resp = client.get("/health")
    assert err_resp.status_code == 503


def test_api_key_open_when_unset_and_enforced_when_set(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    import api.main as api_main
    from api.core import signal_scanner

    factory = _make_sqlite_factory()
    monkeypatch.setattr(api_main, "SessionLocal", factory)
    monkeypatch.setattr(signal_scanner, "SessionLocal", factory)
    signal_scanner.init_scanner_state_from_db(session_factory=factory)

    client = TestClient(api_main.app)

    # 1. Local dev mode: SOLO_QUANT_API_KEY unset -> open access
    monkeypatch.delenv("SOLO_QUANT_API_KEY", raising=False)
    assert client.post("/clear-cache").status_code == 200
    assert client.post("/notifications/config", json={"enabled": True}).status_code == 200

    # 2. Cloud hardened mode: SOLO_QUANT_API_KEY configured
    monkeypatch.setenv("SOLO_QUANT_API_KEY", "super-secret-key")

    # Protected writes reject missing or wrong header with 401
    assert client.post("/clear-cache").status_code == 401
    assert client.post("/clear-cache", headers={"X-API-Key": "wrong-key"}).status_code == 401
    assert client.post("/notifications/config", json={"enabled": False}).status_code == 401
    assert client.post("/notifications/test").status_code == 401
    assert client.post("/notifications/scan-now").status_code == 401
    assert client.post("/notifications/scan-macro-now").status_code == 401

    # Read endpoints remain accessible without X-API-Key
    assert client.get("/health").status_code == 200
    assert client.get("/notifications/config").status_code == 200

    # Matching X-API-Key succeeds cleanly
    ok_headers = {"X-API-Key": "super-secret-key"}
    assert client.post("/clear-cache", headers=ok_headers).status_code == 200
    assert (
        client.post(
            "/notifications/config",
            json={"enabled": True},
            headers=ok_headers,
        ).status_code
        == 200
    )


def test_parse_cors_origins_strips_wildcard_and_whitespace(monkeypatch):
    import api.main as api_main

    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    assert api_main._parse_cors_origins() == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]

    monkeypatch.setenv("CORS_ORIGINS", " * , https://app.example.com , http://localhost:3000 ")
    assert api_main._parse_cors_origins() == [
        "https://app.example.com",
        "http://localhost:3000",
    ]

    monkeypatch.setenv("CORS_ORIGINS", "*")
    assert api_main._parse_cors_origins() == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]


def test_legacy_grid_routes_removed_while_signal_backtest_active():
    pytest.importorskip("fastapi")
    import api.main as api_main

    registered_paths = {getattr(r, "path", "") for r in api_main.app.routes}
    for retired in (
        "/quant/smart-params/{symbol}",
        "/quant/grid/preview",
        "/quant/grid/start",
        "/quant/backtest",
    ):
        assert retired not in registered_paths
    assert "/quant/signal-backtest" in registered_paths
