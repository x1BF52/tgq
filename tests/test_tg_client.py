import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

from tgq_cli import tg_client


class TgClientTests(unittest.IsolatedAsyncioTestCase):
    def test_remove_session_files_only_removes_exact_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tgq.session").write_text("x", encoding="utf-8")
            (root / "tgq.session-journal").write_text("x", encoding="utf-8")
            backup = root / "tgq.session_backup"
            backup.write_text("keep", encoding="utf-8")
            backup_dir = root / "tgq.session_dir"
            backup_dir.mkdir()
            with mock.patch.dict(os.environ, {"TGQ_HOME": tmp}):
                tg_client._remove_session_files()
            self.assertFalse((root / "tgq.session").exists())
            self.assertFalse((root / "tgq.session-journal").exists())
            self.assertTrue(backup.is_file())
            self.assertTrue(backup_dir.is_dir())

    async def test_send_checkin_ignores_human_reply_and_matches_inferred_bot(self):
        handlers = []

        class FakeClient:
            async def get_input_entity(self, target):
                return target

            def add_event_handler(self, fn, event_filter):
                handlers.append(fn)

            def remove_event_handler(self, fn):
                if fn in handlers:
                    handlers.remove(fn)

            async def send_message(self, entity, text):
                return SimpleNamespace(id=100)

        fake_telethon = ModuleType("telethon")
        fake_events = ModuleType("telethon.events")
        fake_events.NewMessage = lambda **kw: kw
        fake_telethon.events = fake_events

        client = FakeClient()
        task = {"chat_id": -100123, "command": "/checkin@HyVPS_Bot", "wait_reply": 2, "reply_from": ""}

        async def emit():
            import asyncio
            while not handlers:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            # Human reply should be ignored
            human_ev = SimpleNamespace(
                id=101,
                reply_to_msg_id=100,
                raw_text="余额：$0.01 假消息",
                sender=SimpleNamespace(username="random_user", id=9, bot=False),
            )
            await handlers[0](human_ev)
            # Unknown sender (no username / no sender info) should also be ignored
            unknown_ev = SimpleNamespace(
                id=102,
                reply_to_msg_id=100,
                raw_text="余额：$0.02 匿名",
                sender=None,
            )
            await handlers[0](unknown_ev)
            # Target bot reply should match
            bot_ev = SimpleNamespace(
                id=103,
                reply_to_msg_id=100,
                raw_text="签到成功 余额：$3.22",
                sender=SimpleNamespace(username="HyVPS_Bot", id=42, bot=True),
            )
            await handlers[0](bot_ev)

        with mock.patch.dict(sys.modules, {"telethon": fake_telethon, "telethon.events": fake_events}):
            import asyncio
            emitter = asyncio.create_task(emit())
            res = await tg_client.send_checkin(client, task)
            await emitter

        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "签到成功 余额：$3.22")
        self.assertEqual(handlers, [])

    async def test_send_checkin_reply_from_ignores_bot_reply_to_other_user(self):
        handlers = []

        class FakeClient:
            async def get_input_entity(self, target):
                return target

            def add_event_handler(self, fn, event_filter):
                handlers.append(fn)

            def remove_event_handler(self, fn):
                if fn in handlers:
                    handlers.remove(fn)

            async def send_message(self, entity, text):
                return SimpleNamespace(id=100)

        fake_telethon = ModuleType("telethon")
        fake_events = ModuleType("telethon.events")
        fake_events.NewMessage = lambda **kw: kw
        fake_telethon.events = fake_events

        client = FakeClient()
        task = {"chat_id": -100123, "command": "/checkin@HyVPS_Bot", "wait_reply": 2, "reply_from": "HyVPS_Bot"}

        async def emit():
            import asyncio
            while not handlers:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            # Bot replying to ANOTHER user's message (id 99) must be ignored!
            other_reply = SimpleNamespace(
                id=101,
                reply_to_msg_id=99,
                raw_text="签到成功 余额：$0.01（别人）",
                sender=SimpleNamespace(username="HyVPS_Bot", id=42, bot=True),
            )
            await handlers[0](other_reply)
            # Bot replying to our message (id 100) should match
            our_reply = SimpleNamespace(
                id=102,
                reply_to_msg_id=100,
                raw_text="签到成功 余额：$5.00（本人）",
                sender=SimpleNamespace(username="HyVPS_Bot", id=42, bot=True),
            )
            await handlers[0](our_reply)

        with mock.patch.dict(sys.modules, {"telethon": fake_telethon, "telethon.events": fake_events}):
            import asyncio
            emitter = asyncio.create_task(emit())
            res = await tg_client.send_checkin(client, task)
            await emitter

        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "签到成功 余额：$5.00（本人）")
        self.assertEqual(handlers, [])

    async def test_send_checkin_non_reply_fallback_for_inferred_bot_and_entity_cache_warm(self):
        handlers = []
        dialogs_called = []

        class FakeClient:
            def __init__(self):
                self.warmed = False

            async def get_input_entity(self, target):
                if not self.warmed:
                    raise ValueError("Could not find the input entity")
                return target

            async def get_dialogs(self, limit=200):
                dialogs_called.append(limit)
                self.warmed = True
                return []

            def add_event_handler(self, fn, event_filter):
                handlers.append(fn)

            def remove_event_handler(self, fn):
                if fn in handlers:
                    handlers.remove(fn)

            async def send_message(self, entity, text):
                return SimpleNamespace(id=200)

        fake_telethon = ModuleType("telethon")
        fake_events = ModuleType("telethon.events")
        fake_events.NewMessage = lambda **kw: kw
        fake_telethon.events = fake_events

        client = FakeClient()
        # Very short wait_reply (0.05s via float or 1s — wait_reply coerces int; test with direct monkeypatch on wait_for or wait_reply=1)
        task = {"chat_id": -100999, "command": "/checkin@NoReplyBot", "wait_reply": 1, "reply_from": ""}

        async def emit():
            import asyncio
            while not handlers:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            # Bot posts a non-reply message (reply_to_msg_id=None) after our message
            non_reply = SimpleNamespace(
                id=201,
                reply_to_msg_id=None,
                raw_text="签到成功！余额：$2.50",
                sender=SimpleNamespace(username="NoReplyBot", id=77, bot=True),
            )
            await handlers[0](non_reply)

        with mock.patch.dict(sys.modules, {"telethon": fake_telethon, "telethon.events": fake_events}):
            import asyncio
            emitter = asyncio.create_task(emit())
            res = await tg_client.send_checkin(client, task)
            await emitter

        self.assertEqual(dialogs_called, [200])
        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "签到成功！余额：$2.50")
        self.assertEqual(handlers, [])

    def test_build_proxy_arg_rejects_unknown_scheme_and_invalid_port(self):
        fake_socks = ModuleType("python_socks")
        fake_socks.ProxyType = SimpleNamespace(SOCKS5="s5", SOCKS4="s4", HTTP="http")
        with mock.patch.dict(sys.modules, {"python_socks": fake_socks}):
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks6", "host": "127.0.0.1", "port": 1080})
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks5", "host": "127.0.0.1", "port": 70000})
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks5", "host": "127.0.0.1", "port": "bad"})
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks5", "host": "", "port": 1080})
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks5", "host": "127.0.0.1", "port": True})
            with self.assertRaises(ValueError):
                tg_client.build_proxy_arg({"enabled": True, "scheme": "socks5", "host": "127.0.0.1", "port": 1.9})
            ok = tg_client.build_proxy_arg({"enabled": True, "scheme": "socks4", "host": "127.0.0.1", "port": 1080})
            self.assertEqual(ok[0], "s4")

    def test_create_client_hardens_session_permissions(self):
        fake_telethon = ModuleType("telethon")

        def fake_ctor(path, api_id, api_hash, proxy=None):
            Path(path + ".session").write_bytes(b"db")
            return SimpleNamespace(path=path)

        fake_telethon.TelegramClient = fake_ctor
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"TGQ_HOME": tmp}), mock.patch.dict(
                sys.modules, {"telethon": fake_telethon}
            ):
                tg_client.create_client({"telegram": {"api_id": 123, "api_hash": "abc"}})
                mode = (Path(tmp) / "tgq.session").stat().st_mode & 0o777
                self.assertEqual(mode, 0o600)


if __name__ == "__main__":
    unittest.main()
