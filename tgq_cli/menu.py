from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import shutil
import subprocess
import urllib.parse
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import __version__, notify, qqbot_qr, runner, scheduler, tg_client, ui
from .config import (
    ConfigError,
    apply_qq_binding,
    build_install_command,
    ensure_data_dir,
    find_bin_dir,
    find_task,
    find_task_by_id,
    generate_task_id,
    get_data_dir,
    get_install_dir,
    get_tz,
    load_config,
    load_state,
    make_task,
    parse_chat_id,
    read_log_tail,
    redact_config,
    remove_task_by_key,
    session_path,
    update_config,
    validate_timezone,
)

_parse_chat_id = parse_chat_id


def _commit_config(cfg: dict, mutator) -> object:
    latest, res = update_config(mutator)
    cfg.clear()
    cfg.update(latest)
    return res


def _display_user(cfg: dict) -> str:
    return str((cfg.get("telegram") or {}).get("user_info") or "").strip()


def _session_exists() -> bool:
    try:
        return Path(str(session_path()) + ".session").exists()
    except OSError:
        return False


def _enabled_notify_channels(cfg: dict) -> list[str]:
    notify_cfg = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    channels: list[str] = []
    tg_saved = notify_cfg.get("tg_saved") if isinstance(notify_cfg.get("tg_saved"), dict) else {}
    qqbot = notify_cfg.get("qqbot") if isinstance(notify_cfg.get("qqbot"), dict) else {}
    webhook = notify_cfg.get("webhook") if isinstance(notify_cfg.get("webhook"), dict) else {}
    if tg_saved.get("enabled"):
        channels.append("TG收藏夹")
    if qqbot.get("enabled"):
        channels.append("QQ机器人")
    if webhook.get("enabled"):
        channels.append("Webhook")
    return channels


def _on_off(flag: bool) -> str:
    return ui.green("开") if flag else ui.gray("关")


def _qq_error_hint(error: str) -> str:
    text = str(error or "")
    low = text.lower()
    if "请求的资源不存在" in text or "11255" in text or "40011028" in text:
        return "提示: OpenID 与当前 AppID 不匹配，或尚未在 QQ 中添加/私聊该机器人。请先用手机 QQ 打开机器人，或重新执行「链接一键绑定」更新 OpenID。"
    if "白名单" in text or "ip" in low or "11253" in text or "not in whitelist" in low:
        return "提示: 请到 q.qq.com 机器人后台「开发设置 → IP 白名单」添加本机公网 IP。"
    return ""


def print_tasks(cfg: dict, state: dict | None = None) -> None:
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    if not tasks:
        ui.info("暂无任务，请先添加任务")
        return
    if state is None:
        state = load_state()
    task_states = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    ui.hr()
    for index, task in enumerate(tasks, 1):
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        name = str(task.get("name") or task_id)
        chat = str(task.get("chat_title") or task.get("chat_id") or "")
        command = str(task.get("command") or "")
        cron = str(task.get("cron") or "")
        dmin = task.get("delay_min") if task.get("delay_min") is not None else 0
        dmax = task.get("delay_max") if task.get("delay_max") is not None else 0
        status_badge = ui.green("启用") if task.get("enabled") else ui.yellow("停用")
        entry = task_states.get(task_id) if isinstance(task_states.get(task_id), dict) else {}
        last = "未运行"
        if entry:
            last_ok = entry.get("last_ok_date") or entry.get("last_date") or "-"
            last_run = str(entry.get("last_run_at") or "")[:10] or last_ok
            st = entry.get("status") or "-"
            if st == "ok":
                last = f"{last_ok} (ok)"
            else:
                last = f"{last_run} ({st}，上次成功 {last_ok})"
        print(f" {ui.cyan(f'[{index}]')} {ui.bold(name)} {ui.gray(f'({task_id})')} · {status_badge}")
        print(f"     群: {chat} | 命令: {command}")
        extra = ""
        last_bal = entry.get("last_balance") if entry else None
        threshold = task.get("balance_threshold")
        if last_bal is not None:
            bal_str = runner.format_balance(last_bal)
            is_low = threshold is not None and last_bal < threshold
            extra += f" | 余额: {ui.yellow(bal_str) if is_low else bal_str}"
        if threshold is not None:
            extra += f" (报警<{runner.format_balance(threshold)})"
        print(f"     定时: {cron} (延迟 {dmin}~{dmax}s) | 最近: {last}{extra}")
    ui.hr()


def print_run_results(results: list[dict]) -> None:
    if not results:
        ui.warn("没有执行任何任务")
        return
    for res in results:
        status = res.get("status")
        name = res.get("name") or res.get("task_id") or ""
        if status == "ok":
            sem = str(res.get("semantic_status") or "success")
            sem_label = runner._SEMANTIC_LABELS.get(sem, "成功")
            ui.ok(f"{name}: 签到{sem_label}")
            if res.get("low_balance") and res.get("balance") is not None and res.get("balance_threshold") is not None:
                suffix = "" if res.get("balance_alert", True) else "（本次已抑制重复通知）"
                ui.warn(
                    f"    ⚠️ 余额不足: 当前 {runner.format_balance(res['balance'])} < 阈值 {runner.format_balance(res['balance_threshold'])}{suffix}"
                )
            elif res.get("balance_recovered") and res.get("balance") is not None and res.get("balance_threshold") is not None:
                ui.ok(
                    f"    ✅ 余额已恢复: 当前 {runner.format_balance(res['balance'])} >= 阈值 {runner.format_balance(res['balance_threshold'])}"
                )
            if res.get("reply"):
                print(f"    回复: {res.get('reply')}")
        elif status == "skipped":
            ui.info(f"{name}: 已跳过（{res.get('reason', '')}）")
        else:
            ui.err(f"{name}: 签到失败 - {res.get('error', '')}")
        for item in res.get("notifications") or []:
            if not isinstance(item, dict):
                continue
            channel = item.get("channel") or "?"
            if item.get("ok"):
                print(ui.green(f"    通知[{channel}]: 成功"))
            else:
                print(ui.yellow(f"    通知[{channel}]: 失败 - {item.get('error', '')}"))


def _print_push_results(results: list[dict]) -> None:
    if not results:
        ui.warn("没有发送任何通知（可能未启用任何推送渠道）")
        return
    for item in results:
        channel = item.get("channel") or "?"
        if item.get("ok"):
            ui.ok(f"推送[{channel}] 成功")
        else:
            err_msg = str(item.get("error", ""))
            ui.err(f"推送[{channel}] 失败: {err_msg}")
            if channel == "qqbot":
                hint = _qq_error_hint(err_msg)
                if hint:
                    ui.warn(hint)


async def _send_tg_saved_async(cfg: dict, text: str) -> dict:
    async with tg_client.open_client(cfg) as client:
        return await tg_client.send_saved_message(client, text)


