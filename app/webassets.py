"""The cabinet's files: versioned by their content, cached for good, gzipped.

Every `/static/…?v=…` and `/icons/…?v=…` link in the cabinet's pages and scripts is rewritten to `?v=<hash of that
file>` when the page or script is served. A file asked for with its current hash is cached by the browser for a year
(`immutable`); after a deploy the hash changes, the links change with it, and the new version is picked up at once —
nobody has to bump `?v=` by hand, and nobody is left on «старый лк до обновлений».

The pages themselves (index.html, connect.html) are never cached: they are tiny and carry the fresh links.
Subscription keys and tokens never go through here: /api/connect and /api/me stay `no-store`.

webapp/ is mounted into the container, so `git pull` changes files under a running server: every cached rendering
remembers the size and mtime of each file it was built from and is rebuilt when one of them changes.
"""
from __future__ import annotations

import gzip
import hashlib
import os
import re
from pathlib import Path

from aiohttp import web

WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"

IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"
# Pictures and animations linked without ?v=: an hour fresh, then shown from cache while the new copy loads.
LOOSE = "public, max-age=3600, stale-while-revalidate=604800"
NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0", "Pragma": "no-cache"}

# Files whose links to other files are rewritten (only the cabinet's own text files, never uploads).
_RENDERED = {".js", ".css", ".html"}
_COMPRESSIBLE = {".js", ".css", ".html", ".json", ".svg", ".txt", ".map"}
_REF = re.compile(r"/(static|icons)/([\w./-]+?\.[a-z0-9]+)\?v=[\w.-]+")
_MIN_GZIP = 1024

_cache: dict[Path, tuple[tuple, bytes, bytes | None, str]] = {}


def _stamp(path: Path) -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _resolve(kind: str, rel: str) -> Path | None:
    base = WEBAPP_DIR if kind == "static" else WEBAPP_DIR / "icons"
    path = (base / rel).resolve()
    if base.resolve() not in path.parents or not path.is_file():
        return None
    return path


def _rendered(path: Path) -> bool:
    return path.suffix in _RENDERED and path.parent == WEBAPP_DIR.resolve()


def _build(path: Path, seen: frozenset[Path]) -> tuple[tuple, bytes, bytes | None, str]:
    """(stamps of every file it was built from, body, gzipped body or None, version)."""
    hit = _cache.get(path)
    if hit and all(_stamp(Path(s[0])) == s for s in hit[0]):
        return hit
    stamps = [_stamp(path)]
    if not _rendered(path):
        # Pictures and animations: only their version is needed, the body is served by aiohttp from disk.
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        entry = (tuple(s for s in stamps if s), b"", None, digest.hexdigest()[:12])
        _cache[path] = entry
        return entry
    raw = path.read_bytes()
    text = raw.decode("utf-8")

    def sub(m: re.Match) -> str:
        dep = _resolve(m.group(1), m.group(2))
        if dep is None or dep in seen:
            return m.group(0)
        dep_stamps, _body, _gz, ver = _build(dep, seen | {path})
        stamps.extend(dep_stamps)
        return f"/{m.group(1)}/{m.group(2)}?v={ver}"

    raw = _REF.sub(sub, text).encode("utf-8")
    ver = hashlib.sha256(raw).hexdigest()[:12]
    gz = gzip.compress(raw, 6, mtime=0) if path.suffix in _COMPRESSIBLE and len(raw) >= _MIN_GZIP else None
    entry = (tuple(dict.fromkeys(s for s in stamps if s)), raw, gz, ver)
    _cache[path] = entry
    return entry


def version(kind: str, rel: str) -> str:
    """The current ?v= of /static/<rel> or /icons/<rel> ("" when there is no such file)."""
    path = _resolve(kind, rel)
    return _build(path, frozenset())[3] if path else ""


def _wants_gzip(request: web.Request) -> bool:
    return "gzip" in request.headers.get("Accept-Encoding", "").lower()


def _content_type(path: Path) -> str:
    return {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json",
            ".svg": "image/svg+xml"}.get(path.suffix, "application/octet-stream")


def respond(request: web.Request, path: Path, cache_control: str | dict | None = None) -> web.Response:
    """A rendered file: links rewritten, gzipped when the browser takes it, ETag = its version."""
    _stamps, body, gz, ver = _build(path, frozenset())
    etag = f'"{ver}"'
    if isinstance(cache_control, dict):
        headers = dict(cache_control)
    else:
        wanted = request.query.get("v")
        headers = {"Cache-Control": cache_control or (IMMUTABLE if wanted == ver else REVALIDATE)}
    headers["ETag"] = etag
    headers["Vary"] = "Accept-Encoding"
    if etag in request.headers.get("If-None-Match", "") and "no-store" not in headers.get("Cache-Control", ""):
        return web.Response(status=304, headers=headers)
    if gz is not None and _wants_gzip(request):
        headers["Content-Encoding"] = "gzip"
        body = gz
    return web.Response(body=body, headers=headers, content_type=_content_type(path),
                        charset="utf-8" if path.suffix in _COMPRESSIBLE else None)


def page(request: web.Request, name: str, extra: dict | None = None) -> web.Response:
    """index.html / connect.html: never cached, always with today's links."""
    return respond(request, (WEBAPP_DIR / name).resolve(), {**NO_STORE, **(extra or {})})


async def static_text(request: web.Request) -> web.StreamResponse:
    """/static/<name>.js|.css: the cabinet's scripts and styles, rendered and versioned."""
    path = _resolve("static", request.match_info["name"])
    if path is None or not _rendered(path):
        raise web.HTTPNotFound()
    return respond(request, path)


@web.middleware
async def cache_middleware(request: web.Request, handler):
    """Cache-Control for /static and /icons served by aiohttp's own static handler; gzip for big JSON from /api."""
    resp = await handler(request)
    p = request.path
    if p.startswith(("/static/", "/icons/")) and resp.status in (200, 206, 304) and "Cache-Control" not in resp.headers:
        kind, _, rel = p[1:].partition("/")
        current = version(kind, rel)
        if not current:
            return resp   # no such file: aiohttp answers 404 when it sends the response, uncached
        wanted = request.query.get("v")
        ext = os.path.splitext(rel)[1].lower()
        if wanted and wanted == current:
            resp.headers["Cache-Control"] = IMMUTABLE
        elif ext in _RENDERED or wanted:
            resp.headers["Cache-Control"] = REVALIDATE
        else:
            resp.headers["Cache-Control"] = LOOSE
        if ext in _COMPRESSIBLE and resp.status == 200 and _wants_gzip(request) and not resp.prepared:
            resp.enable_compression(web.ContentCoding.gzip)
    elif p.startswith("/api/") and isinstance(resp, web.Response) and not resp.prepared and resp.body is not None \
            and len(resp.body) >= _MIN_GZIP and _wants_gzip(request) and "Content-Encoding" not in resp.headers:
        resp.enable_compression(web.ContentCoding.gzip)
    return resp
