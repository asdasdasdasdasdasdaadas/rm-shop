"""The cabinet's files are versioned by content, cached for good and gzipped; pages and keys are never cached.
/api/me does not wait on Telegram or the panel longer than a moment."""
import asyncio
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import web as aioweb
from aiohttp.test_utils import TestClient, TestServer

from app import web, webassets

ROOT = Path(__file__).resolve().parent.parent


class _Site(unittest.IsolatedAsyncioTestCase):
    """A copy of webapp/ (index, connect, cab.js, cab.css, frog.js, an icon) served the way build_web_app serves it."""

    async def asyncSetUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "icons").mkdir()
        for name in ("index.html", "connect.html", "cab.css", "frog.js"):
            shutil.copy(ROOT / "webapp" / name, self.dir / name)
        (self.dir / "cab.js").write_text(
            'const f = "/static/frog.js?v=11"; const l = "/icons/lottie-light.min.js?v=5.12.2";\n' + "x();\n" * 400,
            encoding="utf-8")
        (self.dir / "icons" / "lottie-light.min.js").write_text("lottie();\n" * 300, encoding="utf-8")
        (self.dir / "icons" / "a.png").write_bytes(b"\x89PNG" + b"0" * 100)
        self.patch = patch.object(webassets, "WEBAPP_DIR", self.dir)
        self.patch.start()
        webassets._cache.clear()
        app = aioweb.Application(middlewares=[webassets.cache_middleware])
        app.router.add_get("/", web.index)
        app.router.add_get("/connect", web.webapp_connect)
        app.router.add_get(r"/static/{name:[\w.-]+\.(?:js|css)}", webassets.static_text)
        app.router.add_static("/static", self.dir)
        app.router.add_static("/icons", self.dir / "icons")
        async def big(_r):
            return aioweb.json_response({"x": "y" * 5000})

        app.router.add_get("/api/big", big)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.patch.stop()
        webassets._cache.clear()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def get(self, path, **headers):
        resp = await self.client.get(path, headers=headers)
        body = await resp.read()
        return resp, body

    def links(self, html: str) -> dict:
        return dict(re.findall(r"/static/(cab\.(?:js|css))\?v=(\w+)", html))