def send_test_push(cfg: dict, only: str = "all") -> list[dict]:
    channel = str(only or "all").strip().lower()
    if channel in ("tg", "tg_saved"):
        channel = "tg_saved"
    if channel not in ("all", "tg_saved", "qqbot", "webhook"):
        return [{"channel": channel, "ok": False, "error": "unknown channel"}]
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai") if isinstance(cfg, dict) else "Asia/Shanghai"
    now_text = datetime.now(get_tz(tz_name)).strftime("%Y-%m-%d %H:%M:%S")
    title = "TGQ 测试推送"
    body = f"这是一条来自 tgq 的测试通知。\n时间: {now_text}"
    event = {"type": "test", "timestamp": now_text}
    results: list[dict] = []
    notify_cfg = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}

    tg_section = notify_cfg.get("tg_saved") if isinstance(notify_cfg.get("tg_saved"), dict) else {}
    tg_enabled = bool(tg_section.get("enabled"))
    if channel in ("tg_saved", "all") and (channel == "tg_saved" or tg_enabled):
        try:
            res = asyncio.run(_send_tg_saved_async(cfg, f"{title}\n\n{body}"))
            if isinstance(res, dict):
                ok_flag = bool(res.get("ok"))
                results.append(
                    {
                        "channel": "tg_saved",
                        "ok": ok_flag,
                        "error": "" if ok_flag else str(res.get("error") or "failed")[:200],
                    }
                )
            else:
                results.append({"channel": "tg_saved", "ok": True, "error": ""})
        except Exception as exc:
            results.append({"channel": "tg_saved", "ok": False, "error": str(exc)[:200]})

    if channel in ("all", "qqbot", "webhook"):
        if channel == "all":
            dispatch_cfg = copy.deepcopy(cfg)
            dispatch_notify = dispatch_cfg.setdefault("notify", {})
            if isinstance(dispatch_notify, dict):
                tg_part = dispatch_notify.setdefault("tg_saved", {})
                if isinstance(tg_part, dict):
                    tg_part["enabled"] = False
            only_arg = None
        else:
            dispatch_cfg = cfg
            only_arg = channel
        try:
            results.extend(
                notify.dispatch_notifications(dispatch_cfg, title, body, event, only=only_arg)
            )
        except Exception as exc:
            results.append({"channel": channel, "ok": False, "error": str(exc)[:200]})
    return results


def _print_header(cfg: dict) -> None:
    ui.hr()
    print(ui.cyan(ui.bold("  tgq · Telegram 个人号定时签到管理工具")))
    print(ui.gray(f"  版本 v{__version__} · 系统时区 {scheduler.system_tz_label()}"))
    ui.hr()
    user_info = _display_user(cfg)
    if _session_exists():
        account_text = f"{user_info}（未联网验证）" if user_info else "已有会话（未联网验证）"
        print(f"  TG 账号 : {ui.green(account_text)}")
    else:
        print(f"  TG 账号 : {ui.yellow('未登录')}")

    proxy = cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {}
    if proxy.get("enabled") and str(proxy.get("host") or "").strip():
        proxy_text = f"{proxy.get('scheme', 'socks5')}://{proxy.get('host')}:{proxy.get('port')}"
        print(f"  代理     : {ui.green(proxy_text)}")
    else:
        print(f"  代理     : {ui.gray('未启用（直连）')}")

    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    enabled_count = sum(1 for task in tasks if isinstance(task, dict) and task.get("enabled"))
    print(f"  任务     : {ui.cyan(f'{len(tasks)} 个（启用 {enabled_count}）')}")

    try:
        synced = scheduler.is_synced(cfg)
        sync_text = ui.green("已同步") if synced else ui.yellow("未同步")
    except Exception:
        sync_text = ui.gray("未知")
    print(f"  crontab  : {sync_text}")

    channels = _enabled_notify_channels(cfg)
    print(f"  推送     : {ui.cyan('、'.join(channels) if channels else '无')}")
    ui.hr()


def _sync_cron(cfg: dict) -> None:
    try:
        lines = scheduler.sync_crontab(cfg)
    except Exception as exc:
        ui.err(f"同步 crontab 失败: {exc}")
        return
    ui.ok(f"已同步 crontab，共 {len(lines)} 条 tgq 定时任务")


def _ask_sync_cron(cfg: dict) -> None:
    if ui.confirm("是否立即同步 crontab？", True):
        _sync_cron(cfg)


def _pick_task(cfg: dict, prompt: str = "请输入任务序号 / ID / 名称") -> dict | None:
    key = ui.ask(prompt, "")
    if not key:
        ui.warn("未输入任务")
        return None
    task = find_task(cfg, key)
    if not task:
        ui.err(f"未找到任务: {key}")
        return None
    return task


def _menu_account(cfg: dict) -> None:
    while True:
        try:
            print()
            ui.hr()
            print(ui.cyan(ui.bold(" 账号管理")))
            print(" 1. 配置 api_id / api_hash 并登录")
            print(" 2. 测试在线状态")
            print(" 3. 查看群列表")
            print(" 4. 退出登录")
            print(" 0. 返回")
            choice = ui.ask("请选择", "").strip()
        except ui.UserCancelled:
            return
        if choice in ("0", "q"):
            return
        if choice == "":
            continue
        if choice == "1":
            _account_login(cfg)
            ui.pause()
        elif choice == "2":
            _account_status(cfg)
            ui.pause()
        elif choice == "3":
            _account_groups(cfg)
            ui.pause()
        elif choice == "4":
            _account_logout(cfg)
            ui.pause()
        else:
            ui.warn("无效选项")


