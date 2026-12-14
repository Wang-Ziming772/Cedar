"""An updated Cedar page revalidates its frontend modules and styles."""


def test_desktop_bundle_is_the_only_entrypoint(test_client, tmp_path, monkeypatch):
    from app.core.config import Settings

    monkeypatch.setattr(Settings, "desktop_frontend_dir", property(lambda _: tmp_path))
    assert test_client.get("/").status_code == 503
    (tmp_path / "index.html").write_text("<title>Cedar</title>", encoding="utf-8")
    for path in ("/", "/desktop/", "/desktop/index.html"):
        response = test_client.get(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-cache"
        assert response.text == "<title>Cedar</title>"
    assert test_client.get("/js/app.js").status_code == 404


def test_desktop_frontend_revalidates_entry_and_serves_hashed_assets(test_client):
    from app.core.config import settings

    desktop_dir = settings.desktop_frontend_dir
    if not (desktop_dir / "index.html").exists():
        return

    for entry in ("/desktop", "/desktop/", "/desktop/index.html"):
        res = test_client.get(entry)
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "no-cache"
        assert "Cedar" in res.text

    assets = list((desktop_dir / "assets").glob("*.js"))
    assert assets, "Expected hashed JS bundles in desktop/dist/assets"
    asset_res = test_client.get(f"/desktop/assets/{assets[0].name}")
    assert asset_res.status_code == 200
    assert "immutable" in asset_res.headers["Cache-Control"]

    traversal_res = test_client.get("/desktop/assets/%2e%2e/index.html")
    assert traversal_res.status_code in (400, 404)
