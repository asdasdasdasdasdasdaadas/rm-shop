import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from app import android_dl


class AndroidDownloadTest(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patch = mock.patch.object(android_dl, "ANDROID_DIR", self.dir)
        self.patch.start()
        app = web.Application()
        android_dl.mount_android(app)
        return app

    async def asyncTearDown(self):
        self.patch.stop()
        self.tmp.cleanup()
        await super().asyncTearDown()

    def upload(self, name="1.0.1"):
        (self.dir / "frogvpn.apk").write_bytes(b"PK\x03\x04apk")
        (self.dir / "latest.json").write_text(json.dumps({"versionCode": 2, "versionName": name, "size": 7, "sha256": "ab"}))

    async def test_nothing_uploaded_yet(self):
        self.assertEqual((await self.client.get("/android/FrogVPN.apk")).status, 404)
        self.assertEqual((await self.client.get("/android/latest.json")).status, 404)

    async def test_page(self):
        r = await self.client.get("/android")
        self.assertEqual(r.status, 200)
        self.assertIn("Лягушка VPN", await r.text())

    async def test_apk_is_an_android_package_download(self):
        self.upload()
        r = await self.client.get("/android/FrogVPN.apk")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["Content-Type"], android_dl.APK_TYPE)
        self.assertEqual(r.headers["Content-Disposition"], 'attachment; filename="FrogVPN-1.0.1.apk"')
        self.assertEqual(await r.read(), b"PK\x03\x04apk")

    async def test_latest_for_the_app(self):
        self.upload()
        j = await (await self.client.get("/android/latest.json")).json()
        self.assertEqual(j["versionCode"], 2)
        self.assertEqual(j["url"], "/android")

    def test_filename_is_safe(self):
        self.assertEqual(android_dl.apk_filename({"versionName": '1.0"; x=<y>'}), "FrogVPN-1.0xy.apk")
        self.assertEqual(android_dl.apk_filename(None), "FrogVPN.apk")


if __name__ == "__main__":
    unittest.main()
