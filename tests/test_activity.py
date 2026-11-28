"""«Логи активности» (app/activity.py): what is written from the bot and the panel, and how it is read.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import activity, db

DSN = os.environ.get('TEST_DATABASE_URL')


def msg(text="", **kw):
    base = dict(text=text, caption=None, photo=None, document=None, video=None, voice=None, contact=None)
    base.update(kw)
    return SimpleNamespace(**base)


class DescribeTest(unittest.TestCase):
    def test_bot_messages(self):
        self.assertEqual(activity.describe_message(msg("/start ref_42")), ("command:/start", "Команда /start", {"arg": "ref_42"}))
        self.assertEqual(activity.describe_message(msg("/help@rm_bot"))[0], "command:/help")
        self.assertEqual(activity.describe_message(msg("привет"))[2], {"length": 6})  # the text itself is not kept
        self.assertEqual(activity.describe_message(msg(photo=[1]))[1], "Прислал фото")

    def test_button_text_is_found(self):
        b = SimpleNamespace(text="Пополнить баланс", callback_data="buy")
        cb = SimpleNamespace(data="buy", message=SimpleNamespace(reply_markup=SimpleNamespace(inline_keyboard=[[b]])))
        self.assertEqual(activity._button_text(cb), "Пополнить баланс")
        self.assertEqual(activity._button_text(SimpleNamespace(data="x", message=None)), "")

    def test_admin_requests(self):
        self.assertEqual(activity.admin_title("/admin/api/users/5/balance"), "Изменил баланс")
        self.assertEqual(activity.admin_title("/admin/api/settings/referrals"), "Изменил реферальные настройки")
        self.assertEqual(activity.admin_title("/admin/api/something/new"), "something/new")
        self.assertEqual(activity._target("/admin/api/users/77/grant", {}), 77)
        self.assertEqual(activity._target("/admin/api/broadcast", {"telegram_id": "9"}), 9)
        safe = activity.safe_fields({"amount": 100, "password": "x", "api_key": "k", "text": "hello", "ids": [1, 2, 3]})
        self.assertEqual(safe, {"amount": 100, "ids": 3, "text_length": 5})


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class ActivityDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        p = patch.object(db, '_pool', self.pool)
        p.start()
        self.addCleanup(p.stop)
        await self.pool.execute("INSERT INTO users (telegram_id, username, first_name) VALUES (1, 'nika', 'Ника'), (2, 'max', NULL)")

    async def drain(self):
        await asyncio.gather(*list(activity._tasks))

    async def test_bot_middleware_records_presses_and_commands(self):
        user = SimpleNamespace(id=1, is_bot=False)
        b = SimpleNamespace(text="О сервисе", callback_data="about_service")
        cb = SimpleNamespace(from_user=user, data="about_service",
                             message=SimpleNamespace(reply_markup=SimpleNamespace(inline_keyboard=[[b]])))
        start = SimpleNamespace(from_user=user, chat=SimpleNamespace(type="private"), **vars(msg("/start")))
        text = SimpleNamespace(from_user=user, chat=SimpleNamespace(type="private"), **vars(msg("помогите")))
        mw = activity.ActivityMiddleware()
        seen = []

        async def handler(event, data):
            seen.append(event)
            return "ok"

        with patch.object(activity, "get_settings", return_value=SimpleNamespace(admin_id_set={2}, activity_log_keep_days=90)):
            for ev in (cb, start, text):
                self.assertEqual(await mw(handler, ev, {}), "ok")
        await self.drain()
        self.assertEqual(len(seen), 3)
        rows = await self.pool.fetch("SELECT kind, title, actor FROM activity_log ORDER BY id")
        # A plain message goes to support, which records it itself.
        self.assertEqual([(r["kind"], r["title"]) for r in rows],
                         [("callback:about_service", "Нажал «О сервисе»"), ("command:/start", "Команда /start")])

    async def test_panel_changes_are_recorded_without_secrets(self):
        async def balance(request):
            body = await request.json()  # the handler still reads the body after the middleware
            return web.json_response({"ok": True, "amount": body["amount"]})

        async def stats(_request):
            return web.json_response({"ok": True})

        app = web.Application(middlewares=[activity.admin_activity_middleware])
        app.router.add_post("/admin/api/users/{telegram_id}/balance", balance)
        app.router.add_post("/admin/api/login", stats)
        app.router.add_get("/admin/api/stats", stats)
        async with TestClient(TestServer(app)) as client:
            with patch("app.admin._authed", return_value=True):
                r = await client.post("/admin/api/users/1/balance", json={"amount": 150, "reason": "компенсация"})
                self.assertEqual((await r.json())["amount"], 150)
                await client.get("/admin/api/stats")  # reading changes nothing: not recorded
                await client.post("/admin/api/login", json={"password": "secret"})
        await self.drain()
        rows = [dict(r) for r in await self.pool.fetch("SELECT kind, title, target_id, meta FROM activity_log ORDER BY id")]
        self.assertEqual([(r["kind"], r["title"], r["target_id"]) for r in rows],
                         [("admin:users", "Изменил баланс", 1), ("admin:login", "Вход в панель", None)])
        self.assertNotIn("secret", json.dumps([r["meta"] for r in rows]))
        self.assertEqual(json.loads(rows[0]["meta"])["amount"], 150)

    async def test_listing_joins_cabinet_and_filters(self):
        await activity.record("command:/start", "Команда /start", telegram_id=1)
        await activity.record("support:reply", "Ответил в поддержке", actor="admin", target_id=1)
        await activity.record("callback:buy", "Нажал «Оплатить»", telegram_id=2)
        await db.add_user_event(1, "cab_topup")
        await db.add_user_event(1, "checkout", {"rub": 100, "method": "sbp"})
        await db.add_user_event(1, "bot_buy")  # the bot's own press is already a button row

        everything = await activity.listing()
        self.assertEqual(everything["total"], 5)
        mine = await activity.listing(user="1")  # as the one who acted and as the target
        self.assertEqual(mine["total"], 4)
        self.assertEqual((await activity.listing(user="@MAX"))["total"], 1)
        titles = {i["title"]: i for i in mine["items"]}
        self.assertEqual(titles["Создал счёт"]["detail"], "100 ₽ · СБП")
        self.assertEqual(titles["Открыл пополнение в кабинете"]["group"], "cab")
        self.assertEqual(titles["Команда /start"]["first_name"], "Ника")
        self.assertEqual((await activity.listing(group="admin"))["items"][0]["target_first_name"], "Ника")
        self.assertEqual((await activity.listing(group="pay"))["total"], 1)
        self.assertEqual((await activity.listing(kind="callback:buy"))["total"], 1)
        old = (await activity.listing(order="asc"))["items"][0]
        self.assertEqual(old["kind"], "command:/start")
        for bad in ({"group": "x"}, {"start": "28.11.2026"}, {"order": "up"}):
            with self.assertRaises(ValueError):
                await activity.listing(**bad)

    async def test_old_rows_are_purged(self):
        await activity.record("command:/start", "Команда /start", telegram_id=1)
        await self.pool.execute("UPDATE activity_log SET at = NOW() - INTERVAL '100 days'")
        await activity.record("command:/help", "Команда /help", telegram_id=1)
        self.assertEqual(await activity.purge(90), 1)
        self.assertEqual(await activity.purge(0), 0)
        self.assertEqual(await self.pool.fetchval("SELECT COUNT(*) FROM activity_log"), 1)


if __name__ == "__main__":
    unittest.main()