def _account_login(cfg: dict) -> None:
    tg = cfg.setdefault("telegram", {})
    old_id = tg.get("api_id")
    old_phone = str(tg.get("phone") or "").strip()
    current_id = tg.get("api_id")
    raw_id = ui.ask("api_id（my.telegram.org 获取）", str(current_id) if current_id else "")
    if raw_id:
        try:
            api_id = int(raw_id)
            if api_id <= 0:
                raise ValueError
            tg["api_id"] = api_id
        except ValueError:
            ui.err("api_id 必须是正整数")
            return
    elif not tg.get("api_id"):
        ui.warn("api_id 不能为空")
        return
    has_hash = bool(tg.get("api_hash"))
    new_hash = ui.ask_secret("api_hash", keep_existing=has_hash)
    if new_hash is not None:
        tg["api_hash"] = new_hash.strip()
    if not tg.get("api_hash"):
        ui.warn("api_hash 不能为空")
        return
    phone = ui.ask("手机号（含国家码，如 +8613800000000）", old_phone).strip()
    tg["phone"] = phone
    if _session_exists() and ((old_phone and phone and phone != old_phone) or (old_id and tg["api_id"] != old_id)):
        ui.warn("检测到已有本地会话文件，直接登录会复用旧账号会话而不会切换到新账号。")
        if ui.confirm("是否先清除旧本地会话再登录新账号？", True):
            asyncio.run(tg_client.logout(cfg, local_only=True))
            tg["user_info"] = ""
    tg_snapshot = copy.deepcopy(tg)
    _commit_config(cfg, lambda c: c.setdefault("telegram", {}).update(tg_snapshot))
    ui.info("正在登录 Telegram...")
    try:
        display = asyncio.run(
            tg_client.login_interactive(
                cfg,
                ask_fn=ui.ask,
                ask_secret_fn=ui.ask_secret,
                info_fn=ui.info,
                ok_fn=ui.ok,
            )
        )
        phone_after = str((cfg.get("telegram") or {}).get("phone") or "")
        _commit_config(
            cfg,
            lambda c: c.setdefault("telegram", {}).update({"user_info": display, "phone": phone_after}),
        )
    except ui.UserCancelled:
        raise
    except Exception as exc:
        ui.err(f"登录失败: {exc}")


def _account_status(cfg: dict) -> None:
    ui.info("正在连接 Telegram 检查在线状态...")
    try:
        logged_in, display = asyncio.run(tg_client.get_login_status(cfg))
    except Exception as exc:
        ui.err(f"检查失败: {exc}")
        return
    if logged_in:
        _commit_config(cfg, lambda c: c.setdefault("telegram", {}).__setitem__("user_info", display))
        ui.ok(f"在线: {display}")
    else:
        ui.warn(f"未登录: {display}")


def _account_groups(cfg: dict) -> None:
    ui.info("正在获取群组列表...")
    try:
        groups = asyncio.run(tg_client.list_groups(cfg, limit=100))
    except Exception as exc:
        ui.err(f"获取群列表失败: {exc}")
        return
    if not groups:
        ui.info("未找到群组/超级群")
        return
    for index, group in enumerate(groups, 1):
        username = f" @{group.get('username')}" if group.get("username") else ""
        kind = "频道" if group.get("is_channel") else "群组"
        print(f" {index:>2}. [{kind}] {group.get('title', '')} ({group.get('id')}){username}")


def _account_logout(cfg: dict) -> None:
    if not ui.confirm("确定退出当前 Telegram 登录并删除本地会话文件？", False):
        return
    try:
        res = asyncio.run(tg_client.logout(cfg))
    except Exception as exc:
        ui.err(f"退出登录失败: {exc}")
        return
    cfg.setdefault("telegram", {})["user_info"] = ""
    update_config(lambda c: c.setdefault("telegram", {}).__setitem__("user_info", ""))
    if not res.get("local_removed"):
        ui.err(f"本地会话清理失败: {res.get('local_error')}")
    elif not res.get("remote_ok"):
        ui.warn(f"已删除本地会话，但远端注销失败（Telegram 服务端会话可能仍有效）: {res.get('remote_error')}")
    else:
        ui.ok("已退出登录并删除本地会话")


def _menu_tasks(cfg: dict) -> None:
    while True:
        try:
            print()
            ui.hr()
            print(ui.cyan(ui.bold(" 任务管理")))
            print(" 1. 列出任务")
            print(" 2. 添加任务")
            print(" 3. 编辑任务")
            print(" 4. 启用 / 停用任务")
            print(" 5. 删除任务")
            print(" 0. 返回")
            choice = ui.ask("请选择", "").strip()
        except ui.UserCancelled:
            return
        if choice in ("0", "q"):
            return
        if choice == "":
            continue
        if choice == "1":
            print_tasks(cfg)
            ui.pause()
        elif choice == "2":
            _task_add(cfg)
            ui.pause()
        elif choice == "3":
            _task_edit(cfg)
        elif choice == "4":
            _task_toggle(cfg)
        elif choice == "5":
            _task_delete(cfg)
        else:
            ui.warn("无效选项")


def _parse_hhmm(raw: str) -> str | None:
    m = re.fullmatch(r"(\d{1,2})[:：](\d{1,2})", raw.strip())
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return f"{minute} {hour} * * *"
    return None


def _ask_cron(default: str = "5 8 * * *") -> str:
    sys_tz = scheduler.system_tz_label()
    print(ui.gray(f"  当前系统时区: {sys_tz}（定时按系统时区触发）"))
    print("   1. 每天 08:05（系统为北京时间/UTC+8 推荐）")
    print("   2. 每天 00:05（系统为 UTC 时对应北京 08:05）")
    print("   3. 输入每天时间（如 08:30）")
    print("   4. 自定义 5 段 cron")
    while True:
        raw = ui.ask("选择定时（可直接输入 08:30 或 cron）", default).strip()
        if raw == default and scheduler.validate_cron(raw):
            return raw
        if raw == "1":
            return "5 8 * * *"
        if raw == "2":
            return "5 0 * * *"
        if raw == "3":
            t_raw = ui.ask("请输入时间（HH:MM）", "08:30").strip()
            parsed = _parse_hhmm(t_raw)
            if parsed:
                return parsed
            ui.warn("时间格式无效，示例: 08:30")
            continue
        if raw == "4":
            c_raw = ui.ask("请输入 5 段 cron（分 时 日 月 周）", default).strip()
            if scheduler.validate_cron(c_raw):
                return c_raw
            ui.warn("cron 格式无效，示例: 5 8 * * *")
            continue
        parsed = _parse_hhmm(raw)
        if parsed:
            return parsed
        if scheduler.validate_cron(raw):
            return raw
        ui.warn("输入无效，请选 1~4，或直接输入 HH:MM / 5 段 cron")


def _ask_notify_on(default: str = "all") -> str:
    while True:
        value = ui.ask("通知策略（all / fail / none；fail 时余额不足仍会报警）", default).strip().lower()
        if value in ("all", "fail", "none"):
            return value
        ui.warn("请输入 all、fail 或 none")


