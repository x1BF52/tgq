import unittest
from pathlib import Path

from tgq_cli import scheduler


class SchedulerTests(unittest.TestCase):
    def test_validate_cron(self):
        valid = [
            "5 8 * * *",
            "*/5 * * * *",
            "0 0 1-7,10 1,2 *",
            "0 0 * * MON-FRI",
            "  5 8 * * *  ",
        ]
        for expr in valid:
            self.assertTrue(scheduler.validate_cron(expr), expr)
        invalid = [
            "",
            "   ",
            "* * * *",
            "* * * * * *",
            "5 8 * * ?",
            "5 8 * * *;rm",
            "5 8 * * @",
            "5 8 * * * # comment",
            None,
            123,
        ]
        for expr in invalid:
            self.assertFalse(scheduler.validate_cron(expr), expr)

    def test_build_cron_lines_filters_and_quotes(self):
        cfg = {
            "tasks": [
                {"id": "task_1", "cron": "5 8 * * *", "enabled": True},
                {"id": "task_2", "cron": "6 8 * * *", "enabled": False},
                {"id": "bad id", "cron": "7 8 * * *", "enabled": True},
                {"id": "task_3", "cron": "not a cron", "enabled": True},
                {"id": "task_4", "cron": "0 9 * * *"},
                "not-a-dict",
            ]
        }
        data_dir = Path("/tmp/tgq data/home")
        lines = scheduler.build_cron_lines(
            cfg,
            tgq_bin="/opt/tgq tool/bin/tgq",
            data_dir=data_dir,
        )
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(
            line,
            "5 8 * * * umask 077; TGQ_HOME='/tmp/tgq data/home' "
            "'/opt/tgq tool/bin/tgq' run --scheduled-id=task_1 "
            ">> '/tmp/tgq data/home/logs/cron.log' 2>&1",
        )
        self.assertNotIn("CRON_TZ", line)
        self.assertNotIn("task_2", line)
        self.assertNotIn("task_3", line)
        self.assertNotIn("task_4", line)
        self.assertEqual(
            scheduler.build_cron_lines({}, tgq_bin="tgq", data_dir=data_dir), []
        )

    def test_merge_crontab_preserves_and_replaces_block(self):
        existing = (
            "MAILTO=me\n"
            "# >>> tgq >>>\n"
            "old line\n"
            "# <<< tgq <<<\n"
            "0 0 * * * echo hi\n"
        )
        merged = scheduler.merge_crontab(existing, ["new 1", "new 2"])
        self.assertEqual(
            merged,
            "MAILTO=me\n"
            "0 0 * * * echo hi\n"
            "# >>> tgq >>>\n"
            "new 1\n"
            "new 2\n"
            "# <<< tgq <<<\n",
        )

    def test_validate_cron_rejects_out_of_range_and_escapes_percent(self):
        self.assertFalse(scheduler.validate_cron("foo bar baz qux quux"))
        self.assertFalse(scheduler.validate_cron("99 99 * * *"))
        self.assertFalse(scheduler.validate_cron("5 8 32 * *"))
        self.assertFalse(scheduler.validate_cron("*/0 * * * *"))
        self.assertFalse(scheduler.validate_cron("5\n8 * * *"))
        self.assertFalse(scheduler.validate_cron("5 8 * * *\r"))
        self.assertFalse(scheduler.validate_cron("５ 8 * * *"))
        self.assertFalse(scheduler.validate_cron("99999999 8 * * *"))
        self.assertTrue(scheduler.validate_cron("5 8 * JAN MON-FRI"))
        self.assertEqual(scheduler.normalize_cron("  5   8  *   *  * "), "5 8 * * *")
        cfg = {"tasks": [{"id": "t1", "enabled": True, "cron": "5   8 * * *"}]}
        lines = scheduler.build_cron_lines(
            cfg, tgq_bin="/opt/tgq", data_dir=Path("/tmp/a%b")
        )
        self.assertTrue(lines[0].startswith("5 8 * * * "))
        self.assertIn(r"a\%b", lines[0])

    def test_merge_crontab_rejects_unclosed_block_and_newline_paths(self):
        with self.assertRaises(ValueError):
            scheduler.merge_crontab("keep\n# >>> tgq >>>\n0 0 * * * user\n", ["new"])
        with self.assertRaises(ValueError):
            scheduler.merge_crontab("# <<< tgq <<<\nkeep\n", ["new"])
        cfg = {"tasks": [{"id": "t1", "enabled": True, "cron": "5 8 * * *"}]}
        with self.assertRaises(ValueError):
            scheduler.build_cron_lines(cfg, tgq_bin="/opt/tgq", data_dir=Path("/tmp/bad\npath"))

    def test_default_cron_for_system_and_corrupt_current_block(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"TZ": "UTC"}):
            self.assertEqual(scheduler.default_cron_for_system(), "5 0 * * *")
        with mock.patch.dict(os.environ, {"TZ": "Asia/Shanghai"}):
            self.assertEqual(scheduler.default_cron_for_system(), "5 8 * * *")
        with mock.patch.object(scheduler, "read_crontab", return_value="# >>> tgq >>>\n0 0 * * * x\n"):
            with self.assertRaises(ValueError):
                scheduler.get_current_block()
            self.assertFalse(scheduler.is_synced({"tasks": []}))

    def test_merge_crontab_removes_block_when_empty(self):
        existing = (
            "MAILTO=me\n"
            "# >>> tgq >>>\n"
            "old line\n"
            "# <<< tgq <<<\n"
            "0 0 * * * echo hi\n"
        )
        merged = scheduler.merge_crontab(existing, [])
        self.assertEqual(merged, "MAILTO=me\n0 0 * * * echo hi\n")
        self.assertNotIn(scheduler.BLOCK_START, merged)
        self.assertNotIn(scheduler.BLOCK_END, merged)
        self.assertEqual(
            scheduler.merge_crontab("# >>> tgq >>>\nold\n# <<< tgq <<<\n", []), ""
        )
        self.assertEqual(scheduler.merge_crontab("", []), "")

    def test_merge_crontab_appends_when_no_old_block(self):
        merged = scheduler.merge_crontab("MAILTO=me\n", ["line 1"])
        self.assertEqual(
            merged,
            "MAILTO=me\n# >>> tgq >>>\nline 1\n# <<< tgq <<<\n",
        )
        self.assertEqual(
            scheduler.merge_crontab("", ["line 1"]),
            "# >>> tgq >>>\nline 1\n# <<< tgq <<<\n",
        )


if __name__ == "__main__":
    unittest.main()
