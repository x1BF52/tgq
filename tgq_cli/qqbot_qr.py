from __future__ import annotations

import base64
import inspect
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import notify as _notify

BIND_NONE = 0
BIND_PENDING = 1
BIND_COMPLETED = 2
BIND_EXPIRED = 3

_direct_opener = _notify._direct_opener
_ORIG_DIRECT_OPENER = _notify._direct_opener


def _get_direct_opener():
    if _direct_opener is not _ORIG_DIRECT_OPENER:
        return _direct_opener(False)
    return _notify._direct_opener(False)


def has_crypto() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except Exception:
        return False


def generate_bind_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def decrypt_secret(encrypted_b64: str, key_b64: str) -> str:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "缺少 cryptography 依赖，无法解密 QQ 绑定结果；请执行: pip install cryptography"
        ) from exc
    try:
        key = base64.b64decode(key_b64)
        raw = base64.b64decode(encrypted_b64)
    except Exception as exc:
        raise ValueError("invalid base64 data") from exc
    if len(raw) <= 28:
        raise ValueError("encrypted secret too short")
    iv = raw[:12]
    ciphertext_and_tag = raw[12:]
    try:
        plaintext = AESGCM(key).decrypt(iv, ciphertext_and_tag, None)
    except Exception as exc:
        raise ValueError("failed to decrypt secret") from exc
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("decrypted secret is not valid utf-8") from exc


def build_connect_url(task_id: str, source: str = "", host: str = "q.qq.com") -> str:
    task = urllib.parse.quote(str(task_id), safe="")
    src = urllib.parse.quote(str(source), safe="")
    return f"https://{host}/qqbot/openclaw/connect.html?task_id={task}&source={src}&_wv=2"


def _post_json(url: str, payload: dict, *, timeout: int = 10, opener: object | None = None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    op = opener if opener is not None else _get_direct_opener()
    try:
        resp = op.open(req, timeout=timeout)  # type: ignore[attr-defined]
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} from {url}") from exc
    except Exception as exc:
        raise RuntimeError(f"request failed: {exc}") from exc
    try:
        status = getattr(resp, "status", None)
        if status is None:
            getcode = getattr(resp, "getcode", None)
            status = getcode() if callable(getcode) else 200
        text, read_err, truncated = _notify._read_body_limited(resp)
        if read_err is not None:
            raise RuntimeError(read_err)
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    if not (200 <= int(status or 0) < 300):
        raise RuntimeError(f"HTTP {status} from {url}")
    if truncated:
        raise RuntimeError("response body too large")
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError("invalid json response") from exc


def _check_retcode(data: object, default_msg: str) -> dict:
    if not isinstance(data, dict):
        raise RuntimeError(default_msg)
    try:
        ok_code = int(data.get("retcode")) == 0
    except (TypeError, ValueError):
        ok_code = False
    if not ok_code:
        raise RuntimeError(str(data.get("msg") or default_msg))
    payload = data.get("data")
    return payload if isinstance(payload, dict) else {}


def create_bind_task(
    host: str = "q.qq.com",
    timeout: int = 10,
    opener: object | None = None,
) -> tuple[str, str]:
    key = generate_bind_key()
    data = _post_json(
        f"https://{host}/lite/create_bind_task",
        {"key": key},
        timeout=timeout,
        opener=opener,
    )
    payload = _check_retcode(data, "create_bind_task failed")
    task_id = payload.get("task_id")
    if not task_id:
        raise RuntimeError("create_bind_task failed")
    return str(task_id), key


def poll_bind_result(
    task_id: str,
    host: str = "q.qq.com",
    timeout: int = 10,
    opener: object | None = None,
) -> dict:
    data = _post_json(
        f"https://{host}/lite/poll_bind_result",
        {"task_id": task_id},
        timeout=timeout,
        opener=opener,
    )
    payload = _check_retcode(data, "poll_bind_result failed")
    status_raw = payload.get("status", BIND_NONE)
    try:
        status = int(status_raw)
    except (TypeError, ValueError):
        status = BIND_NONE
    return {
        "status": status,
        "bot_app_id": str(payload.get("bot_appid") or ""),
        "bot_encrypt_secret": str(payload.get("bot_encrypt_secret") or ""),
        "user_openid": str(payload.get("user_openid") or ""),
    }


def _accepts_two_args(callback) -> bool:
    try:
        sig = inspect.signature(callback)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            positional += 1
    return positional >= 2


def _call_on_url(callback, url: str, task_id: str) -> None:
    if callback is None:
        return
    if _accepts_two_args(callback):
        callback(url, task_id)
    else:
        callback(url)


def _call_on_error(callback, exc: Exception, count: int) -> None:
    if callback is None:
        return
    if _accepts_two_args(callback):
        callback(exc, count)
    else:
        callback(exc)


def qr_connect(
    *,
    on_url=None,
    on_expired=None,
    on_error=None,
    poll_interval: float = 2.0,
    max_poll_interval: float = 30.0,
    max_consecutive_errors: int = 10,
    max_expired_refreshes: int = 5,
    max_wait_seconds: float = 600.0,
    host: str = "q.qq.com",
    timeout: int = 10,
    opener: object | None = None,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict:
    expired_count = 0
    consecutive_errors = 0
    deadline = monotonic_fn() + max_wait_seconds if max_wait_seconds > 0 else None
    while True:
        if deadline is not None and monotonic_fn() >= deadline:
            raise RuntimeError("QR bind timed out")
        task_id, key = create_bind_task(host=host, timeout=timeout, opener=opener)
        url = build_connect_url(task_id, "", host)
        _call_on_url(on_url, url, task_id)
        while True:
            if deadline is not None and monotonic_fn() >= deadline:
                raise RuntimeError("QR bind timed out")
            try:
                res = poll_bind_result(task_id, host=host, timeout=timeout, opener=opener)
                consecutive_errors = 0
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                consecutive_errors += 1
                _call_on_error(on_error, exc, consecutive_errors)
                if consecutive_errors >= max_consecutive_errors:
                    raise
                delay = min(poll_interval * (2 ** (consecutive_errors - 1)), max_poll_interval)
                sleep_fn(delay)
                continue
            if res["status"] == BIND_COMPLETED:
                app_secret = decrypt_secret(res["bot_encrypt_secret"], key)
                return {
                    "app_id": res["bot_app_id"],
                    "app_secret": app_secret,
                    "user_openid": res["user_openid"],
                }
            if res["status"] == BIND_EXPIRED:
                expired_count += 1
                if expired_count > max_expired_refreshes:
                    raise RuntimeError("QR bind expired too many times")
                if on_expired is not None:
                    on_expired()
                break
            sleep_fn(poll_interval)