def _ask_balance_alert(
    cur_threshold: float | None = None,
    cur_regex: str = "",
    cur_mode: str = "first",
) -> tuple[float | None, str, str]:
    default_str = runner.format_balance(cur_threshold) if cur_threshold is not None else ""
    mode = str(cur_mode or "first").strip().lower()
    if mode not in ("first", "daily", "always"):
        mode = "first"
    while True:
        raw = ui.ask("余额低于多少时报警（如 1.0，输入 off 关闭）", default_str).strip()
        if raw == "" or raw.lower() in ("off", "none", "无"):
            return None, str(cur_regex or ""), mode
        try:
            threshold = float(raw)
        except ValueError:
            ui.warn("请输入有效数字（如 1.0），或输入 off 关闭")
            continue
        if not math.isfinite(threshold):
            ui.warn("请输入有限数字（不能是 nan 或 inf）")
            continue
        break
    while True:
        regex = ui.ask("自定义余额正则（留空用默认，已支持「余额：$3.22」）", str(cur_regex or "")).strip()
        if regex.lower() in ("off", "none", "default"):
            regex = ""
            break
        if regex:
            if len(regex) > runner.MAX_BALANCE_REGEX_LEN:
                ui.warn(f"正则表达式过长（最多 {runner.MAX_BALANCE_REGEX_LEN} 字符）")
                continue
            try:
                re.compile(regex)
            except re.error as exc:
                ui.warn(f"正则表达式无效: {exc}")
                continue
        break
    while True:
        m_raw = ui.ask("报警频率（first 首次跌破 / daily 每日一次 / always 每次）", mode).strip().lower()
        if m_raw in ("first", "daily", "always"):
            return threshold, regex, m_raw
        ui.warn("请输入 first、daily 或 always")


def _pick_group_target(cfg: dict) -> tuple[object, str] | None:
    if ui.confirm("是否从群列表选择目标群？", True):
        ui.info("正在获取群组列表...")
        try:
            groups = asyncio.run(tg_client.list_groups(cfg, limit=100))
        except Exception as exc:
            ui.warn(f"获取群列表失败: {exc}")
            groups = []
        if groups:
            shown = groups
            if len(groups) > 15:
                kw = ui.ask(f"共 {len(groups)} 个群，输入关键词筛选（留空显示全部）", "").strip().lower()
                if kw:
                    filtered = [
                        g for g in groups
                        if kw in str(g.get("title") or "").lower()
                        or kw in str(g.get("username") or "").lower()
                        or kw in str(g.get("id") or "")
                    ]
                    if filtered:
                        shown = filtered
                    else:
                        ui.warn("未匹配到群，改为显示全部")
            for index, group in enumerate(shown, 1):
                username = f" @{group.get('username')}" if group.get("username") else ""
                print(f" {index:>2}. {group.get('title', '')} ({group.get('id')}){username}")
            print("  0. 手动输入 ID / @username")
            index = ui.ask_int("请选择群序号", 1, 0, len(shown))
            if index > 0:
                selected = shown[index - 1]
                return selected.get("id"), str(selected.get("title") or "")
        else:
            ui.warn("未获取到群组，改为手动输入")
    raw_chat = ui.ask("目标群 ID 或 @username", "")
    if not raw_chat.strip():
        ui.warn("目标不能为空")
        return None
    return _parse_chat_id(raw_chat), ""


def _task_add(cfg: dict) -> None:
    tasks = cfg.setdefault("tasks", [])
    existing_ids = {str(task.get("id")) for task in tasks if isinstance(task, dict)}
    picked = _pick_group_target(cfg)
    if picked is None:
        return
    chat_id, chat_title = picked
    name = ui.ask("任务名称", chat_title or str(chat_id))
    command = ui.ask("签到命令", "/checkin@HyVPS_Bot")
    default_cron = scheduler.default_cron_for_system()
    cron = _ask_cron(default_cron)
    delay_min, delay_max = 0, 1800
    wait_reply, reply_from = 15, ""
    retries, retry_delay = 1, 120
    notify_on = "all"
    balance_threshold: float | None = None
    balance_regex = ""
    balance_alert_mode = "first"
    unknown_as_ok = True
    if ui.confirm("是否修改高级项（默认: 延迟 0~1800s / 等回复 15s / 重试 1 次 / 全部通知 / 无余额报警）？", False):
        delay_min = ui.ask_int("最小随机延迟秒数", delay_min, 0)
        delay_max = ui.ask_int("最大随机延迟秒数", max(delay_min, delay_max), delay_min)
        wait_reply = ui.ask_int("等待回复秒数（0 表示不等待）", wait_reply, 0)
        reply_from = ui.ask("仅匹配回复者用户名或 ID（留空不限）", reply_from).strip()
        strict = ui.confirm("严格回复模式（无回复或无法识别语义时判失败）？", False)
        unknown_as_ok = not strict
        retries = ui.ask_int("失败重试次数", retries, 0)
        retry_delay = ui.ask_int("重试间隔秒数", retry_delay, 1)
        notify_on = _ask_notify_on(notify_on)
        balance_threshold, balance_regex, balance_alert_mode = _ask_balance_alert(
            balance_threshold, balance_regex, balance_alert_mode
        )
    task_id = generate_task_id(existing_ids)
    task = make_task(
        task_id=task_id,
        name=name,
        chat_id=chat_id,
        chat_title=chat_title,
        command=command,
        cron=cron,
        delay_min=delay_min,
        delay_max=delay_max,
        wait_reply=wait_reply,
        reply_from=reply_from,
        retries=retries,
        retry_delay=retry_delay,
        enabled=True,
        notify_on=notify_on,
        balance_threshold=balance_threshold,
        balance_regex=balance_regex,
        balance_alert_mode=balance_alert_mode,
        unknown_as_ok=unknown_as_ok,
    )
    def _append_task(latest: dict) -> str:
        tlist = latest.setdefault("tasks", [])
        latest_ids = {str(t.get("id")) for t in tlist if isinstance(t, dict)}
        if task["id"] in latest_ids:
            task["id"] = generate_task_id(latest_ids)
        tlist.append(copy.deepcopy(task))
        return str(task["id"])

    task_id = _commit_config(cfg, _append_task)
    ui.ok(f"已添加任务 {task_id}: {name}")
    _ask_sync_cron(cfg)


