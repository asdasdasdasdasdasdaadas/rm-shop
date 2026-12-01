from __future__ import annotations

import re
from typing import Any

from app.config import shop_overlay

PLATFORMS = ("ios", "macos", "appletv", "android", "androidtv", "windows")
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,23}$")
KNOWN_ICONS = {"incy", "happ", "v2rayng", "v2rayn", "karing", "rabbithole"}
# Our own Android app: installed from this site (app/android_dl.py), offered before every other app on Android.
OWN_APP = "frogvpn"
OWN_APK = "/android/FrogVPN.apk"


def default_icon_for(app_id: str) -> str:
    if app_id == OWN_APP:
        return "/icons/frog.png"
    if app_id in KNOWN_ICONS:
        return f"/icons/{app_id}.png"
    return ""


def _clean_icon(value: Any, app_id: str) -> str:
    text = str(value or "").strip()
    if not text:
        return default_icon_for(app_id)
    if text.startswith("http://") or text.startswith("https://"):
        if len(text) > 500:
            raise ValueError(f"{app_id}: ссылка на иконку слишком длинная")
        return text
    if text.startswith("/icons/") or text.startswith("/static/icons/"):
        if len(text) > 200:
            raise ValueError(f"{app_id}: путь иконки слишком длинный")
        return text
    raise ValueError(f"{app_id}: иконка — http(s) или путь /icons/имя.png")

INCY_APPLE = "https://apps.apple.com/app/id6756943388"
INCY_PLAY = "https://play.google.com/store/apps/details?id=llc.itdev.incy"
INCY_APK = "https://github.com/INCY-DEV/incy-platforms/releases/download/latest/Incy.apk"
HAPP_APPLE = "https://apps.apple.com/app/id6504287215"
HAPP_TV = "https://apps.apple.com/app/id6748297274"
HAPP_APK = "https://github.com/Happ-proxy/happ-android/releases/latest/download/Happ.apk"

DEFAULT_VPN_APPS: list[dict[str, Any]] = [
    {
        "id": OWN_APP,
        "name": "Лягушка VPN",
        "mark": "🐸",
        "icon": "/icons/frog.png",
        # The app's own one-tap import (frog-vpn-android data/SubLink.kt), the same shape as Happ's.
        "deep_link": "frogvpn://add/{url}",
        "platforms": ["android"],
        # Not in a store: the APK from this site. A path, so it follows whatever domain the cabinet is on.
        "stores": {"android": OWN_APK},
    },
    {
        "id": "incy",
        "name": "Incy",
        "mark": "IN",
        "icon": "/icons/incy.png",
        # docs.incy.cc/en/deep-links: ://import/{data} on every platform, Android included.
        "deep_link": "incy://import/{url}",
        "platforms": ["ios", "macos", "appletv", "android", "androidtv"],
        # Google Play and the APK as github.com/INCY-DEV/incy-platforms lists them (checked 2026-11-24).
        "stores": {
            "ios": INCY_APPLE,
            "macos": INCY_APPLE,
            "appletv": INCY_APPLE,
            "android": INCY_PLAY,
            "androidtv": INCY_PLAY,
        },
        "direct": {"android": INCY_APK},
    },
    {
        "id": "happ",
        "name": "Happ",
        "mark": "H",
        "icon": "/icons/happ.png",
        "deep_link": "happ://add/{url}",
        "platforms": ["ios", "macos", "appletv", "android", "androidtv", "windows"],
        "stores": {
            # Apple TV has its own Happ app (happ.su); the Russian-store listing happ.su also links is gone everywhere.
            "ios": HAPP_APPLE,
            "macos": HAPP_APPLE,
            "appletv": HAPP_TV,
            "android": "https://play.google.com/store/apps/details?id=com.happproxy",
            "androidtv": "https://play.google.com/store/apps/details?id=com.happproxy",
            "windows": "https://github.com/Happ-proxy/happ-desktop/releases",
        },
        # The APK straight from Happ's GitHub releases: for phones without Google Play or where it does not open.
        "direct": {"android": HAPP_APK},
    },
    {
        "id": "rabbithole",
        "name": "RabbitHole",
        "mark": "RH",
        "icon": "/icons/rabbithole.png",
        # rabbit-hole-1.gitbook.io/rabbit-hole-docs/for-devs/deep-links-and-user-flow: the URL goes after the prefix as is.
        "deep_link": "rabbithole://add/{url}",
        "platforms": ["ios", "macos", "appletv"],
        "stores": {
            "ios": "https://apps.apple.com/app/rabbithole-vpn-client/id6683309629",
            "macos": "https://apps.apple.com/app/rabbithole-vpn-client/id6683309629",
            "appletv": "https://apps.apple.com/app/rabbithole-vpn-client/id6683309629",
        },
    },
    {
        "id": "karing",
        "name": "Karing",
        "mark": "KA",
        "icon": "/icons/karing.png",
        # Karing's own scheme takes the subscription URL percent-encoded (karing.app/en/provider-faq).
        "deep_link": "karing://install-config?url={enc}",
        # Not offered on Android: it is not on Google Play, and a «Karing VPN» there is someone else's VPN.
        "platforms": ["ios", "macos", "appletv", "windows"],
        # karing.pro/faq/karing-download: one App Store listing for iPhone, Mac and Apple TV; Android and
        # Windows only from GitHub releases. Not on Google Play (checked 2026-11-15).
        "stores": {
            "ios": "https://apps.apple.com/app/id6472431552",
            "appletv": "https://apps.apple.com/app/id6472431552",
            "macos": "https://apps.apple.com/app/id6472431552",
            "windows": "https://github.com/KaringX/karing/releases/latest",
        },
    },
    {
        "id": "v2rayng",
        "name": "v2rayNG",
        "mark": "v2",
        "icon": "/icons/v2rayng.png",
        "deep_link": "v2rayng://install-sub?url={enc}",
        "platforms": ["android", "androidtv"],
        "stores": {
            "android": "https://play.google.com/store/apps/details?id=com.v2ray.ang",
            "androidtv": "https://play.google.com/store/apps/details?id=com.v2ray.ang",
        },
    },
    {
        "id": "v2rayn",
        "name": "v2rayN",
        "mark": "v2",
        "icon": "/icons/v2rayn.png",
        "deep_link": "",
        "platforms": ["windows"],
        "stores": {
            "windows": "https://github.com/2dust/v2rayN/releases",
        },
    },
]


