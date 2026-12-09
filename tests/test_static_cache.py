"""Cache headers on the built SPA: hashed bundles are immutable, the rest revalidates."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import _STATIC_DIR, app

pytestmark = pytest.mark.skipif(not (_STATIC_DIR / "index.html").exists(), reason="no SPA build")


def test_hashed_assets_are_immutable_and_the_rest_revalidates():
    bundle = next((_STATIC_DIR / "assets").iterdir()).name
    with TestClient(app) as c:
        r = c.get(f"/static/assets/{bundle}")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        for path in ("/static/index.html", "/static/manifest.webmanifest", "/app", "/app/jobs"):
            r = c.get(path)
            assert r.status_code == 200, path
            assert r.headers["cache-control"] == "no-cache", path
        # A conditional request for an unchanged file is a cheap 304, still revalidating.
        etag = c.get("/static/manifest.webmanifest").headers["etag"]
        r = c.get("/static/manifest.webmanifest", headers={"If-None-Match": etag})
        assert r.status_code == 304
        assert r.headers["cache-control"] == "no-cache"
