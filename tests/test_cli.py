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


if __name__ == "__main__":
    unittest.main()
