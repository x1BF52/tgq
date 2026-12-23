from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager

from .config import async_file_lock, ensure_data_dir, get_data_dir, harden_session_file, session_path

_CMD_BOT_RE = re.compile(r"^/[A-Za-z0-9_]+@([A-Za-z0-9_]{3,})\b")
_SESSION_FILENAMES = ("tgq.session", "tgq.session-journal", "tgq.session-wal", "tgq.session-shm")


def _load_telethon():
    try:
        import telethon
        return telethon
    except ImportError as exc:
        raise RuntimeError("缺少 telethon 依赖，请运行: pip install -r requirements.txt") from exc


def build_proxy_arg(proxy_cfg: dict) -> tuple | None:
    if not isinstance(proxy_cfg, dict):
        return None
    if not proxy_cfg.get("enabled"):
        return None
    host = str(proxy_cfg.get("host") or "").strip()
    if not host:
        raise ValueError("代理已启用但未配置 host")
    try:
        from python_socks import ProxyType
    except ImportError as exc:
        raise RuntimeError("缺少 python-socks 依赖，请运行: pip install -r requirements.txt") from exc
    scheme = str(proxy_cfg.get("scheme") or "socks5").strip().lower()
    scheme_map = {
        "socks5": ProxyType.SOCKS5,
        "socks4": ProxyType.SOCKS4,
        "http": ProxyType.HTTP,
    }
    if scheme not in scheme_map:
        raise ValueError(f"不支持的代理协议: {scheme}（仅支持 socks5 / socks4 / http）")
    proxy_type = scheme_map[scheme]
    raw_port = proxy_cfg.get("port")
    if raw_port in (None, ""):
        port = 1080
    elif isinstance(raw_port, (bool, float)):
        raise ValueError(f"代理端口无效: {raw_port}（需为 1~65535 的整数）")
    elif isinstance(raw_port, int):
        port = raw_port
    elif isinstance(raw_port, str) and re.fullmatch(r"\s*\d+\s*", raw_port):
        port = int(raw_port.strip())
    else:
        raise ValueError(f"代理端口无效: {raw_port}（需为 1~65535 的整数）")
    if not (1 <= port <= 65535):
        raise ValueError(f"代理端口无效: {port}（需为 1~65535 的整数）")
    username = str(proxy_cfg.get("username") or "").strip() or None
    password = str(proxy_cfg.get("password") or "") or None
    return (proxy_type, host, port, True, username, password)


def create_client(cfg: dict):
    telethon = _load_telethon()
    tg = cfg.get("telegram") if isinstance(cfg, dict) else {}
    if not isinstance(tg, dict):
        tg = {}
    api_id = tg.get("api_id")
    api_hash = str(tg.get("api_hash") or "").strip()
    if not api_id or not api_hash:
        raise RuntimeError("请先配置 Telegram api_id 和 api_hash")
    try:
        api_id_int = int(api_id)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("api_id 必须是正整数") from exc
    ensure_data_dir()
    proxy = build_proxy_arg(cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {})
    old_umask = os.umask(0o077)
    try:
        client = telethon.TelegramClient(
            str(session_path()),
            api_id_int,
            api_hash,
            proxy=proxy,
        )
    finally:
        os.umask(old_umask)
        harden_session_file()
    return client


@asynccontextmanager
async def _open_client_unlocked(cfg: dict):
    client = create_client(cfg)
    try:
        await client.connect()
    finally:
        harden_session_file()
    try:
        yield client
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        harden_session_file()


@asynccontextmanager
async def open_client(cfg: dict):
    async with async_file_lock("session.lock"):
        async with _open_client_unlocked(cfg) as client:
            yield client


def _format_user(me: object) -> str:
    first = str(getattr(me, "first_name", "") or "").strip()
    last = str(getattr(me, "last_name", "") or "").strip()
    name = " ".join(part for part in (first, last) if part).strip()
    username = str(getattr(me, "username", "") or "").strip()
    if username:
        return f"{name} (@{username})"
    return f"{name} ({getattr(me, 'id', '')})"


