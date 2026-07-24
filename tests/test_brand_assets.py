"""The committed SPA ships the JobScout icon system and install metadata."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_brand_icons_and_install_manifest_are_served():
    with TestClient(app) as client:
        landing = client.get("/")
        assert landing.status_code == 200
        assert 'rel="apple-touch-icon"' in landing.text
        assert 'href="/static/manifest.webmanifest"' in landing.text

        spa = client.get("/app/login")
        assert spa.status_code == 200
        assert 'sizes="16x16"' in spa.text
        assert 'href="/static/manifest.webmanifest"' in spa.text

        manifest = client.get("/static/manifest.webmanifest")
        assert manifest.status_code == 200
        assert manifest.json()["start_url"] == "/app/jobs"
        assert {icon["sizes"] for icon in manifest.json()["icons"]} == {"192x192", "512x512"}

        icon = client.get("/static/icons/icon-192x192.png")
        assert icon.status_code == 200
        assert icon.headers["content-type"] == "image/png"
        assert icon.content.startswith(b"\x89PNG\r\n\x1a\n")
