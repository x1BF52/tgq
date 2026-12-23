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


def load_state(*, backup_on_error: bool = True, allow_corrupt: bool = False) -> dict:
    return _config.load_state(backup_on_error=backup_on_error, allow_corrupt=allow_corrupt)


def save_state(state: dict) -> None:
    _config.save_state(state)


_DEFAULT_SAVE_STATE = save_state


def _persist_task_state(state: dict, task_id: str, entry: dict, *, allow_corrupt: bool = False) -> None:
    if save_state is not _DEFAULT_SAVE_STATE:
        save_state(state)
        return
    with _config.file_lock("state.lock"):
        latest = load_state(allow_corrupt=allow_corrupt)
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
    r"(?:(?:当前|可用|账户|剩余)?余额|balance)\s*[:：=＝]?\s*(?P<sign1>-?)\s*(?:USD|CNY|RMB|HKD)?\s*[$¥￥€£]?\s*(?P<sign2>-?)(?P<num>\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?)(?![.,]\d|\d|[eE](?:[+-]?(?!\d)|$)(?![A-Za-z]))",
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

_NON_RETRYABLE_PATTERNS = (
    "Telegram 未登录",
    "请先配置 Telegram",
    "api_id 必须是正整数",
    "缺少 telethon",
    "缺少 python-socks",
    "不支持的代理协议",
    "代理端口无效",
    "代理已启用但未配置",
)


def _is_non_retryable(exc: Exception) -> bool:
    if isinstance(exc, ValueError):
        return True
    msg = str(exc)
    return any(pat in msg for pat in _NON_RETRYABLE_PATTERNS)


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


def _evaluate_balance_alert(
    *,
    status: str,
    balance: float | None,
    balance_threshold: float | None,
    alert_mode: str,
    previous: dict,
    today: str,
) -> dict:
    mode = str(alert_mode or "first").strip().lower()
    if mode not in ("first", "daily", "always"):
        mode = "first"
    prev_level = str(previous.get("last_alert_level") or "")
    prev_date = str(previous.get("last_alert_date") or "")
    prev_threshold = _parse_threshold(previous.get("last_alert_threshold"))
    effective_prev_level = prev_level
    effective_prev_date = prev_date
    if (
        balance_threshold is not None
        and prev_threshold is not None
        and prev_threshold != balance_threshold
    ):
        effective_prev_level = ""
        effective_prev_date = ""

    low_balance = False
    balance_alert = False
    balance_recovered = False
    target_level = effective_prev_level
    target_date = effective_prev_date
    target_threshold = prev_threshold

    if status == "ok" and balance is not None and balance_threshold is not None:
        target_threshold = balance_threshold
        if balance < balance_threshold:
            low_balance = True
            target_level = "low"
            if mode == "always":
                balance_alert = True
            elif mode == "daily":
                balance_alert = effective_prev_level != "low" or effective_prev_date != today
            else:
                balance_alert = effective_prev_level != "low"
            if balance_alert:
                target_date = today
        else:
            target_level = "ok"
            if effective_prev_level == "low":
                balance_recovered = True
                target_date = ""

    return {
        "low_balance": low_balance,
        "balance_alert": balance_alert,
        "balance_recovered": balance_recovered,
        "prev_level": prev_level,
        "prev_date": prev_date,
        "prev_threshold": prev_threshold,
        "target_level": target_level,
        "target_date": target_date,
        "target_threshold": target_threshold,
        "needs_delivery_commit": balance_alert or balance_recovered,
    }


