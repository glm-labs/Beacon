"""Static assets: let browsers keep them per release, and gzip them.

Every page loads about 80 JS and CSS files. Served with Flask's default
`Cache-Control: no-cache`, the browser asked the server about each of them on
every visit, and got them uncompressed. Over a 70 ms link that took about
2.5 s before the page could even start, also when nothing had changed.

- ASSET_VERSION is a hash of the files under app/static. It changes exactly
  when an asset changes and is the same in every worker and replica of one
  image. url_for('static', ...) adds it as `?v=...`, and a request carrying
  the current version gets `Cache-Control: public, max-age=31536000,
  immutable`: the browser asks nothing until the next release, which has new
  URLs, so an old script never runs against a new page. A request without
  `v` (a URL built in JavaScript) or with an old one keeps no-cache.
- Static files and the HTML app shell are gzipped for clients that accept
  it. API responses are not: compressing responses that mix secrets with
  text an attacker can influence is what BREACH exploits, and most are small.
- Static requests skip the database connection every other request opens.
"""

import gzip
import hashlib
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from threading import Lock

from flask import request


LONG_CACHE_SECONDS = 365 * 24 * 60 * 60

COMPRESSED_ENDPOINTS = frozenset({"static", "pages.app_page"})
COMPRESSIBLE_MIMETYPES = frozenset({
    "application/javascript",
    "application/json",
    "application/manifest+json",
    "image/svg+xml",
    "text/css",
    "text/html",
    "text/javascript",
    "text/plain",
})
MIN_COMPRESS_BYTES = 1024
GZIP_LEVEL = 6

# Compressed static files by (path, ETag), so a file is gzipped once per
# release and not on every first visit.
_GZIP_CACHE_LIMIT = 256
_gzip_cache = OrderedDict()
_gzip_cache_lock = Lock()


@lru_cache(maxsize=8)
def compute_asset_version(static_folder):
    """Return a short hash over the names and contents of the static files."""
    root = Path(static_folder)
    digest = hashlib.sha256()

    if root.is_dir():
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")

    return digest.hexdigest()[:12]


def _cached_gzip(key, data):
    if key is None:
        return gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0)

    with _gzip_cache_lock:
        cached = _gzip_cache.get(key)
        if cached is not None:
            _gzip_cache.move_to_end(key)
            return cached

    compressed = gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0)

    with _gzip_cache_lock:
        _gzip_cache[key] = compressed
        while len(_gzip_cache) > _GZIP_CACHE_LIMIT:
            _gzip_cache.popitem(last=False)

    return compressed


def _accepts_gzip():
    return request.accept_encodings["gzip"] > 0


def apply_long_cache(response, asset_version):
    """Cache a static file for a year when it was asked for by the current version."""
    if request.endpoint != "static":
        return response

    if request.args.get("v") != asset_version:
        return response

    if response.status_code not in (200, 304):
        return response

    response.cache_control.no_cache = None
    response.cache_control.public = True
    response.cache_control.max_age = LONG_CACHE_SECONDS
    response.cache_control.immutable = True
    return response


def apply_gzip(response):
    """Gzip a static file or the app shell for a client that accepts gzip."""
    if request.endpoint not in COMPRESSED_ENDPOINTS or request.method != "GET":
        return response

    if response.mimetype not in COMPRESSIBLE_MIMETYPES:
        return response

    response.vary.add("Accept-Encoding")

    if (
        response.status_code != 200
        or response.headers.get("Content-Encoding")
        or "Range" in request.headers
        or not _accepts_gzip()
    ):
        return response

    response.direct_passthrough = False
    data = response.get_data()

    if len(data) < MIN_COMPRESS_BYTES:
        return response

    etag, weak = response.get_etag()
    key = (request.path, etag) if request.endpoint == "static" and etag else None

    response.set_data(_cached_gzip(key, data))
    response.headers["Content-Encoding"] = "gzip"

    # The gzipped body is a different representation of the same file, so
    # its validator is weak (as nginx does). A revalidation sends it back as
    # W/"...", and Werkzeug's weak comparison still answers 304.
    if etag and not weak:
        response.set_etag(etag, weak=True)

    return response


def register_static_assets(flask_app):
    """Version static URLs, cache them per release, gzip text responses."""
    asset_version = compute_asset_version(flask_app.static_folder)
    flask_app.config["ASSET_VERSION"] = asset_version
    flask_app.jinja_env.globals["asset_version"] = asset_version

    @flask_app.url_defaults
    def add_asset_version(endpoint, values):
        if endpoint == "static" and "v" not in values:
            values["v"] = asset_version

    @flask_app.after_request
    def cache_and_compress_static(response):
        response = apply_long_cache(response, asset_version)
        return apply_gzip(response)

    return asset_version
