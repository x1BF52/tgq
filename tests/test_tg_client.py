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
            # Target bot reply should match
            bot_ev = SimpleNamespace(
                id=102,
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


if __name__ == "__main__":
    unittest.main()
