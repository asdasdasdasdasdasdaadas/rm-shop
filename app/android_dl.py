"""The Android app «Лягушка VPN» installed by a link: /android is the download page, /android/FrogVPN.apk the APK.

The build lives in git, in webapp/android/ (frogvpn.apk + latest.json): the app's tools/release.sh puts it there,
and a push + git pull on the server is the whole deploy (webapp/ is mounted into the container, no rebuild).
latest.json also tells installed apps that a newer version is out.
"""
from __future__ import annotations

import json
import logging

from aiohttp import web

from app.config import ROOT

logger = logging.getLogger("rm-shop.android")
ANDROID_DIR = ROOT / "webapp" / "android"
PAGE = ROOT / "webapp" / "android.html"
APK_TYPE = "application/vnd.android.package-archive"
_NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}


def latest() -> dict | None:
    """What release.sh wrote, or None when no build has been uploaded yet."""
    try:
        info = json.loads((ANDROID_DIR / "latest.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(info, dict) or not (ANDROID_DIR / "frogvpn.apk").is_file():
        return None
    return info


def apk_filename(info: dict | None) -> str:
    name = str((info or {}).get("versionName") or "").strip()
    safe = "".join(ch for ch in name if ch.isalnum() or ch in ".-")
    return f"FrogVPN-{safe}.apk" if safe else "FrogVPN.apk"


async def android_page(_request: web.Request) -> web.StreamResponse:
    return web.FileResponse(PAGE, headers=_NO_STORE)


async def android_apk(_request: web.Request) -> web.StreamResponse:
    info = latest()
    if info is None:
        raise web.HTTPNotFound(text="Сборка ещё не загружена")
    headers = {
        **_NO_STORE,
        "Content-Type": APK_TYPE,
        "Content-Disposition": f'attachment; filename="{apk_filename(info)}"',
        "X-Content-Type-Options": "nosniff",
    }
    return web.FileResponse(ANDROID_DIR / "frogvpn.apk", headers=headers)


async def android_latest(_request: web.Request) -> web.Response:
    info = latest()
    if info is None:
        raise web.HTTPNotFound(text="{}", content_type="application/json")
    keep = {k: info[k] for k in ("versionCode", "versionName", "size", "sha256", "date") if k in info}
    return web.json_response({**keep, "url": "/android", "apk": "/android/FrogVPN.apk"}, headers=_NO_STORE)


def mount_android(app: web.Application) -> None:
    app.router.add_get("/android", android_page)
    app.router.add_get("/android/", android_page)
    app.router.add_get("/android/FrogVPN.apk", android_apk)
    app.router.add_get("/android/latest.json", android_latest)
