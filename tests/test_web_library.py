"""Routes the phone web app calls while amber-web serves /app/."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import db

PASSWORD = "test-password"


def _basic() -> dict[str, str]:
    token = base64.b64encode(f"amber:{PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _words(count: int) -> str:
    return " ".join(["sentence"] * count)


def test_phone_library_and_sources_in_web_mode(tmp_path, monkeypatch):
    """Library reads GET /api/snapshots. GET /api/sources is the feed catalog.

    Both are auth-gated. A missing catalog is 404 {"detail": "No sources yet"},
    the same response the Mac client uses for "nothing stored yet". That is
    not FastAPI's missing-route 404. The Library's "Amber isn't running"
    line is a failed /api/snapshots fetch that never got an HTTP status.
    """
    library = tmp_path / "library"
    library.mkdir()
    db_path = library / "amber.sqlite3"
    monkeypatch.setenv("AMBER_LIBRARY_MODE", "ingest")
    monkeypatch.setenv("AMBER_DATA_DIR", str(library))
    monkeypatch.setenv("AMBER_APP_STATE", str(tmp_path / "app-state"))
    monkeypatch.setenv("AMBER_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("AMBER_INGEST_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AMBER_READER_PASSWORD", PASSWORD)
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

    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>AI Newspage</title>\n", encoding="utf-8")
    monkeypatch.setattr("app.web.WEBAPP_DIR", web)
    monkeypatch.setattr("app.config.WEBAPP_DIR", web)

    sid = "K7mQp"
    snap = library / "snaps" / sid
    snap.mkdir(parents=True)
    (snap / "article.txt").write_text(_words(140) + "\n", encoding="utf-8")
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db_path)
    conn.executescript(db.SCHEMA)
    conn.execute(
        """
        INSERT INTO snapshots (
            id, url, url_normalized, final_url, title, site_name, author,
            published_at, description, created_at, http_status, word_count,
            paywalled, status, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            sid,
            "https://www.ft.com/content/library-row",
            "https://www.ft.com/content/library-row",
            "https://www.ft.com/content/library-row",
            "A real library headline",
            "Financial Times",
            "Ada Writer",
            None,
            None,
            created,
            200,
            140,
            0,
            "complete",
            None,
        ),
    )
    conn.commit()
    conn.close()

    from app.main import app

    with TestClient(app) as client:
        page = client.get("/app/")
        assert page.status_code == 401
        opened = client.get("/app/", headers=_basic())
        assert opened.status_code == 200
        assert "AI Newspage" in opened.text

        bare_list = client.get("/api/snapshots?since_days=90&limit=200")
        assert bare_list.status_code == 401
        assert bare_list.text == "Authentication required."

        listed = client.get("/api/snapshots?since_days=90&limit=200", headers=_basic())
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["total_usable"] == 1
        assert body["snapshots"][0]["id"] == sid
        assert body["snapshots"][0]["title"] == "A real library headline"
        assert body["sources"][0]["site"] == "Financial Times"

        text = client.get(f"/api/snapshots/{sid}/text", headers=_basic())
        assert text.status_code == 200
        assert "sentence" in text.json()["text"]

        missing = client.get("/api/sources", headers=_basic())
        assert missing.status_code == 404
        assert missing.json()["detail"] == "No sources yet"
        assert missing.headers["cache-control"] == "no-store"

        catalog = {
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
        state = Path(tmp_path / "app-state")
        state.mkdir(parents=True, exist_ok=True)
        (state / "sources.json").write_text(json.dumps(catalog), encoding="utf-8")

        denied = client.get("/api/sources")
        assert denied.status_code == 401
        stored = client.get("/api/sources", headers=_basic())
        assert stored.status_code == 200
        assert stored.json()["sources"] == catalog["sources"]
        assert stored.json()["updated_at"] == catalog["updated_at"]