def _clean_guide(value: Any, app_id: str) -> str:
    """Link to an install guide (article or video) shown as «Как установить» in the cabinet."""
    text = str(value or "").strip()
    if not text:
        return ""
    if not (text.startswith("http://") or text.startswith("https://")):
        raise ValueError(f"{app_id}: ссылка «Как установить» должна начинаться с http(s)")
    if len(text) > 500:
        raise ValueError(f"{app_id}: ссылка «Как установить» слишком длинная")
    return text


def _clean_url(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    # A path on this site (our own APK): no other site's address can hide in it.
    if text.startswith("/") and not text.startswith("//") and "\\" not in text and len(text) <= 200:
        return text
    if not (text.startswith("http://") or text.startswith("https://")):
        raise ValueError("Ссылка магазина должна начинаться с http(s)")
    if len(text) > 500:
        raise ValueError("Ссылка магазина слишком длинная")
    return text


def validate_vpn_apps(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return [dict(x) for x in DEFAULT_VPN_APPS]
    if not isinstance(raw, list):
        raise ValueError("Список приложений задан неверно")
    if not raw:
        raise ValueError("Нужно хотя бы одно приложение")
    if len(raw) > 20:
        raise ValueError("Не больше 20 приложений")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Приложение {i}: неверный формат")
        app_id = str(item.get("id") or "").strip().lower()
        if not _ID_RE.match(app_id):
            raise ValueError(f"Приложение {i}: id латиницей, с буквы, до 24 символов")
        if app_id in seen:
            raise ValueError(f"Повторяется id: {app_id}")
        seen.add(app_id)
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 40:
            raise ValueError(f"{app_id}: название от 1 до 40 символов")
        mark = str(item.get("mark") or "").strip() or name[:2].upper()
        if len(mark) > 4:
            raise ValueError(f"{app_id}: значок до 4 символов")
        deep = str(item.get("deep_link") or "").strip()
        if len(deep) > 200:
            raise ValueError(f"{app_id}: шаблон ссылки слишком длинный")
        if deep and "{url}" not in deep and "{enc}" not in deep:
            raise ValueError(f"{app_id}: в шаблоне нужен {{url}} или {{enc}}")
        plats_raw = item.get("platforms") or []
        if not isinstance(plats_raw, list):
            raise ValueError(f"{app_id}: платформы заданы неверно")
        platforms = []
        for p in plats_raw:
            key = str(p or "").strip()
            if key in PLATFORMS and key not in platforms:
                platforms.append(key)
        if not platforms:
            raise ValueError(f"{app_id}: выберите хотя бы одну платформу")
        stores_raw = item.get("stores") or {}
        if not isinstance(stores_raw, dict):
            raise ValueError(f"{app_id}: ссылки магазинов заданы неверно")
        stores = {}
        for p in platforms:
            url = _clean_url(stores_raw.get(p))
            if url:
                stores[p] = url
        # A direct download besides the store (Happ's APK). A list saved before it existed has no «direct»:
        # the built-in app's own link is used then.
        direct_raw = item.get("direct")
        if not isinstance(direct_raw, dict):
            direct_raw = next((x.get("direct") or {} for x in DEFAULT_VPN_APPS if x["id"] == app_id), {})
        direct = {}
        for p in platforms:
            url = _clean_url(direct_raw.get(p))
            if url:
                direct[p] = url
        out.append(
            {
                "id": app_id,
                "name": name,
                "mark": mark,
                "icon": _clean_icon(item.get("icon"), app_id),
                "deep_link": deep,
                "platforms": platforms,
                "stores": stores,
                **({"direct": direct} if direct else {}),
                "guide": _clean_guide(item.get("guide"), app_id),
                **({"hidden": True} if item.get("hidden") is True else {}),
            }
        )
    return out


def default_ids() -> list[str]:
    return [x["id"] for x in DEFAULT_VPN_APPS]


def admin_vpn_apps() -> list[dict[str, Any]]:
    """The list as the admin sees it: the saved order, and every built-in app is always there.

    A built-in app is never dropped by a save (a tab opened before it existed sends a list without it);
    the admin hides it with «hidden» instead. Own apps the admin added can be deleted.
    """
    raw = shop_overlay().get("vpn_apps")
    try:
        apps = validate_vpn_apps(raw) if raw else [dict(x) for x in DEFAULT_VPN_APPS]
    except ValueError:
        apps = [dict(x) for x in DEFAULT_VPN_APPS]
    have = {a["id"] for a in apps}
    missing = [dict(x) for x in DEFAULT_VPN_APPS if x["id"] not in have]
    # Our own app comes first even in a list saved before it existed; the other new ones go to the end.
    return [x for x in missing if x["id"] == OWN_APP] + apps + [x for x in missing if x["id"] != OWN_APP]


def public_vpn_apps() -> list[dict[str, Any]]:
    """What the cabinet offers: the admin's list without the hidden apps."""
    return [a for a in admin_vpn_apps() if not a.get("hidden")]


# Fixes for lists saved before 2026-11-24, checked against the apps' own sites: Happ on Apple TV is
# a separate app, and Incy has Android (Google Play and an APK). Only the exact old value is replaced,
# so a link the admin set by hand stays.


def fix_saved_links(apps: list) -> bool:
    """Bring a saved list's known-wrong links up to date; True when something changed."""
    changed = False
    for app in apps if isinstance(apps, list) else []:
        if not isinstance(app, dict):
            continue
        aid = app.get("id")
        stores = app.get("stores") if isinstance(app.get("stores"), dict) else None
        if stores is None:
            continue
        for plat, url in list(stores.items()):
            new = HAPP_TV if (aid, plat, url) == ("happ", "appletv", HAPP_APPLE) else None
            if new and new != url:
                stores[plat] = new
                changed = True
        if aid == "incy" and isinstance(app.get("platforms"), list) and "android" not in app["platforms"]:
            app["platforms"] += ["android", "androidtv"]
            stores.setdefault("android", INCY_PLAY)
            stores.setdefault("androidtv", INCY_PLAY)
            direct = app.get("direct") if isinstance(app.get("direct"), dict) else {}
            direct.setdefault("android", INCY_APK)
            app["direct"] = direct
            changed = True
    return changed
