import base64
import builtins
import os
import unittest
from unittest import mock

from tgq_cli import qqbot_qr


class QqbotQrTests(unittest.TestCase):
    def test_build_connect_url_encodes_params(self):
        url = qqbot_qr.build_connect_url("task/1 &x", "src a&b", host="q.qq.com")
        self.assertEqual(
            url,
            "https://q.qq.com/qqbot/openclaw/connect.html"
            "?task_id=task%2F1%20%26x&source=src%20a%26b&_wv=2",
        )
        url2 = qqbot_qr.build_connect_url("t1", host="example.com")
        self.assertEqual(
            url2,
            "https://example.com/qqbot/openclaw/connect.html"
            "?task_id=t1&source=&_wv=2",
        )

    @unittest.skipUnless(qqbot_qr.has_crypto(), "cryptography is not installed")
    def test_decrypt_secret_aes_gcm_roundtrip(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = os.urandom(32)
        iv = os.urandom(12)
        plaintext = "secret-绑定-ok"
        ciphertext = AESGCM(key).encrypt(iv, plaintext.encode("utf-8"), None)
        encrypted_b64 = base64.b64encode(iv + ciphertext).decode("ascii")
        key_b64 = base64.b64encode(key).decode("ascii")
        self.assertEqual(
            qqbot_qr.decrypt_secret(encrypted_b64, key_b64),
            plaintext,
        )

    @unittest.skipUnless(qqbot_qr.has_crypto(), "cryptography is not installed")
    def test_decrypt_secret_rejects_short_ciphertext(self):
        key_b64 = base64.b64encode(b"k" * 32).decode("ascii")
        short_b64 = base64.b64encode(b"x" * 28).decode("ascii")
        with self.assertRaises(ValueError) as cm:
            qqbot_qr.decrypt_secret(short_b64, key_b64)
        self.assertIn("too short", str(cm.exception))

    def test_decrypt_secret_missing_cryptography_raises_clear_runtime_error(self):
        real_import = builtins.__import__

        def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "cryptography" or name.startswith("cryptography."):
                raise ImportError("blocked cryptography")
            return real_import(name, globals, locals, fromlist, level)

        key_b64 = base64.b64encode(b"k" * 32).decode("ascii")
        encrypted_b64 = base64.b64encode(b"x" * 32).decode("ascii")
        with mock.patch("builtins.__import__", side_effect=blocked_import):
            with self.assertRaises(RuntimeError) as cm:
                qqbot_qr.decrypt_secret(encrypted_b64, key_b64)
        message = str(cm.exception)
        self.assertIn("cryptography", message)
        self.assertIn("缺少", message)


class QrConnectTests(unittest.TestCase):
    def test_qr_connect_refreshes_after_expired_then_succeeds(self):
        sleep_calls = []
        urls = []
        expired_calls = []
        with mock.patch(
            "tgq_cli.qqbot_qr.create_bind_task",
            side_effect=[("t1", "k1"), ("t2", "k2")],
        ) as m_create, mock.patch(
            "tgq_cli.qqbot_qr.poll_bind_result",
            side_effect=[
                {
                    "status": qqbot_qr.BIND_EXPIRED,
                    "bot_app_id": "",
                    "bot_encrypt_secret": "",
                    "user_openid": "",
                },
                {
                    "status": qqbot_qr.BIND_COMPLETED,
                    "bot_app_id": "app1",
                    "bot_encrypt_secret": "enc2",
                    "user_openid": "u1",
                },
            ],
        ) as m_poll, mock.patch(
            "tgq_cli.qqbot_qr.decrypt_secret", return_value="secret2"
        ) as m_decrypt:
            result = qqbot_qr.qr_connect(
                on_url=urls.append,
                on_expired=lambda: expired_calls.append(1),
                sleep_fn=sleep_calls.append,
                poll_interval=1.0,
            )
        self.assertEqual(
            result,
            {"app_id": "app1", "app_secret": "secret2", "user_openid": "u1"},
        )
        self.assertEqual(m_create.call_count, 2)
        self.assertEqual(m_poll.call_count, 2)
        self.assertEqual(expired_calls, [1])
        self.assertEqual(len(urls), 2)
        self.assertIn("task_id=t1", urls[0])
        self.assertIn("task_id=t2", urls[1])
        m_decrypt.assert_called_once_with("enc2", "k2")
        self.assertEqual(sleep_calls, [])

    def test_qr_connect_raises_after_max_consecutive_errors(self):
        errors = []
        sleeps = []
        with mock.patch(
            "tgq_cli.qqbot_qr.create_bind_task", return_value=("t1", "k1")
        ), mock.patch(
            "tgq_cli.qqbot_qr.poll_bind_result",
            side_effect=[RuntimeError("e1"), RuntimeError("e2"), RuntimeError("e3")],
        ) as m_poll:
            with self.assertRaises(RuntimeError) as cm:
                qqbot_qr.qr_connect(
                    on_error=lambda exc, count: errors.append((str(exc), count)),
                    sleep_fn=sleeps.append,
                    poll_interval=1.0,
                    max_poll_interval=10.0,
                    max_consecutive_errors=3,
                )
        self.assertEqual(str(cm.exception), "e3")
        self.assertEqual(m_poll.call_count, 3)
        self.assertEqual(errors, [("e1", 1), ("e2", 2), ("e3", 3)])
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_qr_connect_raises_when_expired_too_many_times(self):
        expired_calls = []
        with mock.patch(
            "tgq_cli.qqbot_qr.create_bind_task", return_value=("t1", "k1")
        ) as m_create, mock.patch(
            "tgq_cli.qqbot_qr.poll_bind_result",
            return_value={
                "status": qqbot_qr.BIND_EXPIRED,
                "bot_app_id": "",
                "bot_encrypt_secret": "",
                "user_openid": "",
            },
        ) as m_poll:
            with self.assertRaises(RuntimeError) as cm:
                qqbot_qr.qr_connect(
                    on_expired=lambda: expired_calls.append(1),
                    sleep_fn=lambda seconds: None,
                    max_expired_refreshes=2,
                )
        self.assertIn("expired", str(cm.exception).lower())
        self.assertEqual(m_create.call_count, 3)
        self.assertEqual(m_poll.call_count, 3)
        self.assertEqual(len(expired_calls), 2)

    def test_qr_connect_times_out_on_endless_pending(self):
        clock = iter([0.0, 1.0, 2.0, 11.0])
        with mock.patch(
            "tgq_cli.qqbot_qr.create_bind_task", return_value=("t1", "k1")
        ), mock.patch(
            "tgq_cli.qqbot_qr.poll_bind_result",
            return_value={
                "status": qqbot_qr.BIND_PENDING,
                "bot_app_id": "",
                "bot_encrypt_secret": "",
                "user_openid": "",
            },
        ):
            with self.assertRaises(RuntimeError) as cm:
                qqbot_qr.qr_connect(
                    sleep_fn=lambda seconds: None,
                    max_wait_seconds=10.0,
                    monotonic_fn=lambda: next(clock),
                )
        self.assertIn("timed out", str(cm.exception).lower())


if __name__ == "__main__":
    unittest.main()
