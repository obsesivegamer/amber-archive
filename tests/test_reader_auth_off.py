"""Loopback-only AMBER_READER_AUTH=off opt-out for amber-web ingest mode."""

from __future__ import annotations

import base64
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import auth, db

PASSWORD = "test-password"


def _basic() -> dict[str, str]:
    token = base64.b64encode(f"amber:{PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _ingest_env(tmp_path, monkeypatch):
    library = tmp_path / "library"
    library.mkdir()
    db_path = library / "amber.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(db.SCHEMA)
    conn.commit()
    conn.close()
    state = tmp_path / "app-state"
    state.mkdir()
    (state / "sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "id": "ft",
                        "name": "Financial Times",
                        "feedUrls": ["https://www.ft.com/rss/home"],
                        "enabled": True,
                    }
                ],
                "updated_at": "2026-11-30T10:00:00.000000Z",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AMBER_LIBRARY_MODE", "ingest")
    monkeypatch.setenv("AMBER_DATA_DIR", str(library))
    monkeypatch.setenv("AMBER_APP_STATE", str(state))
    monkeypatch.setenv("AMBER_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("AMBER_INGEST_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AMBER_HOST", "127.0.0.1")
    monkeypatch.delenv("AMBER_READER_AUTH", raising=False)
    monkeypatch.delenv("AMBER_READER_PASSWORD", raising=False)
    monkeypatch.delenv("AMBER_READER_PASSWORD_FILE", raising=False)
    token = tmp_path / "token"
    token.write_text("token\n", encoding="utf-8")
    token.chmod(0o600)
    monkeypatch.setenv("AMBER_INGEST_TOKEN_FILE", str(token))
    monkeypatch.setattr("app.db.DATA_DIR", library)
    monkeypatch.setattr("app.db.DB_PATH", db_path)
    monkeypatch.setattr("app.db.SNAPS_DIR", library / "snaps")
    monkeypatch.setattr("app.config.DATA_DIR", library)
    monkeypatch.setattr("app.config.SNAPS_DIR", library / "snaps")
    monkeypatch.setattr("app.config.DB_PATH", db_path)
    monkeypatch.setattr(db, "_access", None)
    monkeypatch.setattr(db, "_writing_scratch", False)
    held = db._instance_lock
    db._instance_lock = None
    return held


@pytest.fixture
def ingest_auth_env(tmp_path, monkeypatch):
    held = _ingest_env(tmp_path, monkeypatch)
    yield
    current = db._instance_lock
    if current is not None and current is not held:
        current.close()
    db._instance_lock = held
    db._access = None
    db._writing_scratch = False


def test_ingest_without_password_still_refuses_to_start(ingest_auth_env):
    from app.main import app

    with pytest.raises(auth.MissingPassword):
        with TestClient(app):
            pass


def test_auth_off_refuses_a_non_loopback_host(ingest_auth_env, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    monkeypatch.setenv("AMBER_HOST", "0.0.0.0")
    with pytest.raises(RuntimeError, match="0.0.0.0"):
        with TestClient(app):
            pass


def test_auth_off_refuses_an_empty_bind_host(tmp_data, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    monkeypatch.setenv("AMBER_HOST", "")
    monkeypatch.setattr("app.main.HOST", "")
    with pytest.raises(RuntimeError, match="empty"):
        with TestClient(app):
            pass


def test_auth_off_refuses_a_whitespace_bind_host(tmp_data, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    monkeypatch.setenv("AMBER_HOST", "   ")
    monkeypatch.setattr("app.main.HOST", "   ")
    with pytest.raises(RuntimeError, match="empty"):
        with TestClient(app):
            pass


@pytest.mark.parametrize("argv", [["uvicorn", "--host", ""], ["uvicorn", "--host="]])
def test_auth_off_refuses_an_explicit_empty_cli_host(tmp_data, monkeypatch, argv):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    monkeypatch.setattr("app.main.sys.argv", argv)
    with pytest.raises(RuntimeError, match="empty"):
        with TestClient(app):
            pass


def test_auth_off_refuses_an_empty_uvicorn_host(tmp_data, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    monkeypatch.setenv("UVICORN_HOST", "")
    with pytest.raises(RuntimeError, match="empty"):
        with TestClient(app):
            pass


def test_auth_off_ignores_other_disable_spellings(ingest_auth_env, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "false")
    with pytest.raises(auth.MissingPassword):
        with TestClient(app):
            pass


def test_password_configured_is_false_when_auth_is_off(monkeypatch, tmp_path):
    path = tmp_path / "reader.password"
    path.write_text(PASSWORD + "\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("AMBER_READER_PASSWORD_FILE", str(path))
    monkeypatch.setenv("AMBER_READER_PASSWORD", PASSWORD)
    monkeypatch.setenv("AMBER_READER_AUTH", "OFF")
    assert auth.auth_disabled() is True
    assert auth.password_configured() is False


def _assert_open_reader(client: TestClient) -> None:
    home = client.get("/", headers={"accept": "text/html"}, follow_redirects=False)
    assert home.status_code == 200
    assert "/login" not in home.headers.get("location", "")
    sources = client.get("/api/sources")
    assert sources.status_code == 200
    assert sources.json()["sources"][0]["id"] == "ft"
    with_basic = client.get("/api/sources", headers=_basic())
    assert with_basic.status_code == 200
    login_get = client.get("/login", follow_redirects=False)
    assert login_get.status_code == 303
    assert login_get.headers["location"] == "/"
    login_next = client.get("/login", params={"next": "/saved"}, follow_redirects=False)
    assert login_next.status_code == 303
    assert login_next.headers["location"] == "/saved"
    evil_get = client.get(
        "/login", params={"next": "https://evil.example"}, follow_redirects=False
    )
    assert evil_get.status_code == 303
    assert evil_get.headers["location"] == "/"
    for sneaky in ("/\t/evil.example", "/\n/evil.example", "/\r/evil.example"):
        bounced = client.get("/login", params={"next": sneaky}, follow_redirects=False)
        assert bounced.status_code == 303
        assert bounced.headers["location"] == "/"
    login_post = client.post(
        "/login",
        data={"password": "unused", "next": "/saved"},
        follow_redirects=False,
    )
    assert login_post.status_code == 303
    assert login_post.headers["location"] == "/saved"
    evil_post = client.post(
        "/login",
        data={"password": "unused", "next": "https://evil.example"},
        follow_redirects=False,
    )
    assert evil_post.status_code == 303
    assert evil_post.headers["location"] == "/"
    tab_post = client.post(
        "/login",
        data={"password": "unused", "next": "/\t/evil.example"},
        follow_redirects=False,
    )
    assert tab_post.status_code == 303
    assert tab_post.headers["location"] == "/"


def test_auth_off_on_loopback_without_password_starts_open(ingest_auth_env, monkeypatch):
    from app.main import app

    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    with TestClient(app) as client:
        _assert_open_reader(client)


def test_auth_off_on_loopback_with_password_file_starts_open(
    ingest_auth_env, monkeypatch, tmp_path
):
    from app.main import app

    path = tmp_path / "reader.password"
    path.write_text(PASSWORD + "\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("AMBER_READER_PASSWORD_FILE", str(path))
    monkeypatch.setenv("AMBER_READER_AUTH", "off")
    assert auth.password_configured() is False
    with TestClient(app) as client:
        _assert_open_reader(client)
