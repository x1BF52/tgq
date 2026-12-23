import unittest
from datetime import datetime, timezone
from unittest import mock

from tgq_cli import runner


class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__(f"flood {seconds}")
        self.seconds = seconds


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._save_patcher = mock.patch("tgq_cli.runner.save_state")
        self._log_patcher = mock.patch("tgq_cli.runner.append_log")
        self.mock_save = self._save_patcher.start()
        self.mock_log = self._log_patcher.start()
        self.addCleanup(self._save_patcher.stop)
        self.addCleanup(self._log_patcher.stop)
        self.now = datetime(2024, 5, 6, 12, 0, tzinfo=timezone.utc)
        self.today = runner.today_str("Asia/Shanghai", self.now)

    def make_task(self, **overrides):
        task = {
            "id": "t1",
            "name": "Checkin",
            "chat_id": 123,
            "chat_title": "Chat",
            "command": "/checkin",
            "delay_min": 0,
            "delay_max": 0,
            "retries": 1,
            "retry_delay": 5,
            "notify_on": "none",
        }
        task.update(overrides)
        return task

    def make_cfg(self):
        return {"timezone": "Asia/Shanghai", "notify": {}}

    async def test_skip_when_already_succeeded_today(self):
        task = self.make_task(delay_min=5, delay_max=10)
        state = {"tasks": {"t1": {"last_date": self.today, "status": "ok"}}}
        send_calls = []
        sleep_calls = []

        async def send_fn(client, task):
            send_calls.append(task)
            return {"ok": True, "reply": "should not run"}

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            force=False,
            no_delay=False,
            sleep_fn=sleep_fn,
            randint_fn=lambda lo, hi: 7,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["reason"], "already_checked_in_today")
        self.assertEqual(send_calls, [])
        self.assertEqual(sleep_calls, [])
        self.mock_save.assert_not_called()

    async def test_force_skips_idempotence_and_delay(self):
        task = self.make_task(delay_min=5, delay_max=10)
        state = {"tasks": {"t1": {"last_date": self.today, "status": "ok"}}}
        send_calls = []
        sleep_calls = []
        randint_calls = []

        async def send_fn(client, task):
            send_calls.append(task)
            return {"ok": True, "reply": "fresh"}

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        def randint_fn(lo, hi):
            randint_calls.append((lo, hi))
            return 7

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            force=True,
            no_delay=False,
            sleep_fn=sleep_fn,
            randint_fn=randint_fn,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reply"], "fresh")
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(sleep_calls, [])
        self.assertEqual(randint_calls, [])
        self.assertEqual(state["tasks"]["t1"]["last_date"], self.today)
        self.assertEqual(state["tasks"]["t1"]["status"], "ok")
        self.mock_save.assert_called_once()

    async def test_no_delay_skips_delay_but_keeps_idempotence(self):
        task = self.make_task(delay_min=5, delay_max=10)
        send_calls = []
        sleep_calls = []
        randint_calls = []

        async def send_fn(client, task):
            send_calls.append(task)
            return {"ok": True, "reply": ""}

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        def randint_fn(lo, hi):
            randint_calls.append((lo, hi))
            return 7

        state = {"tasks": {"t1": {"last_date": self.today, "status": "ok"}}}
        skipped = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            force=False,
            no_delay=True,
            sleep_fn=sleep_fn,
            randint_fn=randint_fn,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(send_calls, [])
        self.assertEqual(sleep_calls, [])

        state2 = {"tasks": {}}
        ran = await runner.run_task(
            task,
            self.make_cfg(),
            state2,
            client=object(),
            force=False,
            no_delay=True,
            sleep_fn=sleep_fn,
            randint_fn=randint_fn,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(ran["status"], "ok")
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(sleep_calls, [])
        self.assertEqual(randint_calls, [])

    async def test_retries_on_temporary_exception_then_succeeds(self):
        task = self.make_task(retries=2, retry_delay=5)
        state = {"tasks": {}}
        attempts = []
        sleep_calls = []

        async def send_fn(client, task):
            attempts.append(1)
            if len(attempts) < 3:
                raise RuntimeError(f"temp {len(attempts)}")
            return {"ok": True, "reply": "finally"}

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            no_delay=True,
            sleep_fn=sleep_fn,
            randint_fn=lambda lo, hi: 0,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reply"], "finally")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep_calls, [5, 5])
        self.assertEqual(state["tasks"]["t1"]["last_date"], self.today)
        self.assertEqual(state["tasks"]["t1"]["status"], "ok")

    async def test_floodwait_small_waits_and_retries(self):
        task = self.make_task(retries=1, retry_delay=99)
        state = {"tasks": {}}
        attempts = []
        sleep_calls = []

        async def send_fn(client, task):
            attempts.append(1)
            if len(attempts) == 1:
                raise FloodWaitError(30)
            return {"ok": True, "reply": "after flood"}

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            no_delay=True,
            sleep_fn=sleep_fn,
            randint_fn=lambda lo, hi: 0,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reply"], "after flood")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(sleep_calls, [31])

    async def test_floodwait_large_fails_without_retry(self):
        task = self.make_task(retries=3, retry_delay=1)
        state = {"tasks": {}}
        attempts = []
        sleep_calls = []

        async def send_fn(client, task):
            attempts.append(1)
            raise FloodWaitError(120)

        async def sleep_fn(seconds):
            sleep_calls.append(seconds)

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            no_delay=True,
            sleep_fn=sleep_fn,
            randint_fn=lambda lo, hi: 0,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "failed")
        self.assertIn("120", result["error"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(sleep_calls, [])

    async def test_notification_failure_does_not_affect_ok_status(self):
        task = self.make_task(notify_on="all", retries=0)

        async def send_fn(client, task):
            return {"ok": True, "reply": "checked"}

        async def sleep_fn(seconds):
            pass

        state = {"tasks": {}}

        def notify_fail(cfg, title, body, event):
            return [{"channel": "qqbot", "ok": False, "error": "down"}]

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            no_delay=True,
            sleep_fn=sleep_fn,
            send_fn=send_fn,
            notify_fn=notify_fail,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["reply"], "checked")
        self.assertEqual(
            result["notifications"],
            [{"channel": "qqbot", "ok": False, "error": "down"}],
        )

        state2 = {"tasks": {}}

        def notify_raise(cfg, title, body, event):
            raise RuntimeError("notify boom")

        result2 = await runner.run_task(
            task,
            self.make_cfg(),
            state2,
            client=object(),
            no_delay=True,
            sleep_fn=sleep_fn,
            send_fn=send_fn,
            notify_fn=notify_raise,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result2["status"], "ok")
        self.assertEqual(result2["reply"], "checked")
        self.assertEqual(len(result2["notifications"]), 1)
        self.assertEqual(result2["notifications"][0]["channel"], "dispatch")
        self.assertFalse(result2["notifications"][0]["ok"])
        self.assertIn("notify boom", result2["notifications"][0]["error"])

    async def test_failure_preserves_last_success_date(self):
        task = self.make_task(retries=0)
        state = {
            "tasks": {
                "t1": {
                    "last_date": self.today,
                    "status": "ok",
                    "reply": "old",
                }
            }
        }
        attempts = []

        async def send_fn(client, task):
            attempts.append(1)
            raise RuntimeError("failed now")

        async def sleep_fn(seconds):
            pass

        result = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            force=True,
            no_delay=True,
            sleep_fn=sleep_fn,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(result["status"], "failed")
        self.assertIn("failed now", result["error"])
        self.assertEqual(len(attempts), 1)
        entry = state["tasks"]["t1"]
        self.assertEqual(entry["last_date"], self.today)
        self.assertEqual(entry["last_ok_date"], self.today)
        self.assertEqual(entry["status"], "failed")
        self.mock_save.assert_called_once()

        # Subsequent non-force run today should still skip because today already succeeded.
        skipped = await runner.run_task(
            task,
            self.make_cfg(),
            state,
            client=object(),
            force=False,
            no_delay=True,
            send_fn=send_fn,
            now_fn=lambda: self.now,
        )
        self.assertEqual(skipped["status"], "skipped")
        self.assertEqual(len(attempts), 1)

    def test_extract_message_text_prefers_raw_text_over_message_object(self):
        from types import SimpleNamespace
        from tgq_cli.tg_client import _extract_message_text

        class FakeMessage:
            def __init__(self, body):
                self.message = body

            def __str__(self):
                return f"Message(message={self.message!r})"

        ev1 = SimpleNamespace(raw_text="签到成功!", message=FakeMessage("签到成功!"))
        self.assertEqual(_extract_message_text(ev1), "签到成功!")
        ev2 = SimpleNamespace(message=FakeMessage("仅内层文本"))
        self.assertEqual(_extract_message_text(ev2), "仅内层文本")
        ev3 = SimpleNamespace(message="纯字符串")
        self.assertEqual(_extract_message_text(ev3), "纯字符串")

    def test_extract_balance_patterns(self):
        hyvps = (
            "ccber\n"
            "🎉 签到成功！+$0.0015846\n"
            "昨日消费（UTC）：$0.015846\n"
            "余额：$3.22132687\n\n"
            "每日重置：00:00 UTC"
        )
        self.assertAlmostEqual(runner.extract_balance(hyvps), 3.22132687)
        self.assertAlmostEqual(runner.extract_balance("当前余额: ¥0.85"), 0.85)
        self.assertAlmostEqual(runner.extract_balance("Balance: $1,234.50"), 1234.5)
        self.assertAlmostEqual(runner.extract_balance("可用余额：USD 12"), 12.0)
        self.assertAlmostEqual(runner.extract_balance("余额：-$0.50"), -0.5)
        self.assertIsNone(runner.extract_balance("本个 UTC 日已签到过了。"))
        self.assertAlmostEqual(runner.extract_balance("剩余积分: 42.5 分", r"剩余积分:\s*([\d.]+)"), 42.5)
        self.assertAlmostEqual(runner.extract_balance("剩余积分: 42 分", r"剩余积分:\s*\d+"), 42.0)
        self.assertIsNone(runner.extract_balance("余额：$3.22", "[invalid("))
        self.assertEqual(runner.format_balance(3.22132687), "3.22132687")
        self.assertEqual(runner.format_balance(5.0), "5")

    async def test_low_balance_alert_notifies_even_when_notify_on_fail(self):
        sent_notifications = []

        def notify_fn(cfg, title, body, event):
            sent_notifications.append((title, body, event))
            return [{"channel": "qqbot", "ok": True, "error": ""}]

        async def send_fn(client, task):
            return {"ok": True, "reply": "签到成功！+$0.01\n余额：$0.85"}

        task = self.make_task(notify_on="fail", retries=0, balance_threshold=1.0)
        state = {"tasks": {}}
        res = await runner.run_task(
            task, self.make_cfg(), state, client=object(), no_delay=True,
            send_fn=send_fn, notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["low_balance"])
        self.assertAlmostEqual(res["balance"], 0.85)
        self.assertAlmostEqual(state["tasks"]["t1"]["last_balance"], 0.85)
        self.assertEqual(len(sent_notifications), 1)
        self.assertIn("余额不足", sent_notifications[0][0])
        self.assertIn("0.85 < 阈值 1", sent_notifications[0][1])

        # Above threshold with notify_on=fail -> no notification
        sent_notifications.clear()
        task_ok = self.make_task(notify_on="fail", retries=0, balance_threshold=0.5)
        res_ok = await runner.run_task(
            task_ok, self.make_cfg(), {"tasks": {}}, client=object(), no_delay=True,
            send_fn=send_fn, notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertFalse(res_ok["low_balance"])
        self.assertEqual(sent_notifications, [])

        # notify_on=none suppresses alert
        task_none = self.make_task(notify_on="none", retries=0, balance_threshold=5.0)
        await runner.run_task(
            task_none, self.make_cfg(), {"tasks": {}}, client=object(), no_delay=True,
            send_fn=send_fn, notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertEqual(sent_notifications, [])

        # Reply without balance preserves previous last_balance without false alarm
        async def send_dup(client, task):
            return {"ok": True, "reply": "本个 UTC 日已签到过了。"}

        res_dup = await runner.run_task(
            task, self.make_cfg(), state, client=object(), force=True, no_delay=True,
            send_fn=send_dup, notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertFalse(res_dup["low_balance"])
        self.assertAlmostEqual(state["tasks"]["t1"]["last_balance"], 0.85)
        self.assertEqual(sent_notifications, [])

    async def test_delay_crossing_midnight_and_invalid_notify_on_and_sci_balance(self):
        self.assertAlmostEqual(runner.extract_balance("余额：1.5e-3"), 0.0015)
        self.assertAlmostEqual(runner.extract_balance("余额：$1e3"), 1000.0)
        self.assertAlmostEqual(runner.extract_balance("bal=1.5e-3 USD", r"bal=([0-9eE.+-]+)"), 0.0015)
        self.assertAlmostEqual(runner.extract_balance("bal=$2.5E2", r"bal=\$[0-9.]+E\d+"), 250.0)
        self.assertIsNone(runner.extract_balance("余额：$1", "a" * 201))

        times = iter([
            datetime(2024, 5, 6, 15, 59, tzinfo=timezone.utc),  # 23:59 Asia/Shanghai
            datetime(2024, 5, 6, 16, 5, tzinfo=timezone.utc),   # 00:05 next day Asia/Shanghai
        ])
        sent_notifications = []

        async def sleep_fn(seconds):
            pass

        async def send_fn(client, task):
            return {"ok": True, "reply": "ok"}

        def notify_fn(cfg, title, body, event):
            sent_notifications.append(title)
            return []

        task = self.make_task(notify_on="bogus", retries=0, delay_min=360, delay_max=360)
        state = {"tasks": {}}
        res = await runner.run_task(
            task, self.make_cfg(), state, client=object(), no_delay=False,
            sleep_fn=sleep_fn, randint_fn=lambda a, b: 360,
            send_fn=send_fn, notify_fn=notify_fn, now_fn=lambda: next(times),
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(state["tasks"]["t1"]["last_ok_date"], "2024-05-07")
        self.assertEqual(len(sent_notifications), 1)

    async def test_reply_semantic_classification_and_strict_mode(self):
        self.assertEqual(runner.classify_reply("anything", wait_reply=0), "send_only")
        self.assertEqual(runner.classify_reply("本个 UTC 日已签到过了。"), "duplicate")
        self.assertEqual(runner.classify_reply("签到成功！+$0.01"), "success")
        self.assertEqual(runner.classify_reply("签到失败：未绑定账号"), "failure")
        self.assertEqual(runner.classify_reply("签到失败：今天已签到过了"), "duplicate")
        self.assertEqual(runner.classify_reply("本次未获得积分"), "failure")
        self.assertEqual(runner.classify_reply("Error: not signed in"), "failure")
        self.assertEqual(runner.classify_reply("You are not checked in yet"), "failure")
        self.assertEqual(runner.classify_reply("嗯嗯"), "unknown")

        # failure reply must mark failed and NOT update last_ok_date
        state = {"tasks": {"t1": {"last_ok_date": "2024-05-01"}}}
        task = self.make_task(retries=0, notify_on="none")
        res = await runner.run_task(
            task, self.make_cfg(), state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到失败：请先绑定"}),
            now_fn=lambda: self.now,
        )
        self.assertTrue(res["transport_ok"])
        self.assertTrue(res["reply_received"])
        self.assertEqual(res["semantic_status"], "failure")
        self.assertEqual(res["status"], "failed")
        self.assertEqual(state["tasks"]["t1"]["last_ok_date"], "2024-05-01")

        # strict mode (unknown_as_ok=False) treats empty/unknown reply as failed
        strict_task = self.make_task(retries=0, notify_on="none", unknown_as_ok=False)
        res2 = await runner.run_task(
            strict_task, self.make_cfg(), {"tasks": {}}, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": ""}),
            now_fn=lambda: self.now,
        )
        self.assertEqual(res2["semantic_status"], "unknown")
        self.assertEqual(res2["status"], "failed")

    async def _async(self, value):
        return value

    async def test_balance_alert_dedup_and_recovery(self):
        sent = []

        def notify_fn(cfg, title, body, event):
            sent.append((title, event))
            return [{"channel": "qqbot", "ok": True, "error": ""}]

        # first mode: alert once, suppress second, notify recovery, silence next ok
        task = self.make_task(retries=0, notify_on="fail", balance_threshold=2.0, balance_alert_mode="first")
        state = {"tasks": {}}
        r1 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.0"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r1["balance_alert"])
        self.assertEqual(len(sent), 1)
        self.assertIn("余额不足", sent[0][0])

        r2 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$0.5"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r2["low_balance"])
        self.assertFalse(r2["balance_alert"])
        self.assertEqual(len(sent), 1)

        r3 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$5.0"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r3["balance_recovered"])
        self.assertEqual(len(sent), 2)
        self.assertIn("余额已恢复", sent[1][0])

        # daily mode: same day suppressed, next day alerts again
        sent.clear()
        daily_task = self.make_task(retries=0, notify_on="fail", balance_threshold=2.0, balance_alert_mode="daily")
        daily_state = {"tasks": {}}
        day1 = datetime(2024, 5, 6, 4, 0, tzinfo=timezone.utc)
        day2 = datetime(2024, 5, 7, 4, 0, tzinfo=timezone.utc)
        await runner.run_task(
            daily_task, self.make_cfg(), daily_state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.0"}),
            notify_fn=notify_fn, now_fn=lambda: day1,
        )
        await runner.run_task(
            daily_task, self.make_cfg(), daily_state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.0"}),
            notify_fn=notify_fn, now_fn=lambda: day1,
        )
        self.assertEqual(len(sent), 1)
        await runner.run_task(
            daily_task, self.make_cfg(), daily_state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.0"}),
            notify_fn=notify_fn, now_fn=lambda: day2,
        )
        self.assertEqual(len(sent), 2)

        # changing threshold resets alert baseline in first mode
        sent.clear()
        th_state = {"tasks": {}}
        th_task = self.make_task(retries=0, notify_on="fail", balance_threshold=1.0, balance_alert_mode="first")
        await runner.run_task(
            th_task, self.make_cfg(), th_state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$0.5"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertEqual(len(sent), 1)
        th_task2 = self.make_task(retries=0, notify_on="fail", balance_threshold=2.0, balance_alert_mode="first")
        r_th = await runner.run_task(
            th_task2, self.make_cfg(), th_state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.5"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r_th["balance_alert"])
        self.assertEqual(len(sent), 2)

    async def test_low_balance_alert_not_suppressed_when_delivery_fails(self):
        attempts = []

        def notify_fn(cfg, title, body, event):
            attempts.append(title)
            if len(attempts) == 1:
                return [{"channel": "qqbot", "ok": False, "error": "network down"}]
            return [{"channel": "qqbot", "ok": True, "error": ""}]

        task = self.make_task(retries=0, notify_on="fail", balance_threshold=2.0, balance_alert_mode="first")
        state = {"tasks": {}}
        r1 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$1.0"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r1["balance_alert"])
        self.assertEqual(state["tasks"]["t1"]["status"], "ok")
        self.assertNotIn("last_alert_level", state["tasks"]["t1"])

        # Next run still alerts because first delivery failed
        r2 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$0.8"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertTrue(r2["balance_alert"])
        self.assertEqual(state["tasks"]["t1"]["last_alert_level"], "low")
        self.assertEqual(len(attempts), 2)

        # Third run is now suppressed
        r3 = await runner.run_task(
            task, self.make_cfg(), state, client=object(), force=True, no_delay=True,
            send_fn=lambda c, t: self._async({"ok": True, "reply": "签到成功 余额：$0.7"}),
            notify_fn=notify_fn, now_fn=lambda: self.now,
        )
        self.assertFalse(r3["balance_alert"])
        self.assertEqual(len(attempts), 2)

    async def test_telegram_connect_failure_records_state_and_notifies(self):
        from contextlib import asynccontextmanager

        notified = []

        @asynccontextmanager
        async def failing_open_client(cfg):
            raise RuntimeError("Telegram 未登录，请先执行 tgq login")
            yield  # pragma: no cover

        def notify_fn(cfg, title, body, event):
            notified.append((title, body, event))
            return [{"channel": "webhook", "ok": True, "error": ""}]

        task = self.make_task(retries=2, retry_delay=10, notify_on="fail")
        state = {"tasks": {}}
        sleep_calls = []

        async def sleep_fn(sec):
            sleep_calls.append(sec)

        with mock.patch("tgq_cli.tg_client.open_client", side_effect=failing_open_client):
            res = await runner.run_task(
                task, self.make_cfg(), state, client=None, no_delay=True,
                sleep_fn=sleep_fn, notify_fn=notify_fn, now_fn=lambda: self.now,
            )
        self.assertEqual(res["status"], "failed")
        self.assertIn("未登录", res["error"])
        # Non-retryable error fails immediately without sleeping
        self.assertEqual(sleep_calls, [])
        self.assertEqual(state["tasks"]["t1"]["status"], "failed")
        self.assertEqual(len(notified), 1)
        self.assertEqual(res["notifications"][0]["channel"], "webhook")
        self.assertTrue(res["notifications"][0]["ok"])

    async def test_transient_value_error_is_retried(self):
        attempts = []

        async def flaky_send(client, task):
            attempts.append(1)
            if len(attempts) == 1:
                raise ValueError("temporary entity lookup error")
            return {"ok": True, "reply": "签到成功"}

        task = self.make_task(retries=1, retry_delay=1, notify_on="none")
        res = await runner.run_task(
            task,
            self.make_cfg(),
            {"tasks": {}},
            client=object(),
            no_delay=True,
            sleep_fn=lambda s: self._async(None),
            send_fn=flaky_send,
            now_fn=lambda: self.now,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(attempts), 2)

    def test_extract_balance_rejects_malformed_trailing_tokens(self):
        self.assertIsNone(runner.extract_balance("余额：1,23"))
        self.assertIsNone(runner.extract_balance("余额：12.34.56"))
        self.assertIsNone(runner.extract_balance("余额：1e"))
        self.assertIsNone(runner.extract_balance("余额：1e+"))
        self.assertAlmostEqual(runner.extract_balance("余额：10EUR"), 10.0)
        self.assertAlmostEqual(runner.extract_balance("Balance: $3.22."), 3.22)

    async def test_run_tasks_scheduled_id_strict_matching(self):
        cfg = {
            "timezone": "UTC",
            "tasks": [
                {"id": "t_on", "name": "Enabled", "enabled": True, "command": "/c", "chat_id": 1},
                {"id": "t_off", "name": "Disabled", "enabled": False, "command": "/c", "chat_id": 2},
            ],
        }
        with mock.patch("tgq_cli.config.harden_and_rotate_cron_log"):
            res_missing = await runner.run_tasks(cfg, scheduled_id="1")
            self.assertEqual(res_missing[0]["status"], "skipped")
            self.assertEqual(res_missing[0]["reason"], "task_not_found")

            res_by_name = await runner.run_tasks(cfg, scheduled_id="Enabled")
            self.assertEqual(res_by_name[0]["status"], "skipped")
            self.assertEqual(res_by_name[0]["reason"], "task_not_found")

            res_disabled = await runner.run_tasks(cfg, scheduled_id="t_off")
            self.assertEqual(res_disabled[0]["status"], "skipped")
            self.assertEqual(res_disabled[0]["reason"], "task_disabled")

            res_all_kw = await runner.run_tasks(cfg, scheduled_id="all")
            self.assertEqual(res_all_kw[0]["status"], "skipped")
            self.assertEqual(res_all_kw[0]["reason"], "task_not_found")


class StateConcurrencyTests(unittest.TestCase):
    def test_persist_task_state_merges_without_overwriting_other_tasks(self):
        import os, tempfile
        from tgq_cli import config

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"TGQ_HOME": tmp}):
                runner._persist_task_state({"tasks": {}}, "t1", {"status": "ok", "last_ok_date": "2024-05-06"})
                # Stale snapshot without t1
                runner._persist_task_state({"tasks": {}}, "t2", {"status": "ok", "last_ok_date": "2024-05-06"})
                loaded = config.load_state()
                self.assertIn("t1", loaded["tasks"])
                self.assertIn("t2", loaded["tasks"])

    def test_run_task_skips_when_already_running(self):
        import asyncio
        import os
        import tempfile
        from tgq_cli import config

        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.dict(os.environ, {"TGQ_HOME": tmp}):
                    started = asyncio.Event()
                    release = asyncio.Event()
                    calls = []

                    async def slow_send(client, task):
                        calls.append(task["id"])
                        started.set()
                        await release.wait()
                        return {"ok": True, "reply": "ok"}

                    task = {"id": "t_lock", "name": "LockTask", "chat_id": 1, "command": "/c", "notify_on": "none"}
                    cfg = {"timezone": "UTC", "notify": {}}
                    first = asyncio.create_task(
                        runner.run_task(task, cfg, {"tasks": {}}, client=object(), no_delay=True, send_fn=slow_send)
                    )
                    await started.wait()
                    second_res = await runner.run_task(
                        task, cfg, {"tasks": {}}, client=object(), no_delay=True, send_fn=slow_send
                    )
                    release.set()
                    first_res = await first
                    if config.fcntl is not None:
                        self.assertEqual(second_res["status"], "skipped")
                        self.assertEqual(second_res["reason"], "already_running")
                        self.assertEqual(calls, ["t_lock"])
                    self.assertEqual(first_res["status"], "ok")

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