def _task_edit(cfg: dict) -> None:
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    if not tasks:
        ui.info("暂无任务")
        return
    if len(tasks) == 1:
        task = tasks[0]
    else:
        print_tasks(cfg)
        task = _pick_task(cfg)
        if not task:
            return
    cron_changed = False
    while True:
        print()
        ui.hr()
        print(ui.cyan(ui.bold(f" 编辑任务: {task.get('name')} ({task.get('id')})")))
        print(f" 1. 任务名称   : {task.get('name') or '-'}")
        print(f" 2. 目标群     : {task.get('chat_title') or '-'} ({task.get('chat_id')})")
        print(f" 3. 签到命令   : {task.get('command') or '-'}")
        print(f" 4. 定时       : {task.get('cron') or '-'}")
        print(f" 5. 随机延迟   : {task.get('delay_min', 0)}~{task.get('delay_max', 0)} 秒")
        strict_label = "严格（未知判失败）" if not task.get("unknown_as_ok", True) else "宽松"
        print(f" 6. 等待回复   : {task.get('wait_reply', 15)} 秒（限定回复者: {task.get('reply_from') or '不限'}，模式: {strict_label}）")
        print(f" 7. 重试设置   : {task.get('retries', 1)} 次，间隔 {task.get('retry_delay', 120)} 秒")
        bal_th = task.get("balance_threshold")
        bal_mode = str(task.get("balance_alert_mode") or "first")
        bal_label = f"< {runner.format_balance(bal_th)} ({bal_mode})" if bal_th is not None else "未开启"
        print(f" 8. 通知策略   : {task.get('notify_on') or 'all'}")
        print(f" 9. 余额报警   : {bal_label}")
        print(" 0. 完成返回")
        try:
            choice = ui.ask("选择要修改的项", "0").strip().lower()
        except ui.UserCancelled:
            break
        if choice in ("0", "q", ""):
            break
        if choice == "1":
            task["name"] = ui.ask("任务名称", str(task.get("name") or ""))
        elif choice == "2":
            picked = _pick_group_target(cfg)
            if picked is not None:
                task["chat_id"], title = picked
                if title:
                    task["chat_title"] = title
                else:
                    task["chat_title"] = ui.ask("群组标题（仅展示用）", str(task.get("chat_title") or ""))
        elif choice == "3":
            task["command"] = ui.ask("签到命令", str(task.get("command") or ""))
        elif choice == "4":
            new_cron = _ask_cron(str(task.get("cron") or "5 8 * * *"))
            if new_cron != task.get("cron"):
                task["cron"] = new_cron
                cron_changed = True
        elif choice == "5":
            cur_min = int(task.get("delay_min", 0) or 0)
            cur_max = int(task.get("delay_max", 1800) or 0)
            task["delay_min"] = ui.ask_int("最小随机延迟秒数", cur_min, 0)
            task["delay_max"] = ui.ask_int("最大随机延迟秒数", max(cur_max, task["delay_min"]), task["delay_min"])
        elif choice == "6":
            cur_wait = int(task.get("wait_reply", 15) or 0)
            task["wait_reply"] = ui.ask_int("等待回复秒数（0 表示不等待）", cur_wait, 0)
            raw_rf = ui.ask("仅匹配回复者用户名或 ID（输入 clear 清除限制）", str(task.get("reply_from") or "")).strip()
            task["reply_from"] = "" if raw_rf.lower() in ("clear", "none", "-") else raw_rf
            strict = ui.confirm("严格回复模式（无回复或无法识别语义时判失败）？", not bool(task.get("unknown_as_ok", True)))
            task["unknown_as_ok"] = not strict
        elif choice == "7":
            cur_retries = int(task.get("retries", 1) or 0)
            cur_delay = int(task.get("retry_delay", 120) or 120)
            task["retries"] = ui.ask_int("失败重试次数", cur_retries, 0)
            task["retry_delay"] = ui.ask_int("重试间隔秒数", cur_delay, 1)
        elif choice == "8":
            task["notify_on"] = _ask_notify_on(str(task.get("notify_on") or "all"))
        elif choice == "9":
            th, rx, mode = _ask_balance_alert(
                task.get("balance_threshold"),
                str(task.get("balance_regex") or ""),
                str(task.get("balance_alert_mode") or "first"),
            )
            task["balance_threshold"] = th
            task["balance_regex"] = rx
            task["balance_alert_mode"] = mode
        else:
            ui.warn("无效选项")
            continue
        task_snapshot = copy.deepcopy(task)
        target_tid = str(task_snapshot.get("id") or "")

        def _replace_task(latest: dict) -> None:
            tlist = latest.setdefault("tasks", [])
            for idx, item in enumerate(tlist):
                if isinstance(item, dict) and str(item.get("id") or "") == target_tid:
                    tlist[idx] = copy.deepcopy(task_snapshot)
                    return

        _commit_config(cfg, _replace_task)
        refreshed = find_task_by_id(cfg, target_tid)
        if refreshed is None:
            ui.warn("该任务已被其他操作删除，返回任务列表")
            break
        task = refreshed
        ui.ok("已保存")
    if cron_changed:
        _ask_sync_cron(cfg)


def _task_toggle(cfg: dict) -> None:
    print_tasks(cfg)
    task = _pick_task(cfg)
    if not task:
        return
    currently_enabled = bool(task.get("enabled"))
    action = "停用" if currently_enabled else "启用"
    if not ui.confirm(f"任务 {task.get('name')} 当前{'启用' if currently_enabled else '停用'}，是否{action}？", True):
        return
    tid = str(task.get("id") or "")
    new_state = not currently_enabled

    def _toggle_task(latest: dict) -> None:
        t = find_task_by_id(latest, tid)
        if t is not None:
            t["enabled"] = new_state

    _commit_config(cfg, _toggle_task)
    ui.ok(f"任务已{action}")
    _ask_sync_cron(cfg)


def _task_delete(cfg: dict) -> None:
    print_tasks(cfg)
    task = _pick_task(cfg)
    if not task:
        return
    if not ui.confirm(f"确定删除任务 {task.get('name')} ({task.get('id')})？", False):
        return
    latest_cfg, removed = remove_task_by_key(str(task.get("id") or ""))
    if not removed:
        ui.err("任务已不存在")
        return
    cfg.clear()
    cfg.update(latest_cfg)
    ui.ok("任务已删除")
    _ask_sync_cron(cfg)


def _menu_run(cfg: dict) -> None:
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    if not tasks:
        ui.warn("暂无任务，请先添加任务")
        ui.pause()
        return
    print_tasks(cfg)
    if len(tasks) == 1:
        only_task = tasks[0]
        if not ui.confirm(f"立即执行「{only_task.get('name')}」？（强制执行，跳过随机延迟）", True):
            return
        task_ids = [str(only_task.get("id"))]
        run_all = False
    else:
        enabled_cnt = sum(1 for t in tasks if isinstance(t, dict) and t.get("enabled"))
        choice = ui.ask(f"输入任务序号 / ID（a 全部 {enabled_cnt} 个已启用任务，0 返回）", "0").strip()
        if choice.lower() in ("0", "q", ""):
            return
        if choice.lower() in ("a", "all"):
            if not ui.confirm(f"将强制立即执行全部 {enabled_cnt} 个已启用任务（忽略今日已签记录与随机延迟），确认继续？", False):
                return
            task_ids = None
            run_all = True
        else:
            task = find_task(cfg, choice)
            if not task:
                ui.err(f"未找到任务: {choice}")
                ui.pause()
                return
            task_ids = [str(task.get("id"))]
            run_all = False
    ui.info("开始执行签到...")
    try:
        results = asyncio.run(
            runner.run_tasks(cfg, task_ids, run_all=run_all, force=True, no_delay=True)
        )
    except Exception as exc:
        ui.err(f"执行失败: {exc}")
        ui.pause()
        return
    print_run_results(results)
    ui.pause()


