from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__

DEFAULT_USER_AGENT = f"tgq/{__version__}"

QQ_TOKEN_URL = "https://api.bot.qq.com/app/getAppAccessToken"
QQ_TOKEN_HOSTS = {"api.bot.qq.com", "bots.qq.com"}
QQ_API_BASE = "https://api.bot.qq.com"
QQ_SANDBOX_BASE = "https://sandbox.api.sgroup.qq.com"
QQ_AUTH_CODES = {11244, 11281, 11282}
QQ_MARKDOWN_FALLBACK_CODES = {40054008}
QQ_SCENES = {"c2c", "group", "channel", "dms"}
QQ_TIMEOUT = 10
MAX_HTTP_RESPONSE_BYTES = 64 * 1024
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_RESERVED_WEBHOOK_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "te",
    "upgrade",
    "proxy-authorization",
})

_QQ_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>()]+", re.IGNORECASE)

_qq_lock = threading.Lock()
_qq_tokens: dict[str, tuple[str, float, float, int]] = {}
_qq_gen = 0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def _direct_opener(allow_redirect: bool = False):
    handlers: list[urllib.request.BaseHandler] = [urllib.request.ProxyHandler({})]
    if not allow_redirect:
        handlers.append(_NoRedirectHandler())
    return urllib.request.build_opener(*handlers)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def is_valid_https_url(raw: str) -> bool:
    try:
        text = str(raw).strip()
        if not text or _has_control_chars(text) or any(ch.isspace() for ch in text):
            return False
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() != "https":
            return False
        if parsed.username or parsed.password:
            return False
        host = parsed.hostname
        if not host or any(ch.isspace() for ch in host):
            return False
        _ = parsed.port
        return True
    except Exception:
        return False


def is_valid_qq_api_base(raw: str) -> bool:
    text = str(raw).strip()
    if not is_valid_https_url(text):
        return False
    if "?" in text or "#" in text:
        return False
    return True


def is_valid_webhook_url(raw: str) -> bool:
    try:
        text = str(raw).strip()
        if not text or _has_control_chars(text) or any(ch.isspace() for ch in text):
            return False
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False
        host = parsed.hostname
        if not host or any(ch.isspace() for ch in host):
            return False
        _ = parsed.port
        return True
    except Exception:
        return False


def validate_webhook_headers(raw_headers: object) -> tuple[dict[str, str], str]:
    if raw_headers is None or raw_headers == "":
        return {}, ""
    parsed_headers = raw_headers
    if isinstance(raw_headers, str):
        text = raw_headers.strip()
        if not text:
            return {}, ""
        try:
            parsed_headers = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return {}, "invalid webhook headers"
    if not isinstance(parsed_headers, dict):
        return {}, "invalid webhook headers"
    out: dict[str, str] = {}
    for key, value in parsed_headers.items():
        if key is None or value is None or isinstance(value, (dict, list)):
            return {}, f"invalid webhook header value for {key}"
        k = str(key).strip()
        v = str(value)
        if not k or not _HEADER_NAME_RE.fullmatch(k):
            return {}, f"invalid webhook header name: {k[:40]}"
        if k.lower() in _RESERVED_WEBHOOK_HEADERS:
            return {}, f"disallowed webhook header: {k}"
        if _has_control_chars(v) or v != v.strip():
            return {}, f"invalid webhook header value for {k}"
        out[k] = v
    return out, ""


_is_valid_webhook_url = is_valid_webhook_url


