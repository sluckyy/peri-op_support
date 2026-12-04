"""After a deploy, browsers must fetch the new UI without a hard refresh:
index.html is never cached; the hashed asset files it loads are."""
import pathlib

from fastapi.testclient import TestClient


def test_index_is_never_cached_and_hashed_assets_are(tmp_path, monkeypatch):
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html>demo</html>")
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log(1)")
    from fastapi import FastAPI

    from periop_api.app import _FrontendFiles

    app = FastAPI()
    app.mount("/", _FrontendFiles(directory=pathlib.Path(tmp_path), html=True))
    with TestClient(app) as client:
        assert client.get("/").headers["cache-control"] == "no-cache"
        assert client.get("/index.html").headers["cache-control"] == "no-cache"
        assert "immutable" in client.get("/assets/index-abc123.js").headers["cache-control"]