def _menu_proxy(cfg: dict) -> None:
    proxy = copy.deepcopy(cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {})
    ui.info("说明：仅 Telegram 连接走代理；QQ 官方机器人与 Webhook 始终直连，不走代理。")
    enabled = ui.confirm("是否启用代理？", bool(proxy.get("enabled")))
    proxy["enabled"] = enabled
    if not enabled:
        _commit_config(cfg, lambda c: c.setdefault("proxy", {}).__setitem__("enabled", False))
        ui.ok("已关闭代理")
        return
    scheme = ui.ask("代理协议（socks5 / socks4 / http）", str(proxy.get("scheme") or "socks5")).strip().lower()
    if scheme in ("socks5", "socks4", "http"):
        proxy["scheme"] = scheme
    else:
        ui.warn("仅支持 socks5 / socks4 / http，保持原值")
    host = ui.ask("代理主机", str(proxy.get("host") or "127.0.0.1")).strip()
    if host:
        proxy["host"] = host
    try:
        current_port = int(proxy.get("port") or 1080)
    except (TypeError, ValueError):
        current_port = 1080
    proxy["port"] = ui.ask_int("代理端口", current_port, 1, 65535)
    proxy["username"] = ui.ask("代理用户名（可选）", str(proxy.get("username") or "")).strip()
    password = ui.ask_secret("代理密码（可选）", keep_existing=bool(proxy.get("password")))
    if password is not None:
        proxy["password"] = password
    _commit_config(cfg, lambda c: c.setdefault("proxy", {}).update(copy.deepcopy(proxy)))
    ui.ok("代理设置已保存")


def _menu_notify(cfg: dict) -> None:
    while True:
        notify_cfg = cfg.setdefault("notify", {})
        tg_on = bool((notify_cfg.get("tg_saved") or {}).get("enabled"))
        qq_on = bool((notify_cfg.get("qqbot") or {}).get("enabled"))
        wh_on = bool((notify_cfg.get("webhook") or {}).get("enabled"))
        try:
            print()
            ui.hr()
            print(ui.cyan(ui.bold(" 推送设置")))
            print(f" 1. TG 收藏夹推送 [{_on_off(tg_on)}]")
            print(f" 2. QQ 官方机器人 [{_on_off(qq_on)}]")
            print(f" 3. 通用 Webhook  [{_on_off(wh_on)}]")
            print(" 4. 发送测试推送")
            print(" 0. 返回")
            choice = ui.ask("请选择", "").strip()
        except ui.UserCancelled:
            return
        if choice in ("0", "q"):
            return
        if choice == "":
            continue
        if choice == "1":
            section = cfg.setdefault("notify", {}).setdefault("tg_saved", {})
            current = bool(section.get("enabled"))
            if ui.confirm(
                f"TG 收藏夹推送当前{'已开启' if current else '已关闭'}，是否{'关闭' if current else '开启'}？",
                True,
            ):
                new_val = not current
                _commit_config(
                    cfg,
                    lambda c: c.setdefault("notify", {}).setdefault("tg_saved", {}).__setitem__("enabled", new_val),
                )
                ui.ok(f"TG 收藏夹推送已{'开启' if new_val else '关闭'}")
        elif choice == "2":
            _menu_qqbot(cfg)
        elif choice == "3":
            _webhook_settings(cfg)
        elif choice == "4":
            _menu_test_push(cfg)
        else:
            ui.warn("无效选项")


def _menu_qqbot(cfg: dict) -> None:
    while True:
        qq = cfg.setdefault("notify", {}).setdefault("qqbot", {})
        enabled = bool(qq.get("enabled"))
        md_on = bool(qq.get("markdown", True))
        san_on = bool(qq.get("sanitize_urls", True))
        sb_on = bool(qq.get("sandbox"))
        has_secret = bool(qq.get("app_secret"))
        try:
            print()
            ui.hr()
            print(ui.cyan(ui.bold(" QQ 官方机器人")))
            print(f" AppID: {qq.get('app_id') or '-'} | Secret: {'已设置' if has_secret else '未设置'}")
            print(f" Scene: {qq.get('scene') or 'c2c'} | Target: {qq.get('target') or '-'}")
            ui.hr()
            print(f" 1. 启用 / 关闭 [{_on_off(enabled)}]")
            print(" 2. 链接一键绑定（推荐，自动填 AppID/Secret/OpenID）")
            print(" 3. 立即发送测试推送")
            print(" 4. 手动修改 AppID / AppSecret / Scene / Target")
            print(" 5. 单独修改 Target (OpenID)")
            print(f" 6. Markdown 渲染 [{_on_off(md_on)}]")
            print(f" 7. URL 清洗 [{_on_off(san_on)}]")
            print(f" 8. Sandbox 沙箱 [{_on_off(sb_on)}]")
            print(" 9. 高级：API Server / Token URL")
            print(" 0. 返回")
            choice = ui.ask("请选择", "").strip()
        except ui.UserCancelled:
            return
        if choice in ("0", "q"):
            return
        if choice == "":
            continue
        if choice == "1":
            new_enabled = not enabled
            _commit_config(
                cfg,
                lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).__setitem__("enabled", new_enabled),
            )
            ui.ok(f"QQ 机器人推送已{'启用' if new_enabled else '关闭'}")
        elif choice == "2":
            _qq_bind(cfg)
            ui.pause()
        elif choice == "3":
            ui.info("正在发送 QQ 测试推送...")
            _print_push_results(send_test_push(cfg, "qqbot"))
            ui.pause()
        elif choice == "4":
            qq_updates: dict = {}
            app_id = ui.ask("AppID", str(qq.get("app_id") or "")).strip()
            if app_id:
                qq_updates["app_id"] = app_id
            secret = ui.ask_secret("AppSecret", keep_existing=has_secret)
            if secret is not None:
                qq_updates["app_secret"] = secret.strip()
            scene = ui.ask("Scene（c2c / group / channel / dms）", str(qq.get("scene") or "c2c")).strip().lower()
            if scene in notify.QQ_SCENES:
                qq_updates["scene"] = scene
            else:
                ui.warn("Scene 无效，保持原值")
            target = ui.ask("Target（用户 openid / 群 openid / 子频道 ID / 频道 ID）", str(qq.get("target") or "")).strip()
            qq_updates["target"] = target

            def _update_qq_manual(latest: dict) -> None:
                sec = latest.setdefault("notify", {}).setdefault("qqbot", {})
                sec.update(qq_updates)
                if sec.get("app_id") and sec.get("app_secret") and sec.get("target"):
                    sec["enabled"] = True

            _commit_config(cfg, _update_qq_manual)
            ui.ok("QQ 机器人配置已保存")
        elif choice == "5":
            target = ui.ask("Target（用户 openid / 群 openid / 子频道 ID / 频道 ID）", str(qq.get("target") or "")).strip()
            _commit_config(
                cfg,
                lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).__setitem__("target", target),
            )
            ui.ok("Target 已更新")
        elif choice == "6":
            _commit_config(
                cfg,
                lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).__setitem__("markdown", not md_on),
            )
        elif choice == "7":
            _commit_config(
                cfg,
                lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).__setitem__("sanitize_urls", not san_on),
            )
        elif choice == "8":
            _commit_config(
                cfg,
                lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).__setitem__("sandbox", not sb_on),
            )
        elif choice == "9":
            _qq_advanced(cfg)
        else:
            ui.warn("无效选项")