async def login_interactive(cfg: dict, *, ask_fn, ask_secret_fn, info_fn, ok_fn) -> str:
    async with open_client(cfg) as client:
        if not await client.is_user_authorized():
            tg = cfg.setdefault("telegram", {})
            phone = str(tg.get("phone") or "").strip()
            if not phone:
                phone = str(ask_fn("请输入 Telegram 手机号（含国家码，如 +8613800000000）") or "").strip()
                tg["phone"] = phone
            info_fn("正在发送验证码...")
            await client.send_code_request(phone)
            code = str(ask_fn("请输入收到的验证码") or "").strip()
            try:
                await client.sign_in(phone=phone, code=code)
            except Exception as exc:
                names = {cls.__name__ for cls in type(exc).__mro__}
                if "SessionPasswordNeededError" in names:
                    password = ask_secret_fn("请输入两步验证密码（2FA）") or ""
                    await client.sign_in(password=password)
                else:
                    raise
        me = await client.get_me()
        display = _format_user(me)
        harden_session_file()
        ok_fn(f"登录成功: {display}")
        return display


async def get_login_status(cfg: dict) -> tuple[bool, str]:
    async with open_client(cfg) as client:
        if not await client.is_user_authorized():
            return False, "未登录"
        me = await client.get_me()
        return True, _format_user(me)


def _remove_session_files() -> list[str]:
    data_dir = get_data_dir()
    errors: list[str] = []
    for name in _SESSION_FILENAMES:
        path = data_dir / name
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    return errors


async def logout(cfg: dict, *, local_only: bool = False) -> dict:
    remote_ok = False
    remote_error = ""
    async with async_file_lock("session.lock"):
        if not local_only:
            try:
                async with _open_client_unlocked(cfg) as client:
                    if await client.is_user_authorized():
                        revoked = await client.log_out()
                        if revoked is False:
                            remote_error = "Telegram 服务端未确认注销"
                        else:
                            remote_ok = True
                    else:
                        remote_ok = True
            except Exception as exc:
                remote_error = str(exc)[:200]
        local_errors = _remove_session_files()
    return {
        "remote_ok": remote_ok,
        "remote_error": remote_error,
        "local_removed": not local_errors,
        "local_error": "; ".join(local_errors),
    }


async def list_groups(cfg: dict, limit: int = 50) -> list[dict]:
    async with open_client(cfg) as client:
        dialogs = await client.get_dialogs(limit=limit)
        groups: list[dict] = []
        for dialog in dialogs or []:
            if not getattr(dialog, "is_group", False):
                continue
            entity = getattr(dialog, "entity", None)
            groups.append(
                {
                    "id": getattr(dialog, "id", None),
                    "title": getattr(dialog, "name", "") or "",
                    "username": getattr(entity, "username", "") or "",
                    "is_channel": bool(getattr(dialog, "is_channel", False)),
                }
            )
        return groups


def _parse_chat_target(chat_id: object) -> object:
    if isinstance(chat_id, int):
        return chat_id
    text = str(chat_id if chat_id is not None else "").strip()
    if text and (text.lstrip("-").isdigit()) and text not in ("-", ""):
        try:
            return int(text)
        except ValueError:
            return text
    return text


def _extract_message_text(event: object) -> str:
    raw = getattr(event, "raw_text", None)
    if isinstance(raw, str):
        return raw
    message = getattr(event, "message", None)
    if isinstance(message, str):
        return message
    if message is not None:
        inner = getattr(message, "message", None)
        if isinstance(inner, str):
            return inner
    text = getattr(event, "text", None)
    return text if isinstance(text, str) else ""


async def _resolve_chat_entity(client, target):
    try:
        return await client.get_input_entity(target)
    except ValueError:
        get_dialogs = getattr(client, "get_dialogs", None)
        if callable(get_dialogs):
            try:
                await get_dialogs(limit=200)
                return await client.get_input_entity(target)
            except ValueError:
                pass
        get_entity = getattr(client, "get_entity", None)
        if callable(get_entity):
            return await get_entity(target)
        raise


