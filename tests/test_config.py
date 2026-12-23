import copy
import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from tgq_cli import config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._old_home = os.environ.get("TGQ_HOME")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        os.environ["TGQ_HOME"] = str(self.home)

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("TGQ_HOME", None)
        else:
            os.environ["TGQ_HOME"] = self._old_home

    def test_atomic_write_json_content_and_mode(self):
        path = self.home / "nested" / "data.json"
        data = {"a": 1, "中文": "值"}
        config.atomic_write_json(path, data)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), data)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        leftovers = [p.name for p in path.parent.iterdir() if p.name != path.name]
        self.assertEqual(leftovers, [])

    def test_ensure_data_dir_mode(self):
        data_dir = config.ensure_data_dir()
        self.assertEqual(data_dir, self.home)
        logs_dir = self.home / "logs"
        self.assertTrue(logs_dir.is_dir())
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(logs_dir.stat().st_mode), 0o700)

    def test_load_config_deep_merges_defaults(self):
        config.atomic_write_json(
            self.home / "config.json",
            {
                "version": 1,
                "telegram": {"api_id": 12345},
                "notify": {"qqbot": {"app_id": "app-1"}},
                "tasks": [{"id": "task_1"}],
            },
        )
        cfg = config.load_config()
        defaults = config.default_config()
        self.assertEqual(cfg["telegram"]["api_id"], 12345)
        self.assertEqual(cfg["telegram"]["api_hash"], defaults["telegram"]["api_hash"])
        self.assertEqual(cfg["proxy"]["host"], defaults["proxy"]["host"])
        self.assertEqual(cfg["proxy"]["port"], defaults["proxy"]["port"])
        self.assertEqual(cfg["notify"]["qqbot"]["app_id"], "app-1")
        self.assertEqual(cfg["notify"]["qqbot"]["scene"], defaults["notify"]["qqbot"]["scene"])
        self.assertTrue(cfg["notify"]["qqbot"]["markdown"])
        self.assertFalse(cfg["notify"]["webhook"]["enabled"])
        self.assertEqual(cfg["tasks"], [{"id": "task_1"}])

    def test_load_config_invalid_file_raises_and_allow_corrupt_returns_default(self):
        config_path = self.home / "config.json"
        for raw in ("{not json", "[]", '"string"', '{"telegram": []}', '{"telegram": null}', '{"notify": {"qqbot": "bad"}}'):
            with self.subTest(raw=raw):
                config_path.write_text(raw, encoding="utf-8")
                with mock.patch("sys.stderr"):
                    with self.assertRaises(config.ConfigError):
                        config.load_config()
                    self.assertEqual(
                        config.load_config(backup_on_error=False, allow_corrupt=True),
                        config.default_config(),
                    )

    def test_save_config_roundtrip(self):
        config.save_config({"timezone": "UTC"})
        cfg = config.load_config()
        self.assertEqual(cfg["timezone"], "UTC")
        self.assertEqual(cfg["version"], 1)
        config_path = self.home / "config.json"
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o600)

    def test_load_and_save_state(self):
        self.assertEqual(config.load_state(), {"tasks": {}})
        state = {"tasks": {"t1": {"last_date": "2024-01-01", "status": "ok"}}}
        config.save_state(state)
        self.assertEqual(config.load_state(), state)
        state_path = self.home / "state.json"
        self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)
        state_path.write_text(json.dumps({"tasks": []}), encoding="utf-8")
        with mock.patch("sys.stderr"):
            with self.assertRaises(config.StateError):
                config.load_state()
            self.assertEqual(config.load_state(backup_on_error=False, allow_corrupt=True), {"tasks": {}})
        state_path.write_text("{bad json", encoding="utf-8")
        with mock.patch("sys.stderr"):
            with self.assertRaises(config.StateError):
                config.load_state()
            self.assertEqual(config.load_state(backup_on_error=False, allow_corrupt=True), {"tasks": {}})

    def test_redact_config(self):
        original = {
            "telegram": {"api_id": 1, "api_hash": "hash-value", "phone": "+8613800000000"},
            "proxy": {"password": "proxy-pass"},
            "notify": {
                "qqbot": {"app_secret": "app-secret"},
                "webhook": {
                    "url": "https://hook.example/path",
                    "headers": {
                        "Authorization": "Bearer token",
                        "X-Empty": "",
                        "X-None": None,
                    },
                },
            },
        }
        snapshot = copy.deepcopy(original)
        redacted = config.redact_config(original)
        self.assertEqual(original, snapshot)
        self.assertEqual(redacted["telegram"]["api_hash"], config.REDACTED)
        self.assertEqual(redacted["telegram"]["phone"], config.REDACTED)
        self.assertEqual(redacted["proxy"]["password"], config.REDACTED)
        self.assertEqual(redacted["notify"]["qqbot"]["app_secret"], config.REDACTED)
        self.assertEqual(redacted["notify"]["webhook"]["url"], config.REDACTED)
        headers = redacted["notify"]["webhook"]["headers"]
        self.assertEqual(headers["Authorization"], config.REDACTED)
        self.assertEqual(headers["X-Empty"], "")
        self.assertIsNone(headers["X-None"])

        empty_cfg = {
            "telegram": {"api_hash": "", "phone": ""},
            "proxy": {"password": ""},
            "notify": {
                "qqbot": {"app_secret": ""},
                "webhook": {
                    "url": "",
                    "headers": {"X-Empty": "", "X-None": None},
                },
            },
        }
        self.assertEqual(config.redact_config(empty_cfg), empty_cfg)

    def test_load_config_corrupt_creates_backup(self):
        cfg_dir = config.ensure_data_dir()
        cfg_path = cfg_dir / "config.json"
        cfg_path.write_text("{corrupt", encoding="utf-8")
        with mock.patch("sys.stderr"):
            with self.assertRaises(config.ConfigError):
                config.load_config()
        baks = sorted(cfg_dir.glob("config.json.bak*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_text(encoding="utf-8"), "{corrupt")
        self.assertEqual(stat.S_IMODE(baks[0].stat().st_mode), 0o600)

    def test_validate_task_id(self):
        for task_id in ("a", "A1", "task_1-x", "_under", "a" * 32):
            self.assertTrue(config.validate_task_id(task_id), task_id)
        for task_id in ("", "all", "ALL", "-flag", "--force", "a" * 33, "bad id", "bad/id", "中文", None, 123):
            self.assertFalse(config.validate_task_id(task_id), task_id)

    def test_redact_non_dict_webhook_headers_and_delay_clamp(self):
        redacted = config.redact_config({"notify": {"webhook": {"url": "https://a", "headers": '{"Authorization":"Bearer x"}'}}})
        self.assertEqual(redacted["notify"]["webhook"]["headers"], config.REDACTED)
        t = config.make_task(task_id="t1", delay_min=500, delay_max=100)
        self.assertEqual(t["delay_min"], 500)
        self.assertEqual(t["delay_max"], 500)

    def test_remove_task_by_key_uses_state_lock(self):
        config.save_config({"tasks": [config.make_task(task_id="t1", name="One"), config.make_task(task_id="t2", name="Two")]})
        config.save_state({"tasks": {"t1": {"status": "ok"}, "t2": {"status": "ok"}}})
        cfg, removed = config.remove_task_by_key("t1")
        self.assertEqual(removed["id"], "t1")
        self.assertEqual([t["id"] for t in cfg["tasks"]], ["t2"])
        st = config.load_state()
        self.assertNotIn("t1", st["tasks"])
        self.assertIn("t2", st["tasks"])

    def test_generate_task_id(self):
        with mock.patch("tgq_cli.config.secrets.token_hex", side_effect=["111111", "222222"]):
            self.assertEqual(config.generate_task_id({"t111111"}), "t222222")
        with mock.patch("tgq_cli.config.secrets.token_hex", return_value="deadbe"):
            self.assertEqual(config.generate_task_id(set()), "tdeadbe")
            self.assertEqual(config.generate_task_id(set(), prefix="x"), "xdeadbe")
        generated = config.generate_task_id({"t000000"})
        self.assertTrue(config.validate_task_id(generated))
        self.assertNotEqual(generated, "t000000")

    def test_generate_task_id_fallback_after_repeated_collisions(self):
        with mock.patch("tgq_cli.config.secrets.token_hex", return_value="abc123"):
            generated = config.generate_task_id({"tabc123"})
        self.assertEqual(generated, "t000000")
        with mock.patch("tgq_cli.config.secrets.token_hex", return_value="abc123"):
            generated2 = config.generate_task_id({"tabc123", "t000000"})
        self.assertEqual(generated2, "t000001")

    def test_find_task_by_id_index_and_name(self):
        tasks = [
            {"id": "abc", "name": "Alpha"},
            {"id": "def", "name": "Beta"},
            {"id": "1", "name": "One"},
        ]
        cfg = {"tasks": tasks}
        self.assertIs(config.find_task(cfg, "abc"), tasks[0])
        self.assertIs(config.find_task(cfg, "1"), tasks[2])
        self.assertIs(config.find_task(cfg, "2"), tasks[1])
        self.assertIs(config.find_task(cfg, "Beta"), tasks[1])
        self.assertIsNone(config.find_task(cfg, "missing"))
        self.assertIsNone(config.find_task(cfg, ""))
        self.assertIsNone(config.find_task(cfg, "0"))
        self.assertIsNone(config.find_task(cfg, "4"))
        self.assertIsNone(config.find_task({"tasks": []}, "anything"))

    def test_append_log_rotation_and_read_log_tail(self):
        first = "first-line-" + "a" * 20
        second = "second-line-" + "b" * 20
        config.append_log(first, max_bytes=50)
        log_path = self.home / "logs" / "tgq.log"
        self.assertEqual(stat.S_IMODE(log_path.stat().st_mode), 0o600)
        self.assertEqual(config.read_log_tail(5), first)

        config.append_log(second, max_bytes=50)
        rotated = self.home / "logs" / "tgq.log.1"
        self.assertTrue(rotated.is_file())
        self.assertEqual(rotated.read_text(encoding="utf-8"), first + "\n")
        self.assertEqual(log_path.read_text(encoding="utf-8"), second + "\n")
        self.assertEqual(config.read_log_tail(1), second)

        config.append_log("third")
        self.assertEqual(config.read_log_tail(2), second + "\nthird")
        self.assertEqual(config.read_log_tail(1), "third")
        self.assertEqual(config.read_log_tail(0), "")
        self.assertEqual(config.read_log_tail(-1), "")

    def test_get_tz_and_today_str(self):
        tz = config.get_tz("Asia/Shanghai")
        offset = datetime(2024, 1, 1, tzinfo=timezone.utc).astimezone(tz).utcoffset()
        self.assertEqual(offset, timedelta(hours=8))
        self.assertEqual(config.get_tz("Not/AZone"), timezone.utc)
        self.assertEqual(config.get_tz(None), timezone.utc)

        utc_late = datetime(2024, 1, 1, 16, 30, tzinfo=timezone.utc)
        self.assertEqual(config.today_str("Asia/Shanghai", utc_late), "2024-01-02")
        naive = datetime(2024, 1, 1, 23, 30)
        self.assertEqual(config.today_str("Asia/Shanghai", naive), "2024-01-01")
        self.assertEqual(
            config.today_str("UTC", datetime(2024, 1, 1, 23, 30, tzinfo=timezone.utc)),
            "2024-01-01",
        )
        self.assertRegex(config.today_str("Asia/Shanghai"), r"^\d{4}-\d{2}-\d{2}$")

    def test_load_state_corrupt_creates_backup_and_nonblocking_lock(self):
        cfg_dir = config.ensure_data_dir()
        state_path = cfg_dir / "state.json"
        state_path.write_text("{bad", encoding="utf-8")
        with mock.patch("sys.stderr"):
            with self.assertRaises(config.StateError):
                config.load_state()
        baks = sorted(cfg_dir.glob("state.json.bak*"))
        self.assertEqual(len(baks), 1)
        self.assertEqual(baks[0].read_text(encoding="utf-8"), "{bad")
        self.assertEqual(stat.S_IMODE(baks[0].stat().st_mode), 0o600)

        with config.file_lock("test.lock", blocking=False) as first:
            self.assertTrue(first)
            with config.file_lock("test.lock", blocking=False) as second:
                if config.fcntl is not None:
                    self.assertFalse(second)
        with config.file_lock("test.lock", blocking=False) as third:
            self.assertTrue(third)


if __name__ == "__main__":
    unittest.main()