def _qq_advanced(cfg: dict) -> None:
    qq = cfg.setdefault("notify", {}).setdefault("qqbot", {})
    qq_updates: dict[str, str] = {}
    ui.warn("注意：自定义 API Server 会收到真实的 QQBot Access Token，仅在完全信任该服务器时设置。")
    raw_server = ui.ask("API Server（输入 default/clear 恢复官方默认）", str(qq.get("server") or "")).strip()
    if raw_server.lower() in ("default", "clear", "-"):
        qq_updates["server"] = ""
    elif raw_server:
        if not notify.is_valid_qq_api_base(raw_server):
            ui.warn("API Server 必须是无查询串的合法 HTTPS URL，未保存")
        else:
            qq_updates["server"] = raw_server
    raw_token_url = ui.ask("Token URL（输入 default/clear 恢复官方默认）", str(qq.get("token_url") or "")).strip()
    if raw_token_url.lower() in ("default", "clear", "-"):
        qq_updates["token_url"] = ""
    elif raw_token_url:
        _, tok_err = notify._resolve_token_url(raw_token_url)
        if tok_err:
            ui.warn(f"Token URL 无效（{tok_err}），未保存")
        else:
            qq_updates["token_url"] = raw_token_url
    if qq_updates:
        _commit_config(cfg, lambda c: c.setdefault("notify", {}).setdefault("qqbot", {}).update(qq_updates))
    ui.ok("高级设置已保存")


def _qq_bind(cfg: dict) -> None:
    if not qqbot_qr.has_crypto():
        ui.err("缺少 cryptography 依赖，无法解密绑定结果。请执行: pip install cryptography")
        return
    ui.info("即将创建 QQ 机器人绑定任务，请在手机 QQ 中打开链接完成绑定...")

    def on_url(url: str) -> None:
        print()
        ui.ok("请在手机 QQ 中打开以下链接完成绑定：")
        print("  " + ui.cyan(url))
        print()

    def on_expired() -> None:
        ui.warn("绑定链接已过期，正在刷新...")

    def on_error(exc: Exception, count: int) -> None:
        ui.warn(f"轮询失败（第 {count} 次）: {exc}")

    try:
        result = qqbot_qr.qr_connect(on_url=on_url, on_expired=on_expired, on_error=on_error)
    except KeyboardInterrupt:
        ui.warn("已取消绑定")
        return
    except Exception as exc:
        ui.err(f"绑定失败: {exc}")
        return
    latest_cfg, summary = update_config(lambda c: apply_qq_binding(c, result))
    cfg.clear()
    cfg.update(latest_cfg)
    if not summary["has_secret"]:
        ui.warn("绑定未返回 AppSecret，保留原有值")
    ui.ok("QQ 机器人绑定成功，已保存并启用")
    print(f"  AppID: {summary['app_id']}")
    user_openid = summary["user_openid"]
    scene = summary["scene"]
    if user_openid:
        print(f"  User OpenID: {user_openid}")
        if scene != "c2c":
            ui.warn(f"当前 scene 为 {scene}，未自动覆盖 target，请按需手动更新")
    elif not summary["target"]:
        ui.warn("未返回 user_openid，请先用手机 QQ 给该机器人发一条消息或手动填写 target")
    if summary["target"] and ui.confirm("是否立即发送测试推送？", True):
        ui.info("正在发送 QQ 测试推送...")
        _print_push_results(send_test_push(cfg, "qqbot"))


def _webhook_settings(cfg: dict) -> None:
    webhook = cfg.setdefault("notify", {}).setdefault("webhook", {})
    ui.info("Webhook 直连发送，不走 Telegram 代理。")
    enabled = ui.confirm("是否启用 Webhook？", bool(webhook.get("enabled")))
    if not enabled:
        _commit_config(
            cfg,
            lambda c: c.setdefault("notify", {}).setdefault("webhook", {}).__setitem__("enabled", False),
        )
        ui.ok("已关闭 Webhook")
        return
    wh_updates: dict = {"enabled": True}
    has_url = bool(str(webhook.get("url") or "").strip())
    new_url = ui.ask_secret("Webhook URL（http/https，输入内容不回显）", keep_existing=has_url)
    if new_url is not None:
        url = new_url.strip()
        if notify.is_valid_webhook_url(url):
            wh_updates["url"] = url
        else:
            ui.warn("Webhook URL 无效（仅支持 http/https，且不能包含 user:pass@），保持原值")
    has_headers = bool(webhook.get("headers"))
    raw_headers = ui.ask_secret(
        "自定义请求头 JSON（如 {\"Authorization\":\"Bearer ...\"}，输入 {} 清空，不回显）",
        keep_existing=has_headers,
    )
    if raw_headers is not None:
        text = raw_headers.strip()
        headers, hdr_err = notify.validate_webhook_headers(text if text else "{}")
        if hdr_err:
            ui.warn(f"请求头无效（{hdr_err}），保持原值")
        else:
            wh_updates["headers"] = headers
    _commit_config(cfg, lambda c: c.setdefault("notify", {}).setdefault("webhook", {}).update(wh_updates))
    ui.ok("Webhook 设置已保存")


def _menu_test_push(cfg: dict) -> None:
    print(" 1. 测试 TG 收藏夹")
    print(" 2. 测试 QQ 官方机器人")
    print(" 3. 测试 Webhook")
    print(" 4. 测试全部已启用渠道")
    print(" 0. 返回")
    choice = ui.ask("请选择", "4").strip()
    mapping = {"1": "tg_saved", "2": "qqbot", "3": "webhook", "4": "all"}
    if choice in ("0", "q"):
        return
    only = mapping.get(choice)
    if not only:
        ui.warn("无效选项")
        return
    ui.info("正在发送测试推送...")
    results = send_test_push(cfg, only)
    _print_push_results(results)
    ui.pause()