async def send_checkin(client, task: dict) -> dict:
    try:
        from telethon import events
    except ImportError as exc:
        raise RuntimeError("缺少 telethon 依赖，请运行: pip install -r requirements.txt") from exc

    target = _parse_chat_target(task.get("chat_id"))
    entity = await _resolve_chat_entity(client, target)
    command = str(task.get("command") or "")
    try:
        wait_reply = max(0, int(task.get("wait_reply", 15) or 0))
    except (TypeError, ValueError):
        wait_reply = 15
    reply_from = str(task.get("reply_from") or "").strip().lstrip("@").lower()
    cmd_match = _CMD_BOT_RE.match(command.strip())
    inferred_bot = cmd_match.group(1).lower() if (not reply_from and cmd_match) else ""

    if wait_reply <= 0:
        sent = await client.send_message(entity, command)
        return {"ok": True, "reply": "", "message_id": getattr(sent, "id", None)}

    sent_box: dict[str, object] = {"sent": None}
    reply_box = {"text": ""}
    fallback_box = {"text": ""}
    done = asyncio.Event()
    pending: list[object] = []

    async def get_sender_info(event: object) -> tuple[str, object, bool | None]:
        try:
            sender = getattr(event, "sender", None)
        except Exception:
            sender = None
        if sender is None:
            get_sender = getattr(event, "get_sender", None)
            if callable(get_sender):
                try:
                    sender = await get_sender()
                except Exception:
                    sender = None
        username = ""
        sender_id = None
        is_bot = None
        if sender is not None:
            username = str(getattr(sender, "username", "") or "").strip().lstrip("@").lower()
            sender_id = getattr(sender, "id", None)
            raw_bot = getattr(sender, "bot", None)
            if isinstance(raw_bot, bool):
                is_bot = raw_bot
        if sender_id is None:
            sender_id = getattr(event, "sender_id", None)
        return username, sender_id, is_bot

    async def sender_matches(event: object, sent: object, expected: str, *, require_after: bool = True) -> bool:
        if not expected:
            return False
        username, sender_id, _ = await get_sender_info(event)
        matched = (username and expected == username) or (
            sender_id is not None and expected == str(sender_id)
        )
        if not matched:
            return False
        if not require_after:
            return True
        event_id = getattr(event, "id", None)
        sent_id = getattr(sent, "id", None)
        if event_id is not None and sent_id is not None:
            try:
                return int(event_id) > int(sent_id)
            except (TypeError, ValueError):
                return True
        event_date = getattr(event, "date", None)
        sent_date = getattr(sent, "date", None)
        if event_date is not None and sent_date is not None:
            try:
                return event_date >= sent_date
            except TypeError:
                return True
        return True

    async def matches(event: object, sent: object) -> tuple[bool, bool]:
        """Return (is_direct_match, is_fallback_match)."""
        sent_id = getattr(sent, "id", None)
        reply_id = getattr(event, "reply_to_msg_id", None)
        if sent_id is not None and reply_id is not None and reply_id != sent_id:
            return False, False
        is_reply = sent_id is not None and reply_id == sent_id
        if reply_from:
            if is_reply:
                return await sender_matches(event, sent, reply_from, require_after=False), False
            return await sender_matches(event, sent, reply_from, require_after=True), False
        if is_reply:
            if inferred_bot:
                username, _, _ = await get_sender_info(event)
                return bool(username) and username == inferred_bot, False
            _, _, is_bot = await get_sender_info(event)
            return is_bot is True, False
        # Non-reply message from explicitly inferred @BotName: record as fallback if no direct reply arrives
        if inferred_bot and reply_id is None:
            if await sender_matches(event, sent, inferred_bot, require_after=True):
                return False, True
        return False, False

    async def handle_event(event: object, sent: object) -> None:
        direct, fallback = await matches(event, sent)
        if direct:
            reply_box["text"] = _extract_message_text(event)
            done.set()
        elif fallback and not fallback_box["text"]:
            fallback_box["text"] = _extract_message_text(event)

    async def handler(event) -> None:
        if done.is_set():
            return
        sent = sent_box.get("sent")
        if sent is None:
            pending.append(event)
            return
        await handle_event(event, sent)

    client.add_event_handler(handler, events.NewMessage(chats=entity, incoming=True))
    sent = None
    try:
        sent = await client.send_message(entity, command)
        sent_box["sent"] = sent
        for event in pending:
            if done.is_set():
                break
            await handle_event(event, sent)
        pending.clear()
        if not done.is_set():
            try:
                await asyncio.wait_for(done.wait(), timeout=wait_reply)
            except asyncio.TimeoutError:
                pass
    finally:
        client.remove_event_handler(handler)
    return {
        "ok": True,
        "reply": reply_box["text"] or fallback_box["text"],
        "message_id": getattr(sent, "id", None),
    }


async def send_saved_message(client, text: str) -> dict:
    try:
        await client.send_message("me", text)
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}