def _build_state_entry(
    *,
    previous: dict,
    today: str,
    run_at: str,
    status: str,
    semantic_status: str,
    transport_ok: bool,
    reply_received: bool,
    reply: str,
    error: str,
    balance: float | None,
    alert_info: dict,
    alert_committed: bool,
) -> dict:
    prev_ok_date = previous.get("last_ok_date", "")
    if not prev_ok_date and previous.get("status") == "ok":
        prev_ok_date = previous.get("last_date", "")
    prev_balance = previous.get("last_balance")
    entry: dict = {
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

    if alert_info["needs_delivery_commit"] and not alert_committed:
        level = alert_info["prev_level"]
        date_val = alert_info["prev_date"]
        th_val = alert_info["prev_threshold"]
    else:
        level = alert_info["target_level"]
        date_val = alert_info["target_date"]
        th_val = alert_info["target_threshold"]

    if level:
        entry["last_alert_level"] = level
    if date_val:
        entry["last_alert_date"] = date_val
    if th_val is not None:
        entry["last_alert_threshold"] = th_val
    if status == "ok":
        entry["last_date"] = today
    return entry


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
        if balance_alert or not semantic_status:
            lines.append(
                f"⚠️ 余额报警: 当前 {format_balance(balance)} < 阈值 {format_balance(balance_threshold)}"
            )
        else:
            lines.append(
                f"余额状态: 当前 {format_balance(balance)}（低于阈值 {format_balance(balance_threshold)}，已抑制重复报警）"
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


async def _send_with_retry(
    task: dict,
    cfg: dict,
    *,
    tz_name: str,
    task_id: str,
    retries: int,
    retry_delay: int,
    client,
    send_fn,
    sleep_fn,
    now_fn,
    now_dt,
    today: str,
    force: bool,
    previous_fn,
    scheduled_check_fn,
) -> dict:
    """Connect (if managed), verify auth, and send with retry.

    Returns dict with keys: skipped_reason, status, reply, error, now_dt, today,
    active_client, client_stack. Caller must close client_stack in a finally block.
    """
    sender = send_fn if send_fn is not None else send_checkin
    managed = client is None and send_fn is None
    client_stack = AsyncExitStack()
    active_client = client
    status = "failed"
    reply = ""
    error = ""

    for attempt in range(retries + 1):
        if attempt > 0:
            now_dt = now_fn() if now_fn is not None else None
            today = today_str(tz_name, now_dt)
            if scheduled_check_fn is not None:
                skip_reason = scheduled_check_fn()
                if skip_reason:
                    return {
                        "skipped_reason": skip_reason,
                        "status": "skipped",
                        "reply": "",
                        "error": "",
                        "now_dt": now_dt,
                        "today": today,
                        "active_client": None,
                        "client_stack": client_stack,
                    }
            if not force and _already_ok_today(previous_fn(), today):
                return {
                    "skipped_reason": "already_checked_in_today",
                    "status": "skipped",
                    "reply": "",
                    "error": "",
                    "now_dt": now_dt,
                    "today": today,
                    "active_client": None,
                    "client_stack": client_stack,
                }
        try:
            if managed and active_client is None:
                active_client = await client_stack.enter_async_context(_tg_client.open_client(cfg))
                now_dt = now_fn() if now_fn is not None else None
                today = today_str(tz_name, now_dt)
                if not force and _already_ok_today(previous_fn(), today):
                    return {
                        "skipped_reason": "already_checked_in_today",
                        "status": "skipped",
                        "reply": "",
                        "error": "",
                        "now_dt": now_dt,
                        "today": today,
                        "active_client": active_client,
                        "client_stack": client_stack,
                    }
                is_auth = getattr(active_client, "is_user_authorized", None)
                if callable(is_auth) and not await is_auth():
                    raise RuntimeError("Telegram 未登录，请先执行 tgq login")

            raw_result = await sender(active_client, task)
            if isinstance(raw_result, dict):
                if raw_result.get("ok") is False:
                    raise RuntimeError(str(raw_result.get("error") or "send failed"))
                reply = str(raw_result.get("reply") or "")
            else:
                reply = ""
            status = "ok"
            error = ""
            break
        except Exception as exc:
            error_text = str(exc) or exc.__class__.__name__
            if managed:
                await client_stack.aclose()
                client_stack = AsyncExitStack()
                active_client = None
            if _is_non_retryable(exc):
                status = "failed"
                error = error_text
                break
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

    return {
        "skipped_reason": None,
        "status": status,
        "reply": reply,
        "error": error,
        "now_dt": now_dt,
        "today": today,
        "active_client": active_client,
        "client_stack": client_stack,
    }


async def _send_external_notifications(
    cfg: dict,
    notify_payload: tuple[str, str, dict],
    *,
    tz_name: str,
    task_id: str,
    notify_fn,
) -> list[dict]:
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
            return list(dispatched)
        if isinstance(dispatched, dict):
            return [dispatched]
        return []
    except Exception as exc:
        append_log(f"[{_timestamp(tz_name)}] [{task_id}] 通知发送异常: {exc}")
        return [{"channel": "dispatch", "ok": False, "error": str(exc)[:200]}]


def _check_scheduled_task_still_active(task_id: str) -> str | None:
    try:
        latest_cfg = _config.load_config(backup_on_error=False)
    except Exception:
        return None
    latest_task = _config.find_task_by_id(latest_cfg, task_id)
    if latest_task is None:
        return "task_deleted"
    if not latest_task.get("enabled", False):
        return "task_disabled"
    return None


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
    scheduled_only: bool = False,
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
            scheduled_only=scheduled_only,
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
    scheduled_only: bool = False,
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

    def read_previous() -> dict:
        prev = tasks_state.get(task_id) if isinstance(tasks_state.get(task_id), dict) else {}
        if save_state is _DEFAULT_SAVE_STATE:
            fresh = load_state(allow_corrupt=force).get("tasks", {})
            if isinstance(fresh, dict) and isinstance(fresh.get(task_id), dict):
                return fresh[task_id]
        return prev

    previous = read_previous()
    if not force and _already_ok_today(previous, today):
        return {
            "task_id": task_id,
            "name": task_name,
            "status": "skipped",
            "reason": "already_checked_in_today",
        }

    scheduled_check = (lambda: _check_scheduled_task_still_active(task_id)) if (scheduled_only and save_state is _DEFAULT_SAVE_STATE) else None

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
            if scheduled_check is not None:
                skip_reason = scheduled_check()
                if skip_reason:
                    return {
                        "task_id": task_id,
                        "name": task_name,
                        "status": "skipped",
                        "reason": skip_reason,
                    }
            # 延迟可能跨越午夜，重算当前日期并复查幂等
            now_dt = now_fn() if now_fn is not None else None
            today = today_str(tz_name, now_dt)
            previous = read_previous()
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

    send_outcome = await _send_with_retry(
        task,
        cfg,
        tz_name=tz_name,
        task_id=task_id,
        retries=retries,
        retry_delay=retry_delay,
        client=client,
        send_fn=send_fn,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        now_dt=now_dt,
        today=today,
        force=force,
        previous_fn=read_previous,
        scheduled_check_fn=scheduled_check,
    )
    client_stack = send_outcome["client_stack"]
    active_client = send_outcome["active_client"]
    notifications: list[dict] = []
    notify_payload: tuple[str, str, dict] | None = None

    try:
        if send_outcome["skipped_reason"] is not None:
            return {
                "task_id": task_id,
                "name": task_name,
                "status": "skipped",
                "reason": send_outcome["skipped_reason"],
            }

        status = send_outcome["status"]
        reply = send_outcome["reply"]
        error = send_outcome["error"]
        now_dt = send_outcome["now_dt"]
        today = send_outcome["today"]
        previous = read_previous()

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
        alert_info = _evaluate_balance_alert(
            status=status,
            balance=balance,
            balance_threshold=balance_threshold,
            alert_mode=str(task.get("balance_alert_mode") or "first"),
            previous=previous,
            today=today,
        )
        low_balance = alert_info["low_balance"]
        balance_alert = alert_info["balance_alert"]
        balance_recovered = alert_info["balance_recovered"]

        run_at = _run_at_iso(tz_name, now_dt)
        entry = _build_state_entry(
            previous=previous,
            today=today,
            run_at=run_at,
            status=status,
            semantic_status=semantic_status,
            transport_ok=transport_ok,
            reply_received=reply_received,
            reply=reply,
            error=error,
            balance=balance,
            alert_info=alert_info,
            alert_committed=False,
        )
        tasks_state[task_id] = entry
        _persist_task_state(state, task_id, entry, allow_corrupt=force)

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
                if tg_enabled:
                    if active_client is not None:
                        try:
                            tg_result = await send_saved_message(active_client, f"{title}\n\n{body}")
                            notifications.append(_normalize_channel_result("tg_saved", tg_result))
                        except Exception as exc:
                            notifications.append(
                                {"channel": "tg_saved", "ok": False, "error": str(exc)[:200]}
                            )
                    else:
                        notifications.append(
                            {"channel": "tg_saved", "ok": False, "error": "telegram sender unavailable"}
                        )
            except Exception as exc:
                append_log(f"[{_timestamp(tz_name)}] [{task_id}] 通知组装异常: {exc}")
                notifications.append({"channel": "dispatch", "ok": False, "error": str(exc)[:200]})
    finally:
        # 外部 HTTP 通知前先断开 TG 并释放 session.lock
        await client_stack.aclose()

    if notify_payload is not None:
        ext_results = await _send_external_notifications(
            cfg,
            notify_payload,
            tz_name=tz_name,
            task_id=task_id,
            notify_fn=notify_fn,
        )
        notifications.extend(ext_results)

    if alert_info["needs_delivery_commit"]:
        delivered = any(isinstance(n, dict) and bool(n.get("ok")) for n in notifications)
        if delivered:
            committed_entry = _build_state_entry(
                previous=previous,
                today=today,
                run_at=run_at,
                status=status,
                semantic_status=semantic_status,
                transport_ok=transport_ok,
                reply_received=reply_received,
                reply=reply,
                error=error,
                balance=balance,
                alert_info=alert_info,
                alert_committed=True,
            )
            tasks_state[task_id] = committed_entry
            _persist_task_state(state, task_id, committed_entry, allow_corrupt=force)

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
    scheduled_id: str | None = None,
) -> list[dict]:
    all_tasks = cfg.get("tasks") if isinstance(cfg, dict) else []
    if not isinstance(all_tasks, list):
        all_tasks = []

    if scheduled_id is not None:
        _config.harden_and_rotate_cron_log()
        exact = _config.find_task_by_id(cfg, scheduled_id)
        if exact is None:
            return [{
                "task_id": scheduled_id,
                "name": scheduled_id,
                "status": "skipped",
                "reason": "task_not_found",
            }]
        if not exact.get("enabled", False):
            return [{
                "task_id": scheduled_id,
                "name": str(exact.get("name") or scheduled_id),
                "status": "skipped",
                "reason": "task_disabled",
            }]
        selected = [exact]
    elif run_all or not task_ids:
        selected = [task for task in all_tasks if isinstance(task, dict) and task.get("enabled", False)]
    else:
        seen: set[str] = set()
        selected = []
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

    state = load_state(allow_corrupt=force)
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
        task_id = str(task.get("id") or "")
        task_name = str(task.get("name") or task_id)
        try:
            ordered[index] = await run_task(
                task,
                cfg,
                state,
                client=None,
                force=force,
                no_delay=no_delay,
                scheduled_only=scheduled_id is not None,
            )
        except Exception as exc:
            ordered[index] = {
                "task_id": task_id,
                "name": task_name,
                "status": "failed",
                "semantic_status": "failure",
                "transport_ok": False,
                "reply_received": False,
                "reply": "",
                "error": str(exc)[:200] or exc.__class__.__name__,
                "notifications": [],
            }
    return [item for item in ordered if item is not None]