def _menu_cron(cfg: dict) -> None:
    while True:
        try:
            print()
            ui.hr()
            print(ui.cyan(ui.bold(" 定时任务（crontab）")))
            print(" 1. 查看当前 crontab 块")
            print(" 2. 立即同步 crontab")
            print(" 3. 清除全部 tgq 定时任务")
            print(" 0. 返回")
            choice = ui.ask("请选择", "").strip()
        except ui.UserCancelled:
            return
        if choice in ("0", "q"):
            return
        if choice == "":
            continue
        if choice == "1":
            _cron_show(cfg)
            ui.pause()
        elif choice == "2":
            _sync_cron(cfg)
            ui.pause()
        elif choice == "3":
            if ui.confirm("确定清除全部 tgq 定时任务？", False):
                try:
                    scheduler.remove_crontab()
                    ui.ok("已清除 tgq 定时任务")
                except Exception as exc:
                    ui.err(f"清除失败: {exc}")
                ui.pause()
        else:
            ui.warn("无效选项")


def _cron_show(cfg: dict) -> None:
    tz_name = str(cfg.get("timezone") or "Asia/Shanghai")
    print(f" 配置时区 : {ui.cyan(tz_name)}")
    print(f" 系统时区 : {ui.cyan(scheduler.system_tz_label())}")
    ui.warn("crontab 不写 CRON_TZ；Alpine BusyBox crond 使用系统时区，请确保系统时区与任务时区一致。")
    try:
        block = scheduler.get_current_block()
        synced = scheduler.is_synced(cfg)
    except Exception as exc:
        ui.err(f"读取 crontab 失败: {exc}")
        return
    print(f" 同步状态 : {ui.green('已同步') if synced else ui.yellow('未同步')}")
    if not block:
        ui.info("当前没有 tgq 定时任务块")
        return
    print(ui.gray(scheduler.BLOCK_START))
    for line in block:
        print("  " + line)
    print(ui.gray(scheduler.BLOCK_END))


def _menu_logs(cfg: dict) -> None:
    ui.hr()
    print(ui.cyan(ui.bold(" 最近日志（最后 50 行）")))
    tail = read_log_tail(50)
    print(tail if tail else ui.gray("（暂无日志）"))
    ui.hr()
    print(ui.cyan(ui.bold(" 最近签到状态")))
    state = load_state()
    task_states = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    if not tasks:
        ui.info("暂无任务")
        return
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "")
        entry = task_states.get(task_id) if isinstance(task_states.get(task_id), dict) else {}
        if not entry:
            print(f" {task_id} {task.get('name', '')} | 尚未执行")
            continue
        reply = str(entry.get("reply") or "").replace("\n", " ")[:100]
        error = str(entry.get("error") or "").replace("\n", " ")[:100]
        last_ok = entry.get("last_ok_date") or entry.get("last_date") or "-"
        bal_part = f" | 余额: {runner.format_balance(entry['last_balance'])}" if entry.get("last_balance") is not None else ""
        print(
            f" {task_id} {task.get('name', '')} | 状态: {entry.get('status', '-')} | "
            f"最近成功: {last_ok}{bal_part} | 最近运行: {entry.get('last_run_at') or '-'}"
        )
        if reply:
            print(f"   回复: {reply}")
        if error:
            print(f"   错误: {error}")
    ui.pause()


def _menu_config(cfg: dict) -> None:
    ui.hr()
    print(ui.cyan(ui.bold(" 当前配置（已脱敏）")))
    print(json.dumps(redact_config(cfg), indent=2, ensure_ascii=False))
    ui.hr()
    current_tz = str(cfg.get("timezone") or "Asia/Shanghai")
    new_tz = ui.ask("时区（IANA 名称，如 Asia/Shanghai）", current_tz).strip()
    if new_tz and new_tz != current_tz:
        if not validate_timezone(new_tz):
            ui.err(f"无效时区（或系统缺少 tzdata）: {new_tz}，未保存")
        else:
            cfg["timezone"] = new_tz
            update_config(lambda c: c.__setitem__("timezone", new_tz))
            ui.ok(f"时区已设置为 {new_tz}")
    ui.warn("提醒：crontab 使用系统时区，请确保系统时区与任务时区一致。")


def _menu_update(cfg: dict) -> None:
    try:
        command = build_install_command("update")
    except FileNotFoundError as exc:
        ui.err(str(exc))
        return
    ui.info("更新将调用 install.sh --update；支持通过 TGQ_GH_PROXY / TGQ_PIP_INDEX 指定镜像。")
    if not ui.confirm("是否继续更新 tgq？", True):
        return
    try:
        proc = subprocess.run(command, check=False)
    except Exception as exc:
        ui.err(f"更新失败: {exc}")
        return
    if proc.returncode == 0:
        ui.ok("tgq 更新完成")
    else:
        ui.err(f"更新失败，退出码 {proc.returncode}")


def _menu_uninstall(cfg: dict) -> bool:
    try:
        command = build_install_command("uninstall")
    except FileNotFoundError as exc:
        ui.err(str(exc))
        return False
    try:
        proc = subprocess.run(command, check=False)
    except Exception as exc:
        ui.err(f"卸载失败: {exc}")
        return False
    return proc.returncode == 0


def run_menu() -> int:
    while True:
        try:
            cfg = load_config()
        except ConfigError as exc:
            ui.err(str(exc))
            ui.info("提示：请先运行 tgq doctor 检查配置文件或从备份恢复，再打开菜单。")
            return 1
        try:
            _print_header(cfg)
            print(ui.green(" 1.") + " 账号管理")
            print(ui.green(" 2.") + " 任务管理")
            print(ui.green(" 3.") + " 立即签到")
            print(ui.green(" 4.") + " 代理设置")
            print(ui.green(" 5.") + " 推送设置")
            print(ui.green(" 6.") + " 定时任务")
            print(ui.green(" 7.") + " 查看日志 & 最近状态")
            print(ui.green(" 8.") + " 配置与时区")
            print(ui.green(" 9.") + " 更新 tgq")
            print(ui.yellow(" 0.") + " 卸载 tgq")
            print(ui.gray(" q. 退出"))
            choice = ui.ask("请输入序号", "").strip().lower()
        except ui.UserCancelled:
            print()
            ui.info("已退出")
            return
        if choice in ("q", "quit", "exit"):
            ui.info("再见")
            return
        if choice == "":
            continue
        if choice == "0":
            if _menu_uninstall(cfg):
                return
            continue
        handlers = {
            "1": _menu_account,
            "2": _menu_tasks,
            "3": _menu_run,
            "4": _menu_proxy,
            "5": _menu_notify,
            "6": _menu_cron,
            "7": _menu_logs,
            "8": _menu_config,
            "9": _menu_update,
        }
        handler = handlers.get(choice)
        if not handler:
            ui.warn("无效选项，请重新输入")
            continue
        try:
            handler(cfg)
        except ui.UserCancelled:
            ui.info("已返回上一级")
        except Exception as exc:
            ui.err(f"操作失败: {exc}")
