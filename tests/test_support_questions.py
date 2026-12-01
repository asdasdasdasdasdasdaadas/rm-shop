import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import support_questions as sq
from app import tickets as core
from app import widgets_more
from app.handlers import tickets


DEVICES = [{"title": "Мой телефон", "platform": "ios"}, {"title": "Ноутбук", "platform": "windows"}]
APPS = [{"name": "Incy"}, {"name": "Happ"}]


def settings(**kw):
    base = dict(admin_id_set={1}, webapp_public_url="https://example.com")
    base.update(kw)
    return SimpleNamespace(**base)


class QuestionsTest(unittest.TestCase):
    def test_own_devices_come_first(self):
        opts = sq.device_options(DEVICES)
        self.assertEqual(opts[:2], ["Мой телефон · iPhone / iPad", "Ноутбук · Windows"])
        self.assertEqual(opts[-1], "Другое")
        self.assertIn("Android", opts)

    def test_summary_takes_only_known_answers(self):
        qs = sq.questions(DEVICES, APPS)
        text = sq.summary("connect", {"what_connect": 1, "device": 0, "app": 0, "since": 99, "pay_method": 0}, qs)
        self.assertIn("Тема: Не подключается", text)
        self.assertIn("Что происходит: Включается, но сайты не открываются", text)
        self.assertIn("Устройство: Мой телефон · iPhone / iPad", text)
        self.assertIn("Приложение: Incy", text)
        self.assertNotIn("С какого времени", text)   # no such option
        self.assertNotIn("Оплата", text)             # not asked for this topic

    def test_unknown_topic_and_junk_give_nothing(self):
        qs = sq.questions()
        self.assertEqual(sq.summary("<b>", {"device": 0}, qs), "")
        self.assertEqual(sq.summary("pay", "junk", qs), "\n\nУточнения:\nТема: Оплата и баланс")
        self.assertNotIn("True", sq.summary("pay", {"pay_method": True}, qs))

    def test_payment_skips_device_and_app(self):
        ids = [q["id"] for q in sq.plan("pay", sq.questions())]
        self.assertEqual(ids, ["pay_method", "pay_when"])


def callback(data, uid=7):
    msg = SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock())
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), message=msg, answer=AsyncMock(),
                           bot=SimpleNamespace(send_message=AsyncMock()))


class BotFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tickets._support_until.clear()
        tickets._flows.clear()
        p = patch.object(sq, "for_user", AsyncMock(return_value=sq.questions(DEVICES, APPS)))
        p.start()
        self.addCleanup(p.stop)

    async def test_questions_then_the_message_carries_the_answers(self):
        cb = callback("support_ticket")
        with patch.object(tickets.db, "has_open_ticket", AsyncMock(return_value=False)):
            await tickets.support_hint(cb)
        markup = cb.message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "sq:t:connect")
        self.assertTrue(tickets.support_open(7))

        step = callback("sq:t:connect")
        await tickets.support_question(step)
        self.assertEqual(step.message.edit_text.await_args.args[0], "Что происходит?")
        for data in ("sq:a:what_connect:0", "sq:a:device:0", "sq:a:app:1", "sq:a:since:2"):
            step = callback(data)
            await tickets.support_question(step)
        self.assertIn("Напишите", step.message.edit_text.await_args.args[0])

        msg = SimpleNamespace(from_user=SimpleNamespace(id=7, is_bot=False, username="u", first_name="U"),
                              text="Не грузит", caption=None, photo=None, video=None, document=None, animation=None,
                              bot=object(), answer=AsyncMock())
        with patch.object(tickets, "receive_user_message", AsyncMock()) as receive, \
                patch.object(tickets.db, "has_open_ticket", AsyncMock(return_value=False)):
            await tickets.ticket_from_chat(msg)
            body = receive.await_args.kwargs["body"]
        self.assertTrue(body.startswith("Не грузит\n\nУточнения:"))
        for part in ("VPN не включается", "Мой телефон", "Happ", "Несколько дней"):
            self.assertIn(part, body)
        self.assertEqual(tickets.pop_answers(7), "")   # only the first message carries them

    async def test_open_dialog_skips_questions(self):
        cb = callback("support_ticket")
        with patch.object(tickets.db, "has_open_ticket", AsyncMock(return_value=True)):
            await tickets.support_hint(cb)
        markup = cb.message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "help_ticket_cancel")
        self.assertNotIn(7, tickets._flows)

    async def test_write_right_away(self):
        with patch.object(tickets.db, "has_open_ticket", AsyncMock(return_value=False)):
            await tickets.support_hint(callback("support_ticket"))
        step = callback("sq:w")
        await tickets.support_question(step)
        self.assertEqual(step.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                         "help_ticket_cancel")
        self.assertTrue(tickets.support_open(7))


class ChannelTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        core._channel_posts.clear()
        widgets_more._replying.clear()

    async def test_new_ticket_goes_to_the_channel_with_reply_button(self):
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)))
        ticket = {"id": 9, "telegram_id": 5, "first_name": "Аня", "username": "anya"}
        with patch.object(core, "_channel", return_value=-1001), \
                patch.object(core, "get_settings", return_value=settings(admin_id_set={1, 2})), \
                patch.object(widgets_more, "send_admin_ticket_widget", AsyncMock()) as card:
            await core._notify_admins(bot, ticket, "Не работает\n\nУточнения:\nТема: Не подключается",
                                      created=True, source="app")
            await core._notify_admins(bot, ticket, "Ещё", created=False, source="bot")
        card.assert_not_awaited()   # not to the admins' private chats
        first, second = bot.send_message.await_args_list
        self.assertEqual(first.args[0], -1001)
        self.assertIn("Новое обращение #9", first.args[1])
        self.assertIn("Уточнения:\nТема: Не подключается", first.args[1])
        buttons = first.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.callback_data for b in buttons], ["tkc:r:9", "tkc:c:9"])
        self.assertEqual(second.kwargs["reply_to_message_id"], 55)   # follow-ups thread under the first post

    async def test_channel_failure_falls_back_to_admins(self):
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("chat not found")))
        ticket = {"id": 9, "telegram_id": 5, "first_name": "Аня"}
        with patch.object(core, "_channel", return_value=-1001), \
                patch.object(core, "get_settings", return_value=settings(admin_id_set={1})), \
                patch.object(widgets_more, "send_admin_ticket_widget", AsyncMock()) as card:
            await core._notify_admins(bot, ticket, "Не работает", created=True, source="bot")
        self.assertEqual(card.await_args.args[1], 1)

    async def test_reply_from_the_channel_goes_through_the_bot_chat(self):
        cb = callback("tkc:r:9", uid=1)
        with patch("app.config.get_settings", return_value=settings()), \
                patch.object(widgets_more, "_ticket", AsyncMock(return_value={"id": 9, "first_name": "Аня",
                                                                               "last_user_body": "Не работает"})):
            await tickets.channel_ticket_action(cb)
        self.assertEqual(widgets_more.reply_target(1), 9)
        self.assertEqual(cb.bot.send_message.await_args.args[0], 1)
        self.assertIn("Не работает", cb.bot.send_message.await_args.args[1])

    async def test_reply_needs_an_admin_and_an_open_private_chat(self):
        stranger = callback("tkc:r:9", uid=42)
        with patch("app.config.get_settings", return_value=settings()):
            await tickets.channel_ticket_action(stranger)
        self.assertTrue(stranger.answer.await_args.kwargs.get("show_alert"))
        self.assertIsNone(widgets_more.reply_target(42))

        cb = callback("tkc:r:9", uid=1)
        cb.bot.send_message.side_effect = RuntimeError("bot was blocked")
        with patch("app.config.get_settings", return_value=settings()), \
                patch.object(widgets_more, "_ticket", AsyncMock(return_value={"id": 9})):
            await tickets.channel_ticket_action(cb)
        self.assertIsNone(widgets_more.reply_target(1))
        self.assertIn("личку", cb.answer.await_args.args[0])

    async def test_answer_is_noted_under_the_post(self):
        core._channel_posts[9] = 55
        bot = SimpleNamespace(send_message=AsyncMock(), get_chat=AsyncMock(return_value=SimpleNamespace(first_name="Оля")))
        ticket = {"id": 9, "telegram_id": 5, "status": "open"}
        with patch.object(core, "_channel", return_value=-1001), \
                patch.object(core.db, "get_ticket", AsyncMock(return_value=ticket)), \
                patch.object(core.db, "add_ticket_message", AsyncMock(return_value={"id": 1})), \
                patch("app.activity.record_soon"):
            await core.receive_admin_reply(bot, 9, "Переустановите приложение", admin_id=1)
        note = bot.send_message.await_args_list[-1]
        self.assertEqual((note.args[0], note.kwargs["reply_to_message_id"]), (-1001, 55))
        self.assertIn("Оля", note.args[1])

    async def test_close_from_the_channel(self):
        cb = callback("tkc:c:9", uid=1)
        with patch("app.config.get_settings", return_value=settings()), \
                patch.object(widgets_more, "_ticket", AsyncMock(return_value={"id": 9})), \
                patch.object(core, "close_ticket", AsyncMock()) as close:
            await tickets.channel_ticket_action(cb)
        close.assert_awaited_once_with(cb.bot, 9)


class CabinetAnswersTest(unittest.IsolatedAsyncioTestCase):
    async def test_ticket_endpoint_adds_the_answers(self):
        from app import web as endpoints

        class Request(dict):
            content_type = "application/json"
            app = {"bot": None}

            async def json(self):
                return {"text": "Помогите", "answers": {"topic": "pay", "a": {"pay_method": 0, "pay_when": 1}}}

        with patch.object(endpoints, "_require_tickets", AsyncMock(return_value=(1, None))), \
                patch("app.db.get_user", AsyncMock(return_value={})), \
                patch("app.db.list_ticket_messages", AsyncMock(return_value=[])), \
                patch("app.db.user_list_tickets", AsyncMock(return_value=[])), \
                patch.object(sq, "for_user", AsyncMock(return_value=sq.questions())), \
                patch.object(core, "receive_user_message", AsyncMock(return_value={"id": 3})) as receive:
            self.assertEqual((await endpoints.api_ticket_send(Request())).status, 200)
        body = receive.await_args.kwargs["body"]
        self.assertIn("Тема: Оплата и баланс", body)
        self.assertIn("Оплата: СБП", body)
        self.assertIn("Когда оплачивали: Сегодня", body)

    async def test_ticket_list_brings_the_questions(self):
        from app import web as endpoints
        with patch.object(endpoints, "_require_tickets", AsyncMock(return_value=(1, None))), \
                patch("app.db.user_list_tickets", AsyncMock(return_value=[])), \
                patch.object(core, "reply_minutes", AsyncMock(return_value=None)), \
                patch.object(sq, "for_user", AsyncMock(return_value=sq.questions(DEVICES, APPS))):
            data = json.loads((await endpoints.api_tickets(SimpleNamespace())).text)
        self.assertEqual(data["questions"]["topics"][0]["id"], "connect")
        device = next(q for q in data["questions"]["questions"] if q["id"] == "device")
        self.assertEqual(device["options"][0], "Мой телефон · iPhone / iPad")


if __name__ == "__main__":
    unittest.main()
