from __future__ import annotations

import asyncio
import copy
import math
import random
import re
from contextlib import AsyncExitStack, nullcontext
from datetime import datetime

from . import config as _config
from . import notify as _notify
from . import tg_client as _tg_client


def append_log(line: str, max_bytes: int = 2 * 1024 * 1024) -> None:
    _config.append_log(line, max_bytes)


def find_task(cfg: dict, key: str):
    return _config.find_task(cfg, key)


def get_tz(tz_name: str):
    return _config.get_tz(tz_name)


def load_state() -> dict:
    return _config.load_state()


def save_state(state: dict) -> None:
    _config.save_state(state)


_DEFAULT_SAVE_STATE = save_state


def _persist_task_state(state: dict, task_id: str, entry: dict) -> None:
    if save_state is not _DEFAULT_SAVE_STATE:
        save_state(state)
        return
    with _config.file_lock("state.lock"):
        latest = load_state()
        latest_tasks = latest.setdefault("tasks", {})
        if not isinstance(latest_tasks, dict):
            latest_tasks = {}
            latest["tasks"] = latest_tasks
        latest_tasks[task_id] = entry
        save_state(latest)


def today_str(tz_name: str, now=None) -> str:
    return _config.today_str(tz_name, now)


def create_client(cfg: dict):
    return _tg_client.create_client(cfg)


async def send_checkin(client, task: dict) -> dict:
    return await _tg_client.send_checkin(client, task)


async def send_saved_message(client, text: str) -> dict:
    return await _tg_client.send_saved_message(client, text)


def dispatch_notifications(cfg: dict, title: str, body: str, event: dict, **kwargs) -> list[dict]:
    return _notify.dispatch_notifications(cfg, title, body, event, **kwargs)


def _timestamp(tz_name: str) -> str:
    return datetime.now(get_tz(tz_name)).strftime("%Y-%m-%d %H:%M:%S")


def _run_at_iso(tz_name: str, now_dt: datetime | None) -> str:
    tz = get_tz(tz_name)
    if now_dt is not None:
        if now_dt.tzinfo is None:
            return now_dt.replace(tzinfo=tz).isoformat(timespec="seconds")
        return now_dt.astimezone(tz).isoformat(timespec="seconds")
    return datetime.now(tz).isoformat(timespec="seconds")


MAX_BALANCE_REGEX_LEN = 200
MAX_BALANCE_REPLY_LEN = 4096

DEFAULT_BALANCE_RE = re.compile(
    r"(?:(?:当前|可用|账户|剩余)?余额|balance)\s*[:：=＝]?\s*(?P<sign1>-?)\s*(?:USD|CNY|RMB|HKD)?\s*[$¥￥€£]?\s*(?P<sign2>-?)(?P<num>\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?)",
    re.IGNORECASE,
)

DEFAULT_DUPLICATE_RE = re.compile(
    r"(?:已签到|已经签到|签到过了|重复签到|请勿重复|already\s+(?:checked\s*in|signed\s*in))",
    re.IGNORECASE,
)
DEFAULT_FAILURE_RE = re.compile(
    r"(?:签到失败|未绑定|未获得|没获得|验证失败|账号异常|黑名单|无权限|封禁|check-?in\s+failed|not\s+(?:signed|checked)\s*in|error\s*:|invalid)",
    re.IGNORECASE,
)
DEFAULT_SUCCESS_RE = re.compile(
    r"(?:签到成功|打卡成功|领取成功|(?<![未没不])获得|check-?in\s+success|(?<!not\s)signed\s*in)",
    re.IGNORECASE,
)

_SEMANTIC_LABELS = {
    "success": "成功",
    "duplicate": "成功（今日已签）",
    "send_only": "已发送",
    "unknown": "结果未知",
    "failure": "失败",
}


def _match_optional_regex(text: str, custom: str, default: re.Pattern[str]) -> bool:
    pat = str(custom or "").strip()
    if pat:
        if len(pat) > MAX_BALANCE_REGEX_LEN:
            return False
        try:
            return bool(re.search(pat, text, re.IGNORECASE))
        except re.error:
            return False
    return bool(default.search(text))


