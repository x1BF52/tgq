import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tgq_cli import __main__ as cli
from tgq_cli import config, notify, ui


class CliAndUiTests(unittest.TestCase):
    def test_ui_err_writes_to_stderr(self):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ui.err("boom")
        self.assertEqual(out.getvalue(), "")
        self.assertIn("boom", err.getvalue())

    def test_webhook_validator_public_alias(self):
        self.assertIs(notify.is_valid_webhook_url, notify._is_valid_webhook_url)
        self.assertFalse(notify.is_valid_webhook_url("https://u:p@example.com/hook"))
        self.assertTrue(notify.is_valid_webhook_url("https://example.com/hook"))

    def test_cmd_add_uses_system_tz_default_cron(self):
        with tempfile.TemporaryDirectory() as tmp:
            parser = cli.build_parser()
            args = parser.parse_args(["add", "--chat", "-1001", "--name", "demo"])
            with mock.patch.dict(os.environ, {"TGQ_HOME": tmp, "TZ": "UTC"}):
                with redirect_stdout(io.StringIO()):
                    rc = cli.cmd_add(args)
                self.assertEqual(rc, 0)
                cfg = config.load_config()
                self.assertEqual(cfg["tasks"][0]["cron"], "5 0 * * *")

    def test_cmd_update_and_uninstall_pass_install_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp) / "custom-tgq"
            install_dir.mkdir()
            (install_dir / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            with mock.patch.object(cli, "get_install_dir", return_value=install_dir), mock.patch.object(
                cli, "find_bin_dir", return_value=Path(tmp) / "bin"
            ), mock.patch("subprocess.run", return_value=mock.Mock(returncode=0)) as run_mock:
                parser = cli.build_parser()
                self.assertEqual(cli.cmd_update(parser.parse_args(["update"])), 0)
                upd_cmd = run_mock.call_args[0][0]
                self.assertIn("--dir", upd_cmd)
                self.assertIn(str(install_dir), upd_cmd)
                self.assertIn("--bin", upd_cmd)

                self.assertEqual(cli.cmd_uninstall(parser.parse_args(["uninstall", "--yes"])), 0)
                uni_cmd = run_mock.call_args[0][0]
                self.assertIn("--uninstall", uni_cmd)
                self.assertIn("--dir", uni_cmd)
                self.assertIn(str(install_dir), uni_cmd)
                self.assertIn("--yes", uni_cmd)

    def test_doctor_balance_test_ls_run_json_and_nontty(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            with mock.patch.dict(os.environ, {"TGQ_HOME": tmp, "TZ": "Asia/Shanghai"}):
                parser = cli.build_parser()
                # balance-test --json
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.cmd_balance_test(
                        parser.parse_args(["balance-test", "--text", "签到成功！余额：$3.22", "--json"])
                    )
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertAlmostEqual(data["balance"], 3.22)
                self.assertEqual(data["semantic_status"], "success")

                # ls --json
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.cmd_ls(parser.parse_args(["ls", "--json"]))
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue()), [])

                # doctor --json detects corrupt config.json WITHOUT creating .bak or stderr noise
                (Path(tmp) / "config.json").write_text("{corrupt", encoding="utf-8")
                buf = io.StringIO()
                doc_err = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(doc_err):
                    rc = cli.cmd_doctor(parser.parse_args(["doctor", "--json"]))
                self.assertEqual(rc, 1)
                self.assertFalse((Path(tmp) / "config.json.bak").exists())
                self.assertEqual(doc_err.getvalue(), "")
                doc = json.loads(buf.getvalue())
                self.assertFalse(doc["ok"])
                cfg_check = next(c for c in doc["checks"] if c["name"] == "config")
                self.assertEqual(cfg_check["status"], "fail")

                # run exit codes: 2 on notify failure, 1 on task failure
                async def fake_run_notify_fail(*a, **kw):
                    return [{"task_id": "t1", "status": "ok", "notifications": [{"channel": "qqbot", "ok": False}]}]

                async def fake_run_task_fail(*a, **kw):
                    return [{"task_id": "t1", "status": "failed", "notifications": []}]

                (Path(tmp) / "config.json").unlink()
                with mock.patch("tgq_cli.runner.run_tasks", side_effect=fake_run_notify_fail):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        self.assertEqual(cli.cmd_run(parser.parse_args(["run", "--json"])), 2)
                    self.assertFalse(json.loads(buf.getvalue())["ok"])
                with mock.patch("tgq_cli.runner.run_tasks", side_effect=fake_run_task_fail):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        self.assertEqual(cli.cmd_run(parser.parse_args(["run", "--json"])), 1)

                # run missing --json returns valid JSON error
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.cmd_run(parser.parse_args(["run", "missing", "--json"])), 1)
                self.assertFalse(json.loads(buf.getvalue())["ok"])

                # config --json --timezone outputs clean JSON
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.cmd_config(parser.parse_args(["config", "--json", "--timezone", "UTC"])), 0)
                self.assertEqual(json.loads(buf.getvalue())["timezone"], "UTC")

                # add rejects invalid regex and non-finite threshold and reserved id
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        cli.cmd_add(parser.parse_args(["add", "--chat", "-1", "--name", "bad", "--success-regex", "["])),
                        1,
                    )
                    self.assertEqual(
                        cli.cmd_add(parser.parse_args(["add", "--chat", "-1", "--name", "bad", "--balance-threshold", "nan"])),
                        1,
                    )
                    self.assertEqual(
                        cli.cmd_add(parser.parse_args(["add", "--chat", "-1", "--name", "bad", "--id", "all"])),
                        1,
                    )

                # top-level main() returns JSON error when config.json is corrupt and --json is set
                (Path(tmp) / "config.json").write_text("{broken", encoding="utf-8")
                buf = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(io.StringIO()):
                    rc = cli.main(["ls", "--json"])
                self.assertEqual(rc, 1)
                self.assertFalse(json.loads(buf.getvalue())["ok"])

                # cron rm still works even when config.json is corrupt
                with mock.patch("tgq_cli.scheduler.remove_crontab") as rm_cron, redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["cron", "rm"]), 0)
                rm_cron.assert_called_once()

                # menu handles corrupt config gracefully without raising unhandled traceback
                from tgq_cli import menu

                err_buf = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err_buf):
                    self.assertEqual(menu.run_menu(), 1)
                self.assertIn("损坏", err_buf.getvalue())

                # unattended run --scheduled-id dispatches HTTP alert when state.json is corrupt
                config.save_config(
                    {
                        "timezone": "UTC",
                        "notify": {"webhook": {"enabled": True, "url": "https://hook.example/cb"}},
                        "tasks": [config.make_task(task_id="t1", name="Daily", chat_id=-1001, command="/c")],
                    }
                )
                (Path(tmp) / "state.json").write_text("{corrupt-state", encoding="utf-8")
                alerted = []
                with mock.patch("tgq_cli.notify.dispatch_notifications", side_effect=lambda c, t, b, e: alerted.append((t, b)) or []), \
                     redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = cli.main(["run", "--scheduled-id=t1"])
                self.assertEqual(rc, 1)
                self.assertEqual(len(alerted), 1)
                self.assertIn("状态文件损坏", alerted[0][0])

        # non-TTY main([]) returns 2 and prints help to stderr
        err = io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=False), redirect_stderr(err):
            self.assertEqual(cli.main([]), 2)
        self.assertIn("usage:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
