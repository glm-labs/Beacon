"""Static files are cached per release, gzipped, and pages stay hidden until routed."""

import gzip
import re
from pathlib import Path

from app.static_assets import LONG_CACHE_SECONDS, compute_asset_version


ASSET = "/static/js/core/api.js"


def _version(app):
    return app.config["ASSET_VERSION"]


def test_asset_version_follows_the_file_contents(tmp_path):
    (tmp_path / "a.js").write_text("one")
    first = compute_asset_version(str(tmp_path))

    (tmp_path / "a.js").write_text("two")
    compute_asset_version.cache_clear()
    second = compute_asset_version(str(tmp_path))

    compute_asset_version.cache_clear()
    assert compute_asset_version(str(tmp_path)) == second
    assert first != second
    assert re.fullmatch(r"[0-9a-f]{12}", second)


def test_app_shell_links_every_asset_with_the_current_version(app, client, admin_headers):
    response = client.get("/profile", headers=admin_headers)
    html = response.get_data(as_text=True)
    version = _version(app)

    urls = re.findall(r'(?:src|href)="(/static/[^"]+)"', html)

    assert response.status_code == 200
    assert len(urls) > 40
    assert all(url.endswith(f"v={version}") for url in urls), [u for u in urls if not u.endswith(version)]


def test_current_version_is_cached_for_a_year(app, client):
    response = client.get(f"{ASSET}?v={_version(app)}")

    assert response.status_code == 200
    cache = response.cache_control
    assert cache.max_age == LONG_CACHE_SECONDS
    assert cache.public is True
    assert cache.immutable is True
    assert not cache.no_cache


def test_unversioned_or_old_versions_are_revalidated(client):
    for url in (ASSET, f"{ASSET}?v=000000000000"):
        response = client.get(url)
        assert response.status_code == 200
        assert response.cache_control.no_cache
        assert response.cache_control.max_age is None


def test_static_file_is_gzipped_for_a_client_that_accepts_it(app, client):
    original = Path(app.static_folder, "js/core/api.js").read_bytes()

    response = client.get(f"{ASSET}?v={_version(app)}", headers={"Accept-Encoding": "gzip, br"})

    assert response.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in response.vary
    assert gzip.decompress(response.get_data()) == original
    assert int(response.headers["Content-Length"]) == len(response.get_data())
    etag, weak = response.get_etag()
    assert etag and weak


def test_gzipped_file_still_revalidates_to_304(client):
    first = client.get(ASSET, headers={"Accept-Encoding": "gzip"})

    second = client.get(
        ASSET,
        headers={"Accept-Encoding": "gzip", "If-None-Match": first.headers["ETag"]},
    )

    assert second.status_code == 304


def test_no_gzip_without_accept_encoding(client):
    response = client.get(ASSET)

    assert "Content-Encoding" not in response.headers
    assert "Accept-Encoding" in response.vary


def test_app_shell_is_gzipped(client, admin_headers):
    response = client.get("/profile", headers={**admin_headers, "Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert response.headers["Content-Encoding"] == "gzip"
    assert b"view-profile" in gzip.decompress(response.get_data())


def test_api_responses_are_not_gzipped(client, admin_headers):
    response = client.get("/api/profile", headers={**admin_headers, "Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "Content-Encoding" not in response.headers


def test_pages_stay_hidden_until_the_router_shows_one(app):
    css = Path(app.static_folder, "css/material.css").read_text()

    assert re.search(r"body\.md-theme \.view:not\(\.view-visible\)\s*\{\s*display:\s*none;", css)