def classify_reply(reply: str, *, wait_reply: int = 15, task: dict | None = None) -> str:
    if wait_reply <= 0:
        return "send_only"
    text = str(reply or "")[:MAX_BALANCE_REPLY_LEN].strip()
    if not text:
        return "unknown"
    cfg = task if isinstance(task, dict) else {}
    if _match_optional_regex(text, str(cfg.get("duplicate_regex") or ""), DEFAULT_DUPLICATE_RE):
        return "duplicate"
    if _match_optional_regex(text, str(cfg.get("failure_regex") or ""), DEFAULT_FAILURE_RE):
        return "failure"
    if _match_optional_regex(text, str(cfg.get("success_regex") or ""), DEFAULT_SUCCESS_RE):
        return "success"
    return "unknown"


def format_balance(value: float) -> str:
    text = f"{float(value):.8f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def extract_balance(reply: str, pattern: str = "") -> float | None:
    text = str(reply or "")[:MAX_BALANCE_REPLY_LEN]
    if not text:
        return None
    custom = str(pattern or "").strip()
    if custom:
        if len(custom) > MAX_BALANCE_REGEX_LEN:
            return None
        try:
            regex = re.compile(custom, re.IGNORECASE)
        except re.error:
            return None
    else:
        regex = DEFAULT_BALANCE_RE
    match = regex.search(text)
    if not match:
        return None
    if not custom:
        sign = "-" if (match.group("sign1") or match.group("sign2")) else ""
        raw = sign + match.group("num")
    else:
        raw = match.group(1) if match.lastindex else match.group(0)
    if raw is None:
        return None
    cleaned = str(raw).strip().replace(",", "")
    if custom and not re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", cleaned):
        num_match = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?", cleaned)
        if not num_match:
            return None
        cleaned = num_match.group(0).replace(",", "")
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _parse_threshold(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _already_ok_today(previous: dict, today: str) -> bool:
    if previous.get("last_ok_date") == today:
        return True
    return previous.get("last_date") == today and previous.get("status") == "ok"


def _build_notification(
    task: dict,
    status: str,
    reply: str,
    error: str,
    run_at: str,
    *,
    semantic_status: str = "",
    balance: float | None = None,
    balance_threshold: float | None = None,
    low_balance: bool = False,
    balance_alert: bool = False,
    balance_recovered: bool = False,
) -> tuple[str, str, dict]:
    task_id = str(task.get("id") or "")
    name = str(task.get("name") or task_id)
    succeeded = status == "ok"
    sem = semantic_status or ("success" if succeeded else "failure")
    sem_label = _SEMANTIC_LABELS.get(sem, "成功" if succeeded else "失败")
    if succeeded and (balance_alert or (low_balance and not balance_recovered and not semantic_status)):
        title = f"⚠️ 余额不足 · TG 签到{sem_label}: {name}"
    elif succeeded and balance_recovered:
        title = f"✅ 余额已恢复 · TG 签到{sem_label}: {name}"
    else:
        title = f"TG 签到{sem_label}: {name}"
    chat_label = str(task.get("chat_title") or task.get("chat_id") or "")
    lines = [
        f"任务: {name} ({task_id})",
        f"目标: {chat_label}",
        f"命令: {task.get('command', '')}",
        f"状态: {sem_label}",
    ]
    if low_balance and balance is not None and balance_threshold is not None:
        lines.append(
            f"⚠️ 余额报警: 当前 {format_balance(balance)} < 阈值 {format_balance(balance_threshold)}"
        )
    elif balance_recovered and balance is not None and balance_threshold is not None:
        lines.append(
            f"✅ 余额恢复: 当前 {format_balance(balance)} >= 阈值 {format_balance(balance_threshold)}"
        )
    if succeeded and reply:
        lines.append(f"回复: {reply}")
    if not succeeded and error:
        lines.append(f"错误: {error}")
    body = "\n".join(lines)
    event = {
        "type": "checkin",
        "task_id": task_id,
        "name": name,
        "status": status,
        "semantic_status": sem,
        "ok": succeeded,
        "chat_id": task.get("chat_id"),
        "chat_title": task.get("chat_title", ""),
        "command": task.get("command", ""),
        "reply": reply,
        "error": error,
        "balance": balance,
        "balance_threshold": balance_threshold,
        "low_balance": low_balance,
        "balance_alert": balance_alert,
        "balance_recovered": balance_recovered,
        "timestamp": run_at,
    }
    return title, body, event


async def run_task(
    task: dict,
    cfg: dict,
    state: dict,
    *,
    client=None,
    force: bool = False,
    no_delay: bool = False,
    sleep_fn=asyncio.sleep,
    randint_fn=random.randint,
    send_fn=None,
    notify_fn=None,
    now_fn=None,
) -> dict:
    task_id = str(task.get("id") or "")
    task_name = str(task.get("name") or task_id)
    use_disk_lock = save_state is _DEFAULT_SAVE_STATE and bool(task_id) and _config.validate_task_id(task_id)
    lock_cm = _config.file_lock(f"run-{task_id}.lock", blocking=False) if use_disk_lock else nullcontext(True)
    with lock_cm as acquired:
        if not acquired:
            return {
                "task_id": task_id,
                "name": task_name,
                "status": "skipped",
                "reason": "already_running",
            }
        return await _run_task_locked(
            task,
            cfg,
            state,
            client=client,
            force=force,
            no_delay=no_delay,
            sleep_fn=sleep_fn,
            randint_fn=randint_fn,
            send_fn=send_fn,
            notify_fn=notify_fn,
            now_fn=now_fn,
        )


async def _run_task_locked(
    task: dict,
    cfg: dict,
    state: dict | None,
    *,
    client=None,
    force: bool = False,
    no_delay: bool = False,
    sleep_fn=asyncio.sleep,
    randint_fn=random.randint,
    send_fn=None,
    notify_fn=None,
    now_fn=None,
) -> dict:
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    now_dt = now_fn() if now_fn is not None else None
    today = today_str(tz_name, now_dt)
    task_id = str(task.get("id") or "")
    task_name = str(task.get("name") or task_id)
    if not isinstance(state, dict):
        state = {"tasks": {}}
    tasks_state = state.setdefault("tasks", {})
    if not isinstance(tasks_state, dict):
        tasks_state = {}
        state["tasks"] = tasks_state
    previous = tasks_state.get(task_id) if isinstance(tasks_state.get(task_id), dict) else {}
    if save_state is _DEFAULT_SAVE_STATE:
        fresh = load_state().get("tasks", {})
        if isinstance(fresh, dict) and isinstance(fresh.get(task_id), dict):
            previous = fresh[task_id]

    if not force and _already_ok_today(previous, today):
        return {
            "task_id": task_id,
            "name": task_name,
            "status": "skipped",
            "reason": "already_checked_in_today",
        }

    if not force and not no_delay:
        try:
            lo = max(0, int(task.get("delay_min", 0) or 0))
        except (TypeError, ValueError):
            lo = 0
        try:
            hi = max(lo, int(task.get("delay_max", 0) or 0))
        except (TypeError, ValueError):
            hi = lo
        delay = randint_fn(lo, hi)
        if delay > 0:
            append_log(f"[{_timestamp(tz_name)}] [{task_id}] 延迟 {delay} 秒后执行")
            await sleep_fn(delay)
            # 延迟可能跨越午夜，重算当前日期并复查幂等
            now_dt = now_fn() if now_fn is not None else None
            today = today_str(tz_name, now_dt)
            if save_state is _DEFAULT_SAVE_STATE:
                fresh = load_state().get("tasks", {})
                if isinstance(fresh, dict) and isinstance(fresh.get(task_id), dict):
                    previous = fresh[task_id]
            if _already_ok_today(previous, today):
                return {
                    "task_id": task_id,
                    "name": task_name,
                    "status": "skipped",
                    "reason": "already_checked_in_today",
                }

    try:
        retries = max(0, int(task.get("retries", 1)))
    except (TypeError, ValueError):
        retries = 1
    try:
        retry_delay = max(1, int(task.get("retry_delay", 120)))
    except (TypeError, ValueError):
        retry_delay = 120

    sender = send_fn if send_fn is not None else send_checkin
    status = "failed"
    reply = ""
    error = ""
    result: dict = {}

    # 仅在 sleep 结束后才按需获取 session.lock 并连接，避免延迟期间阻塞其他并发任务
    client_stack = AsyncExitStack()
    active_client = client
    try:
        if active_client is None and send_fn is None:
            active_client = await client_stack.enter_async_context(_tg_client.open_client(cfg))
            is_auth = getattr(active_client, "is_user_authorized", None)
            if callable(is_auth) and not await is_auth():
                raise RuntimeError("Telegram 未登录，请先执行 tgq login")

        for attempt in range(retries + 1):
            try:
                raw_result = await sender(active_client, task)
                if isinstance(raw_result, dict):
                    result = raw_result
                    if raw_result.get("ok") is False:
                        raise RuntimeError(str(raw_result.get("error") or "send failed"))
                    reply = str(raw_result.get("reply") or "")
                else:
                    result = {}
                    reply = ""
                status = "ok"
                error = ""
                break
            except Exception as exc:
                error_text = str(exc) or exc.__class__.__name__
                seconds = getattr(exc, "seconds", None)
                if seconds is not None:
                    try:
                        wait_seconds = float(seconds)
                    except (TypeError, ValueError):
                        wait_seconds = None
                    if wait_seconds is not None and wait_seconds <= 60:
                        if attempt < retries:
                            append_log(
                                f"[{_timestamp(tz_name)}] [{task_id}] FloodWait {wait_seconds:g}s，等待后重试"
                            )
                            await sleep_fn(wait_seconds + 1)
                            continue
                        status = "failed"
                        error = error_text
                        break
                    status = "failed"
                    error = error_text
                    break
                if attempt < retries:
                    append_log(
                        f"[{_timestamp(tz_name)}] [{task_id}] 执行失败，{retry_delay} 秒后重试: {error_text}"
                    )
                    await sleep_fn(retry_delay)
                    continue
                status = "failed"
                error = error_text
                break

        transport_ok = status == "ok"
        reply_received = transport_ok and bool(reply.strip())
        try:
            wait_reply_val = int(task.get("wait_reply", 15))
        except (TypeError, ValueError):
            wait_reply_val = 15
        if transport_ok:
            semantic_status = classify_reply(reply, wait_reply=wait_reply_val, task=task)
            if semantic_status == "failure":
                status = "failed"
                error = " ".join(reply.splitlines()).strip()[:200] or "机器人返回失败"
            elif semantic_status == "unknown" and not bool(task.get("unknown_as_ok", True)):
                status = "failed"
                error = "未收到回复或无法判定签到结果"
        else:
            semantic_status = "failure"

        balance = extract_balance(reply, str(task.get("balance_regex") or "")) if (status == "ok" and reply) else None
        balance_threshold = _parse_threshold(task.get("balance_threshold"))
        alert_mode = str(task.get("balance_alert_mode") or "first").strip().lower()
        if alert_mode not in ("first", "daily", "always"):
            alert_mode = "first"
        prev_alert_level = str(previous.get("last_alert_level") or "")
        prev_alert_date = str(previous.get("last_alert_date") or "")
        prev_alert_threshold = _parse_threshold(previous.get("last_alert_threshold"))
        if (
            balance_threshold is not None
            and prev_alert_threshold is not None
            and prev_alert_threshold != balance_threshold
        ):
            prev_alert_level = ""
            prev_alert_date = ""
        low_balance = False
        balance_alert = False
        balance_recovered = False
        new_alert_level = prev_alert_level
        new_alert_date = prev_alert_date
        if status == "ok" and balance is not None and balance_threshold is not None:
            if balance < balance_threshold:
                low_balance = True
                new_alert_level = "low"
                if alert_mode == "always":
                    balance_alert = True
                elif alert_mode == "daily":
                    balance_alert = prev_alert_level != "low" or prev_alert_date != today
                else:
                    balance_alert = prev_alert_level != "low"
                if balance_alert:
                    new_alert_date = today
            else:
                new_alert_level = "ok"
                if prev_alert_level == "low":
                    balance_recovered = True
                    new_alert_date = ""

        run_at = _run_at_iso(tz_name, now_dt)
        prev_ok_date = previous.get("last_ok_date", "")
        if not prev_ok_date and previous.get("status") == "ok":
            prev_ok_date = previous.get("last_date", "")
        prev_balance = previous.get("last_balance")
        entry = {
            "last_date": previous.get("last_date", ""),
            "last_ok_date": today if status == "ok" else prev_ok_date,
            "last_run_at": run_at,
            "status": status,
            "semantic_status": semantic_status,
            "transport_ok": transport_ok,
            "reply_received": reply_received,
            "reply": reply,
            "error": error,
        }
        if balance is not None:
            entry["last_balance"] = balance
        elif prev_balance is not None:
            entry["last_balance"] = prev_balance
        if new_alert_level:
            entry["last_alert_level"] = new_alert_level
        if new_alert_date:
            entry["last_alert_date"] = new_alert_date
        if status == "ok" and balance is not None and balance_threshold is not None:
            entry["last_alert_threshold"] = balance_threshold
        elif prev_alert_threshold is not None:
            entry["last_alert_threshold"] = prev_alert_threshold
        if status == "ok":
            entry["last_date"] = today
        tasks_state[task_id] = entry
        _persist_task_state(state, task_id, entry)

        if status == "ok":
            sem_tag = _SEMANTIC_LABELS.get(semantic_status, "成功")
            log_line = f"[{_timestamp(tz_name)}] [{task_id}] {sem_tag} {task_name}"
            if low_balance and balance is not None and balance_threshold is not None:
                suffix = "" if balance_alert else "(已抑制)"
                log_line += f" [余额不足{suffix}: {format_balance(balance)} < {format_balance(balance_threshold)}]"
            elif balance_recovered and balance is not None and balance_threshold is not None:
                log_line += f" [余额已恢复: {format_balance(balance)} >= {format_balance(balance_threshold)}]"
            if reply:
                compact_reply = " ".join(reply.splitlines()).strip()
                log_line += f" | 回复: {compact_reply[:200]}"
        else:
            compact_err = " ".join(error.splitlines()).strip()
            log_line = f"[{_timestamp(tz_name)}] [{task_id}] 失败 {task_name} | {compact_err[:300]}"
        append_log(log_line)

        notifications: list[dict] = []
        notify_payload: tuple[str, str, dict] | None = None
        notify_on = str(task.get("notify_on") or "all").strip().lower()
        if notify_on not in ("all", "fail", "none"):
            notify_on = "all"
        should_notify = notify_on == "all" or (
            notify_on == "fail" and (status == "failed" or balance_alert or balance_recovered)
        )
        if should_notify:
            try:
                notify_payload = _build_notification(
                    task,
                    status,
                    reply,
                    error,
                    run_at,
                    semantic_status=semantic_status,
                    balance=balance,
                    balance_threshold=balance_threshold,
                    low_balance=low_balance,
                    balance_alert=balance_alert,
                    balance_recovered=balance_recovered,
                )
                title, body, _ = notify_payload
                notify_cfg = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
                tg_section = notify_cfg.get("tg_saved") if isinstance(notify_cfg.get("tg_saved"), dict) else {}
                tg_enabled = bool(tg_section.get("enabled"))
                if tg_enabled and active_client is not None:
                    try:
                        tg_result = await send_saved_message(active_client, f"{title}\n\n{body}")
                        notifications.append(_normalize_channel_result("tg_saved", tg_result))
                    except Exception as exc:
                        notifications.append(
                            {"channel": "tg_saved", "ok": False, "error": str(exc)[:200]}
                        )
            except Exception as exc:
                append_log(f"[{_timestamp(tz_name)}] [{task_id}] 通知组装异常: {exc}")
    finally:
        # 外部 HTTP 通知前先断开 TG 并释放 session.lock
        await client_stack.aclose()

    if notify_payload is not None:
        title, body, event = notify_payload
        fn = notify_fn if notify_fn is not None else dispatch_notifications
        try:
            if fn is dispatch_notifications:
                cfg_for_notify = copy.deepcopy(cfg)
                notify_part = cfg_for_notify.setdefault("notify", {})
                if isinstance(notify_part, dict):
                    tg_part = notify_part.setdefault("tg_saved", {})
                    if isinstance(tg_part, dict):
                        tg_part["enabled"] = False
            else:
                cfg_for_notify = cfg
            dispatched = await asyncio.to_thread(fn, cfg_for_notify, title, body, event)
            if isinstance(dispatched, list):
                notifications.extend(dispatched)
            elif isinstance(dispatched, dict):
                notifications.append(dispatched)
        except Exception as exc:
            append_log(f"[{_timestamp(tz_name)}] [{task_id}] 通知发送异常: {exc}")

    return {
        "task_id": task_id,
        "name": task_name,
        "status": status,
        "semantic_status": semantic_status,
        "transport_ok": transport_ok,
        "reply_received": reply_received,
        "reply": reply,
        "error": error,
        "balance": balance,
        "balance_threshold": balance_threshold,
        "low_balance": low_balance,
        "balance_alert": balance_alert,
        "balance_recovered": balance_recovered,
        "notifications": notifications,
    }


def _normalize_channel_result(channel: str, result: object) -> dict:
    if isinstance(result, dict):
        ok_flag = bool(result.get("ok"))
        return {
            "channel": channel,
            "ok": ok_flag,
            "error": "" if ok_flag else str(result.get("error") or "failed")[:200],
        }
    ok_flag = bool(result) if result is not None else True
    return {"channel": channel, "ok": ok_flag, "error": "" if ok_flag else "failed"}


async def run_tasks(
    cfg: dict,
    task_ids: list[str] | None = None,
    *,
    run_all: bool = False,
    force: bool = False,
    no_delay: bool = False,
) -> list[dict]:
    all_tasks = cfg.get("tasks") if isinstance(cfg, dict) else []
    if not isinstance(all_tasks, list):
        all_tasks = []

    selected: list[dict] = []
    if run_all or not task_ids:
        selected = [task for task in all_tasks if isinstance(task, dict) and task.get("enabled", True)]
    else:
        seen: set[str] = set()
        for key in task_ids:
            task = find_task(cfg, str(key))
            if not task:
                continue
            task_id = str(task.get("id") or "")
            if task_id in seen:
                continue
            seen.add(task_id)
            selected.append(task)

    if not selected:
        return []

    state = load_state()
    tasks_state = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    today = today_str(tz_name)

    ordered: list[dict | None] = [None] * len(selected)
    pending: list[tuple[int, dict]] = []
    for index, task in enumerate(selected):
        task_id = str(task.get("id") or "")
        previous = tasks_state.get(task_id) if isinstance(tasks_state.get(task_id), dict) else {}
        if not force and _already_ok_today(previous, today):
            ordered[index] = {
                "task_id": task_id,
                "name": str(task.get("name") or task_id),
                "status": "skipped",
                "reason": "already_checked_in_today",
            }
        else:
            pending.append((index, task))

    if not pending:
        return [item for item in ordered if item is not None]

    for index, task in pending:
        ordered[index] = await run_task(
            task,
            cfg,
            state,
            client=None,
            force=force,
            no_delay=no_delay,
        )
    return [item for item in ordered if item is not None]