def sanitize_qq_urls(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        url = match.group(0)
        url = url.replace("://", ":\u200b//")
        url = url.replace(".", ".\u200b")
        return url

    return _QQ_URL_RE.sub(repl, str(text))


def format_qq_markdown(title: str, body: str) -> str:
    title_text = str(title or "").strip()
    body_text = str(body or "")
    parts: list[str] = []
    if title_text:
        parts.append(f"### {title_text}")
    if body_text:
        parts.append(body_text)
    return "\n\n".join(parts)


def _read_body_limited(resp: object, max_bytes: int = MAX_HTTP_RESPONSE_BYTES) -> tuple[str, str | None, bool]:
    try:
        read_fn = getattr(resp, "read")
        try:
            raw = read_fn(max_bytes + 1)
        except TypeError:
            raw = read_fn()
    except Exception as exc:
        return "", f"read failed: {str(exc)[:180]}", False
    if isinstance(raw, bytes):
        truncated = len(raw) > max_bytes
        if truncated:
            raw = raw[:max_bytes]
        return raw.decode("utf-8", "replace"), None, truncated
    if raw is None:
        return "", None, False
    text = str(raw)
    truncated = len(text) > max_bytes
    return text[:max_bytes], None, truncated


def _read_body(resp: object) -> str:
    body, _, _ = _read_body_limited(resp)
    return body


def _content_type(headers: object) -> str:
    if not headers:
        return ""
    try:
        value = headers.get("Content-Type") or headers.get("content-type") or ""  # type: ignore[attr-defined]
    except Exception:
        value = ""
    return str(value)


def _http_request(
    req: urllib.request.Request,
    *,
    opener: object | None = None,
    timeout: int = 10,
    allow_redirect: bool = False,
) -> dict:
    op = opener if opener is not None else _direct_opener(allow_redirect=allow_redirect)
    try:
        resp = op.open(req, timeout=timeout)  # type: ignore[attr-defined]
    except urllib.error.HTTPError as exc:
        try:
            body, _, truncated = _read_body_limited(exc)
            return {
                "status": int(getattr(exc, "code", 0) or 0),
                "body": body,
                "content_type": _content_type(getattr(exc, "headers", None)),
                "error": None,
                "truncated": truncated,
            }
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except Exception as exc:
        return {"status": None, "body": "", "content_type": "", "error": str(exc)[:200], "truncated": False}
    try:
        status = getattr(resp, "status", None)
        if status is None:
            getcode = getattr(resp, "getcode", None)
            status = getcode() if callable(getcode) else 0
        body, read_error, truncated = _read_body_limited(resp)
        if read_error is not None:
            return {
                "status": None,
                "body": "",
                "content_type": _content_type(getattr(resp, "headers", None)),
                "error": read_error,
                "truncated": False,
            }
        return {
            "status": int(status or 0),
            "body": body,
            "content_type": _content_type(getattr(resp, "headers", None)),
            "error": None,
            "truncated": truncated,
        }
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def _post_json_raw(
    url: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    opener: object | None = None,
    timeout: int = QQ_TIMEOUT,
) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if headers:
        for key, value in headers.items():
            if key.lower() == "user-agent":
                req_headers.pop("User-Agent", None)
            req_headers[key] = value
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    res = _http_request(req, opener=opener, timeout=timeout, allow_redirect=False)
    status = res.get("status")
    if status is None:
        return {
            "status": None,
            "parsed": False,
            "data": None,
            "raw": "",
            "error": res.get("error") or "request failed",
        }
    raw = res.get("body") or ""
    if raw.strip() == "":
        return {"status": status, "parsed": True, "data": None, "raw": raw, "error": None}
    try:
        data_obj = json.loads(raw)
        return {"status": status, "parsed": True, "data": data_obj, "raw": raw, "error": None}
    except (json.JSONDecodeError, ValueError):
        return {"status": status, "parsed": False, "data": None, "raw": raw, "error": None}


def _truthy(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return bool(value)


def _code_to_int(code: object) -> int | None:
    if code is None or isinstance(code, bool):
        return None
    if isinstance(code, (int, float)):
        try:
            number = float(code)
            return int(number) if number.is_integer() else None
        except (OverflowError, ValueError):
            return None
    text = str(code).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        try:
            number = float(text)
            return int(number) if number.is_integer() else None
        except (OverflowError, ValueError):
            return None


def reset_qq_cache() -> None:
    global _qq_gen
    with _qq_lock:
        _qq_tokens.clear()
        _qq_gen += 1


def _resolve_token_url(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if not text:
        return QQ_TOKEN_URL, ""
    if not is_valid_qq_api_base(text):
        return "", "invalid HTTPS URL"
    try:
        host = (urllib.parse.urlsplit(text).hostname or "").rstrip(".").lower()
    except Exception:
        return "", "invalid HTTPS URL"
    if host not in QQ_TOKEN_HOSTS:
        return "", "invalid token_url host"
    return text.rstrip("/"), ""


def qq_access_token(cfg: dict, failed_token: str | None = None, *, opener: object | None = None) -> dict:
    app_id = str(cfg.get("app_id") or "").strip()
    app_secret = str(cfg.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        return {"ok": False, "error": "QQ Bot 未配置 app_id 或 app_secret"}
    raw_token_url = str(cfg.get("token_url") or "").strip()
    token_url, url_error = _resolve_token_url(raw_token_url)
    if url_error:
        return {"ok": False, "error": url_error}

    secret_hash = hashlib.sha256(app_secret.encode("utf-8")).hexdigest()[:16]
    cache_key = f"{token_url}|{app_id}|{secret_hash}"
    now = time.time()

    global _qq_gen
    with _qq_lock:
        cached = _qq_tokens.get(cache_key)
        if failed_token:
            if cached and cached[0] != failed_token and now < cached[2]:
                return {"ok": True, "token": cached[0]}
            _qq_tokens.pop(cache_key, None)
        else:
            if cached and now < cached[2]:
                return {"ok": True, "token": cached[0]}
            if cached:
                _qq_tokens.pop(cache_key, None)
        _qq_gen += 1
        gen = _qq_gen

    res = _post_json_raw(
        token_url,
        {"appId": app_id, "clientSecret": app_secret},
        opener=opener,
    )
    status = res.get("status")
    if status is None:
        return {"ok": False, "error": res.get("error") or "failed to get QQ access_token"}
    if not res.get("parsed"):
        return {"ok": False, "status": status, "error": "invalid json response"}
    data = res.get("data")
    if not isinstance(data, dict):
        data = {}
    raw_token = data.get("access_token")
    token = raw_token.strip() if isinstance(raw_token, str) else ""
    if not (200 <= status < 300) or not token:
        message = None
        for key in ("message", "msg"):
            value = data.get(key)
            if value not in (None, ""):
                message = str(value)
                break
        if not message:
            message = "failed to get QQ access_token" if 200 <= status < 300 else f"HTTP {status}"
        return {"ok": False, "status": status, "error": message[:200]}

    raw_ttl = data.get("expires_in")
    try:
        if raw_ttl is None or raw_ttl == "":
            ttl = 7200
        else:
            ttl = int(float(raw_ttl)) or 7200
    except (TypeError, ValueError):
        ttl = 7200
    ttl = max(10, ttl)
    expires_at = time.time() + ttl
    refresh_at = expires_at - min(60.0, ttl / 2.0)

    with _qq_lock:
        prev = _qq_tokens.get(cache_key)
        if prev is None or prev[3] <= gen:
            _qq_tokens.pop(cache_key, None)
            _qq_tokens[cache_key] = (token, expires_at, refresh_at, gen)
        if len(_qq_tokens) > 50:
            t_now = time.time()
            for key in [k for k, v in _qq_tokens.items() if v[1] <= t_now]:
                _qq_tokens.pop(key, None)
            while len(_qq_tokens) > 50:
                oldest = next(iter(_qq_tokens))
                _qq_tokens.pop(oldest, None)
    return {"ok": True, "token": token}


# Backwards-friendly alias for callers that prefer a getter-style name.
get_qq_access_token = qq_access_token


def _qq_post_message(
    url: str,
    payload: dict,
    *,
    headers: dict[str, str] | None = None,
    opener: object | None = None,
) -> dict:
    res = _post_json_raw(url, payload, headers=headers, opener=opener)
    status = res.get("status")
    if status is None:
        return {"ok": False, "status": None, "error": res.get("error") or "request failed"}
    raw = res.get("raw") or ""
    is_ok_status = 200 <= status < 300
    if not res.get("parsed"):
        if is_ok_status:
            return {"ok": False, "status": status, "error": "invalid json response"}
        return {"ok": False, "status": status, "error": (raw or f"HTTP {status}")[:200]}
    data = res.get("data")
    code = None
    if isinstance(data, dict):
        for key in ("code", "errcode", "err_code", "StatusCode"):
            if key in data and data[key] is not None:
                code = data[key]
                break
    if code is None:
        code_ok = True
    else:
        num_code = _code_to_int(code)
        code_ok = num_code in (0, 200)
    ok_body = not (isinstance(data, dict) and data.get("ok") is False) and code_ok
    if is_ok_status and ok_body:
        return {"ok": True, "status": status}
    message = None
    if isinstance(data, dict):
        for key in ("msg", "errmsg", "description", "errorDescription", "message"):
            value = data.get(key)
            if value is not None and str(value).strip() != "":
                message = str(value)
                break
    if message:
        error = message
    elif is_ok_status:
        error = f"code {code}" if code is not None and str(code) != "" else "request rejected"
    else:
        error = f"HTTP {status}"
    return {"ok": False, "status": status, "code": code, "error": error[:200]}


def _can_fallback_from_markdown(res: dict) -> bool:
    if res.get("auth_error"):
        return False
    status = res.get("status")
    if not isinstance(status, int):
        return False
    if status == 429 or status >= 500:
        return False
    code = _code_to_int(res.get("code"))
    if code is not None and code in QQ_MARKDOWN_FALLBACK_CODES:
        return True
    if status in (400, 403):
        error = str(res.get("error") or "")
        if re.search(r"markdown|msg_type|not allowed|no permission|无权限|不支持", error, re.IGNORECASE):
            return True
    return False


def _clean_result(res: dict) -> dict:
    out: dict = {"ok": bool(res.get("ok"))}
    if res.get("status") is not None:
        out["status"] = res.get("status")
    if res.get("error"):
        out["error"] = str(res.get("error"))[:200]
    return out


def send_qq_bot(cfg: dict, title: str = "", body: str = "", *, opener: object | None = None) -> dict:
    if isinstance(title, dict) and not body:
        message = title
        title = str(message.get("title", "") or "")
        body = str(message.get("body", "") or "")
    title = str(title or "")
    body = str(body or "")
    if not isinstance(cfg, dict):
        return {"ok": False, "error": "channel not configured"}

    app_id = str(cfg.get("app_id") or "").strip()
    app_secret = str(cfg.get("app_secret") or "").strip()
    scene = str(cfg.get("scene") or "c2c").strip().lower()
    target = str(cfg.get("target") or "").strip()
    if not app_id or not app_secret or not target or scene not in QQ_SCENES:
        return {"ok": False, "error": "channel not configured"}

    raw_token_url = str(cfg.get("token_url") or "").strip()
    if raw_token_url:
        _, token_error = _resolve_token_url(raw_token_url)
        if token_error:
            return {"ok": False, "error": token_error}
    server = str(cfg.get("server") or "").strip()
    if server and not is_valid_qq_api_base(server):
        return {"ok": False, "error": "invalid HTTPS URL"}

    sandbox = _truthy(cfg.get("sandbox"), False)
    markdown = _truthy(cfg.get("markdown", True), True)
    sanitize_urls = _truthy(cfg.get("sanitize_urls", True), True)
    base = (server or (QQ_SANDBOX_BASE if sandbox else QQ_API_BASE)).rstrip("/")
    encoded_target = urllib.parse.quote(target, safe="")
    if scene == "group":
        path = f"/v2/groups/{encoded_target}/messages"
    elif scene == "channel":
        path = f"/channels/{encoded_target}/messages"
    elif scene == "dms":
        path = f"/dms/{encoded_target}/messages"
    else:
        path = f"/v2/users/{encoded_target}/messages"

    is_v2 = scene in ("c2c", "group")
    raw_text = f"{title}\n{body}" if body else title
    plain_text = sanitize_qq_urls(raw_text) if (is_v2 and sanitize_urls) else raw_text
    use_markdown = is_v2 and markdown

    def post_with_auth(payload: dict) -> dict:
        failed_token: str | None = None
        for attempt in range(2):
            auth = qq_access_token(cfg, failed_token, opener=opener)
            if not auth.get("ok"):
                return {
                    "ok": False,
                    "status": auth.get("status"),
                    "error": auth.get("error"),
                    "auth_error": True,
                }
            token = str(auth["token"])
            res = _qq_post_message(
                base + path,
                payload,
                headers={"Authorization": f"QQBot {token}"},
                opener=opener,
            )
            if res.get("ok"):
                return {"ok": True, "status": res.get("status")}
            code = _code_to_int(res.get("code"))
            auth_failed = res.get("status") == 401 or (code is not None and code in QQ_AUTH_CODES)
            if not auth_failed or attempt > 0:
                out = dict(res)
                out["auth_error"] = bool(auth_failed)
                return out
            failed_token = token
        return {"ok": False, "error": "QQ Bot send failed", "auth_error": False}

    if use_markdown:
        md_res = post_with_auth({"msg_type": 2, "markdown": {"content": format_qq_markdown(title, body)}})
        if md_res.get("ok") or not _can_fallback_from_markdown(md_res):
            return _clean_result(md_res)
        plain_res = post_with_auth({"msg_type": 0, "content": plain_text})
        if not plain_res.get("ok"):
            md_error = md_res.get("error") or md_res.get("status")
            plain_error = plain_res.get("error") or plain_res.get("status")
            return {
                "ok": False,
                "status": plain_res.get("status"),
                "error": f"markdown: {md_error}; plain: {plain_error}"[:200],
            }
        return {"ok": True, "status": plain_res.get("status")}

    payload = {"msg_type": 0, "content": plain_text} if is_v2 else {"content": raw_text}
    return _clean_result(post_with_auth(payload))


def send_webhook(
    cfg_wh: dict,
    title: str,
    body: str,
    event: dict,
    *,
    opener: object | None = None,
) -> dict:
    if not isinstance(cfg_wh, dict):
        return {"ok": False, "error": "channel not configured"}
    url = str(cfg_wh.get("url") or "").strip()
    if not is_valid_webhook_url(url):
        return {"ok": False, "error": "invalid webhook URL"}

    headers, header_err = validate_webhook_headers(cfg_wh.get("headers"))
    if header_err:
        return {"ok": False, "error": header_err}
    if not any(key.lower() == "content-type" for key in headers):
        headers["Content-Type"] = "application/json"
    if not any(key.lower() == "user-agent" for key in headers):
        headers["User-Agent"] = DEFAULT_USER_AGENT

    payload = {"title": title, "body": body, "event": event}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    res = _http_request(req, opener=opener, timeout=10, allow_redirect=False)
    status = res.get("status")
    if status is None:
        return {"ok": False, "error": res.get("error") or "request failed"}
    raw = res.get("body") or ""
    content_type = (res.get("content_type") or "").lower()
    if not (200 <= status < 300):
        return {
            "ok": False,
            "status": status,
            "error": (raw.strip() or f"HTTP {status}")[:200],
        }
    if raw.strip() == "":
        return {"ok": True, "status": status}
    if "json" in content_type and not res.get("truncated"):
        try:
            json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return {"ok": False, "status": status, "error": "invalid json response"}
    return {"ok": True, "status": status}


def _normalize_result(channel: str, res: object) -> dict:
    if isinstance(res, dict):
        ok_flag = bool(res.get("ok"))
        return {
            "channel": channel,
            "ok": ok_flag,
            "error": "" if ok_flag else str(res.get("error") or "failed")[:200],
        }
    if res is None:
        return {"channel": channel, "ok": True, "error": ""}
    ok_flag = bool(res)
    return {"channel": channel, "ok": ok_flag, "error": "" if ok_flag else "failed"}


def dispatch_notifications(
    cfg: dict,
    title: str,
    body: str,
    event: dict,
    *,
    tg_sender=None,
    only: str | None = None,
    opener: object | None = None,
) -> list[dict]:
    notify_cfg = cfg.get("notify") if isinstance(cfg, dict) else {}
    if not isinstance(notify_cfg, dict):
        notify_cfg = {}

    canonical_only: str | None = None
    if only is not None:
        raw_only = str(only).strip().lower()
        if raw_only in ("tg_saved", "tg"):
            canonical_only = "tg_saved"
        elif raw_only in ("qqbot", "webhook"):
            canonical_only = raw_only
        else:
            return [{"channel": raw_only or str(only), "ok": False, "error": "unknown channel"}]

    results: list[dict] = []

    def wanted(name: str) -> bool:
        return canonical_only is None or canonical_only == name

    def channel_enabled(section: object) -> bool:
        if canonical_only is not None:
            return True
        return bool(section.get("enabled")) if isinstance(section, dict) else False

    if wanted("tg_saved"):
        section = notify_cfg.get("tg_saved")
        if channel_enabled(section):
            try:
                if tg_sender is None:
                    results.append({"channel": "tg_saved", "ok": False, "error": "telegram sender unavailable"})
                else:
                    try:
                        res = tg_sender(title, body)
                    except TypeError:
                        res = tg_sender(f"{title}\n\n{body}")
                    results.append(_normalize_result("tg_saved", res))
            except Exception as exc:
                results.append({"channel": "tg_saved", "ok": False, "error": str(exc)[:200]})

    if wanted("qqbot"):
        section = notify_cfg.get("qqbot")
        if channel_enabled(section):
            try:
                res = send_qq_bot(section if isinstance(section, dict) else {}, title, body, opener=opener)
                results.append(_normalize_result("qqbot", res))
            except Exception as exc:
                results.append({"channel": "qqbot", "ok": False, "error": str(exc)[:200]})

    if wanted("webhook"):
        section = notify_cfg.get("webhook")
        if channel_enabled(section):
            try:
                res = send_webhook(
                    section if isinstance(section, dict) else {},
                    title,
                    body,
                    event,
                    opener=opener,
                )
                results.append(_normalize_result("webhook", res))
            except Exception as exc:
                results.append({"channel": "webhook", "ok": False, "error": str(exc)[:200]})

    return results