class VersionTest(_Site):
    async def test_index_links_the_current_versions_and_is_never_cached(self):
        resp, body = await self.get("/")
        self.assertIn("no-store", resp.headers["Cache-Control"])
        links = self.links(body.decode())
        self.assertEqual(links["cab.js"], webassets.version("static", "cab.js"))
        self.assertEqual(links["cab.css"], webassets.version("static", "cab.css"))
        self.assertNotIn("?v=97", body.decode())

    async def test_the_current_version_is_cached_for_good_any_other_is_revalidated(self):
        v = webassets.version("static", "cab.js")
        resp, _ = await self.get(f"/static/cab.js?v={v}")
        self.assertEqual(resp.headers["Cache-Control"], webassets.IMMUTABLE)
        old, _ = await self.get("/static/cab.js?v=97")
        self.assertEqual(old.headers["Cache-Control"], "no-cache")
        again = await self.client.get(f"/static/cab.js?v={v}", headers={"If-None-Match": resp.headers["ETag"]})
        self.assertEqual(again.status, 304)

    async def test_links_inside_scripts_follow_the_files(self):
        _, body = await self.get("/static/cab.js")
        text = body.decode()
        self.assertIn(f'/static/frog.js?v={webassets.version("static", "frog.js")}', text)
        self.assertIn(f'/icons/lottie-light.min.js?v={webassets.version("icons", "lottie-light.min.js")}', text)
        icon, _ = await self.get(f'/icons/lottie-light.min.js?v={webassets.version("icons", "lottie-light.min.js")}')
        self.assertEqual(icon.headers["Cache-Control"], webassets.IMMUTABLE)

    async def test_a_deploy_changes_the_links_without_a_restart(self):
        _, before = await self.get("/")
        frog_before = webassets.version("static", "frog.js")
        cab_before = self.links(before.decode())["cab.js"]
        time.sleep(0.01)
        (self.dir / "frog.js").write_text("frog(2);\n", encoding="utf-8")   # only frog.js changed
        _, after = await self.get("/")
        self.assertNotEqual(webassets.version("static", "frog.js"), frog_before)
        # cab.js links frog.js by its version, so cab.js got a new version too, and index links it.
        self.assertNotEqual(self.links(after.decode())["cab.js"], cab_before)

    async def test_gzip_when_the_browser_takes_it(self):
        resp, body = await self.get("/static/cab.js", **{"Accept-Encoding": "gzip"})
        self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
        self.assertIn(b"x();", body)   # the test client unpacks it
        plain, _raw = await self.get("/static/cab.js", **{"Accept-Encoding": "identity"})
        self.assertIsNone(plain.headers.get("Content-Encoding"))
        api = await self.client.get("/api/big", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(api.headers.get("Content-Encoding"), "gzip")
        self.assertIn(b"yyyy", await api.read())

    async def test_loose_pictures_are_cached_for_an_hour_and_misses_are_not(self):
        resp, _ = await self.get("/icons/a.png")
        self.assertEqual(resp.headers["Cache-Control"], webassets.LOOSE)
        missing, _ = await self.get("/icons/nope.png")
        self.assertEqual(missing.status, 404)
        self.assertNotIn("Cache-Control", missing.headers)

    async def test_nothing_outside_webapp(self):
        for path in ("/static/..%2Fsecret.js", "/static/icons%2F..%2F..%2Fx.js"):
            resp, _ = await self.get(path)
            self.assertEqual(resp.status, 404, path)
        self.assertEqual(webassets.version("static", "../app/config.py"), "")

    async def test_connect_page_stays_uncached_without_referrer_and_shares_the_cabinet_css(self):
        resp, body = await self.get("/connect")
        self.assertIn("no-store", resp.headers["Cache-Control"])
        self.assertEqual(resp.headers["Referrer-Policy"], "no-referrer")
        _, index = await self.get("/")
        self.assertEqual(self.links(body.decode())["cab.css"], self.links(index.decode())["cab.css"])


class RealFilesTest(unittest.TestCase):
    def test_frog_and_cabinet_load_lottie_by_the_same_link(self):
        # Two different links meant two downloads of the 170 KB library.
        cab = (ROOT / "webapp" / "cab.js").read_text(encoding="utf-8")
        frog = (ROOT / "webapp" / "frog.js").read_text(encoding="utf-8")
        cab_links = set(re.findall(r"/icons/lottie-light\.min\.js[^\"']*", cab))
        frog_links = set(re.findall(r"/icons/lottie-light\.min\.js[^\"']*", frog))
        self.assertEqual(cab_links, frog_links)
        self.assertTrue(all("?v=" in x for x in cab_links))

    def test_the_kept_cabinet_has_no_keys(self):
        # The cabinet keeps the last /api/me in localStorage without keys, connect links, payment links or tokens.
        cab = (ROOT / "webapp" / "cab.js").read_text(encoding="utf-8")
        m = re.search(r"const SECRET = /(.+?)/i;", cab)
        self.assertIsNotNone(m)
        secret = re.compile(m.group(1), re.I)
        for key in ("subscription_url", "connect_url", "pay_url", "token", "lk_token"):
            self.assertTrue(secret.search(key), key)
        for key in ("balance_rub", "devices", "title", "user", "invite_url"):
            self.assertFalse(secret.search(key), key)
        self.assertIn("JSON.stringify({ owner, at: Date.now(), me: strip(data) })", cab)


class OutsideBudgetTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        web._photo_cache.clear()
        web._avatar_inflight.clear()

    async def test_a_slow_task_is_not_waited_for_but_finishes(self):
        done = []

        async def slow():
            await asyncio.sleep(0.2)
            done.append(1)
            return "late"

        task = web._background(slow())
        started = time.monotonic()
        self.assertEqual(await web._within(task, "default", budget=0.05), "default")
        self.assertLess(time.monotonic() - started, 0.15)
        await task
        self.assertEqual(done, [1])

    async def test_avatar_first_time_waits_a_moment_then_old_one_is_shown_while_asking(self):
        photos = SimpleNamespace(total_count=1, photos=[[SimpleNamespace(file_id="F1")]])

        async def slow_photos(*_a, **_k):
            await asyncio.sleep(0.2)
            return photos

        bot = SimpleNamespace(get_user_profile_photos=slow_photos)
        with patch.object(web, "_OUTSIDE_BUDGET", 0.05):
            self.assertEqual(await web._avatar_url(bot, 5), "")          # Telegram is slow: no wait
            await asyncio.sleep(0.25)
            self.assertIn("f=F1", await web._avatar_url(bot, 5))        # it came in the background
            web._photo_cache[5] = (time.monotonic() - web._PHOTO_TTL - 1, "/old")
            started = time.monotonic()
            self.assertEqual(await web._avatar_url(bot, 5), "/old")     # stale: shown at once, refreshed behind
            self.assertLess(time.monotonic() - started, 0.05)
            await asyncio.sleep(0.25)
            self.assertIn("f=F1", web._photo_cache[5][1])

    async def test_legal_footers_are_hidden_in_the_background_once_at_a_time(self):
        gate = asyncio.Event()
        calls = []

        async def hide(_bot, telegram_id):
            calls.append(telegram_id)
            await gate.wait()

        with patch("app.legal_notice.hide_legal_messages", hide):
            web._hide_legal_later(None, 7)
            web._hide_legal_later(None, 7)
            await asyncio.sleep(0)
            self.assertEqual(calls, [7])
            gate.set()
            await asyncio.sleep(0.01)
            self.assertNotIn(7, web._legal_inflight)


if __name__ == "__main__":
    unittest.main()
