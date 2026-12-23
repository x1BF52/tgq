from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import re
import subprocess
import sys

from . import __version__, notify, qqbot_qr, scheduler, tg_client, ui
from .config import (
    ConfigError,
    StateError,
    append_log,
    apply_qq_binding,
    build_install_command,
    find_bin_dir,
    find_task,
    generate_task_id,
    get_install_dir,
    load_config,
    load_state,
    make_task,
    parse_chat_id,
    read_log_tail,
    redact_config,
    remove_task_by_key,
    update_config,
    validate_task_id,
    validate_timezone,
)


_parse_chat_id = parse_chat_id


def _ensure_telegram_config(cfg: dict) -> None:
    tg = cfg.setdefault("telegram", {})
    if not tg.get("api_id"):
        raw = ui.ask("api_id（my.telegram.org 获取）")
        try:
            api_id = int(raw)
            if api_id <= 0:
                raise ValueError
        except ValueError as exc:
            raise RuntimeError("api_id 必须是正整数") from exc
        tg["api_id"] = api_id
    if not tg.get("api_hash"):
        tg["api_hash"] = (ui.ask_secret("api_hash") or "").strip()
        if not tg.get("api_hash"):
            raise RuntimeError("api_hash 不能为空")
    if not tg.get("phone"):
        tg["phone"] = ui.ask("手机号（含国家码，如 +8613800000000）", "").strip()
    tg_updates = {
        "api_id": tg.get("api_id"),
        "api_hash": tg.get("api_hash"),
        "phone": tg.get("phone"),
    }
    update_config(lambda c: c.setdefault("telegram", {}).update(tg_updates))


def cmd_login(args) -> int:
    cfg = load_config()
    _ensure_telegram_config(cfg)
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
    except Exception as exc:
        ui.err(f"登录失败: {exc}")
        return 1
    phone = str((cfg.get("telegram") or {}).get("phone") or "")
    update_config(lambda c: c.setdefault("telegram", {}).update({"user_info": display, "phone": phone}))
    return 0


def cmd_logout(args) -> int:
    cfg = load_config()
    local_only = bool(getattr(args, "local_only", False))
    try:
        res = asyncio.run(tg_client.logout(cfg, local_only=local_only))
    except Exception as exc:
        ui.err(f"退出登录失败: {exc}")
        return 1
    update_config(lambda c: c.setdefault("telegram", {}).__setitem__("user_info", ""))
    if not res.get("local_removed"):
        ui.err(f"本地会话清理失败: {res.get('local_error')}")
        return 1
    if local_only:
        ui.ok("已清除本地会话文件（未撤销 Telegram 服务端会话）")
        return 0
    if not res.get("remote_ok"):
        ui.warn(f"已清除本地会话，但远端注销失败（该会话在 Telegram 服务端可能仍然有效）: {res.get('remote_error')}")
        return 1
    ui.ok("已退出登录并删除本地会话")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    as_json = bool(getattr(args, "json", False))
    try:
        logged_in, display = asyncio.run(tg_client.get_login_status(cfg))
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "logged_in": False, "error": str(exc)}, ensure_ascii=False))
        else:
            ui.err(f"检查状态失败: {exc}")
        return 1
    if logged_in:
        update_config(lambda c: c.setdefault("telegram", {}).__setitem__("user_info", display))
        if as_json:
            print(json.dumps({"ok": True, "logged_in": True, "user": display}, ensure_ascii=False))
        else:
            ui.ok(f"在线: {display}")
        return 0
    if as_json:
        print(json.dumps({"ok": False, "logged_in": False, "detail": display}, ensure_ascii=False))
    else:
        ui.warn(f"未登录: {display}")
    return 1


def cmd_groups(args) -> int:
    cfg = load_config()
    limit = max(1, int(args.limit))
    try:
        groups = asyncio.run(tg_client.list_groups(cfg, limit=limit))
    except Exception as exc:
        ui.err(f"获取群列表失败: {exc}")
        return 1
    if not groups:
        ui.info("未找到群组/超级群")
        return 0
    for index, group in enumerate(groups, 1):
        username = f" @{group.get('username')}" if group.get("username") else ""
        kind = "频道" if group.get("is_channel") else "群组"
        print(f" {index:>2}. [{kind}] {group.get('title', '')} ({group.get('id')}){username}")
    return 0


def cmd_ls(args) -> int:
    cfg = load_config()
    if getattr(args, "json", False):
        state = load_state()
        tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
        tasks_state = state.get("tasks") if isinstance(state.get("tasks"), dict) else {}
        payload = [
            {"task": t, "state": tasks_state.get(str(t.get("id") or ""), {})}
            for t in tasks
            if isinstance(t, dict)
        ]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    from .menu import print_tasks

    print_tasks(cfg)
    return 0


def cmd_add(args) -> int:
    cfg = load_config()
    tasks = cfg.setdefault("tasks", [])
    existing_ids = {str(task.get("id")) for task in tasks if isinstance(task, dict)}
    raw_chat = args.chat
    if not raw_chat:
        raw_chat = ui.ask("目标群 ID 或 @username")
    if not str(raw_chat or "").strip():
        ui.err("目标群不能为空")
        return 1
    chat_id = _parse_chat_id(raw_chat)
    name = args.name or ui.ask("任务名称", str(chat_id))
    if args.id:
        if not validate_task_id(args.id):
            ui.err("任务 ID 需以字母/数字/下划线开头，可含短横线，长度 1~32，且不能为保留词 all")
            return 1
        if args.id in existing_ids:
            ui.err(f"任务 ID 已存在: {args.id}")
            return 1
        task_id = args.id
    else:
        task_id = generate_task_id(existing_ids)
    raw_cron = args.cron if args.cron is not None else scheduler.default_cron_for_system()
    if not scheduler.validate_cron(raw_cron):
        ui.err("cron 表达式无效（需要标准 5 段）")
        return 1
    cron = scheduler.normalize_cron(raw_cron)
    if args.balance_threshold is not None and not math.isfinite(args.balance_threshold):
        ui.err("余额报警阈值必须是有限数字")
        return 1
    notify_on = str(args.notify_on or "all").strip().lower()
    if notify_on not in ("all", "fail", "none"):
        ui.err("notify_on 只能是 all / fail / none")
        return 1
    from . import runner as _runner_mod

    for flag, raw_pat in (
        ("--balance-regex", args.balance_regex),
        ("--success-regex", args.success_regex),
        ("--duplicate-regex", args.duplicate_regex),
        ("--failure-regex", args.failure_regex),
    ):
        pat = str(raw_pat or "").strip()
        if pat:
            if len(pat) > _runner_mod.MAX_BALANCE_REGEX_LEN:
                ui.err(f"{flag} 过长（最多 {_runner_mod.MAX_BALANCE_REGEX_LEN} 字符）")
                return 1
            try:
                re.compile(pat)
            except re.error as exc:
                ui.err(f"{flag} 正则无效: {exc}")
                return 1
    task = make_task(
        task_id=task_id,
        name=name,
        chat_id=chat_id,
        chat_title=args.title or "",
        command=args.command or "/checkin@HyVPS_Bot",
        cron=cron,
        delay_min=args.delay_min,
        delay_max=args.delay_max,
        wait_reply=args.wait_reply,
        reply_from=args.reply_from or "",
        retries=args.retries,
        retry_delay=args.retry_delay,
        enabled=not args.disabled,
        notify_on=notify_on,
        balance_threshold=args.balance_threshold,
        balance_regex=args.balance_regex or "",
        balance_alert_mode=args.balance_alert_mode or "first",
        success_regex=args.success_regex or "",
        duplicate_regex=args.duplicate_regex or "",
        failure_regex=args.failure_regex or "",
        unknown_as_ok=not bool(args.strict_reply),
    )

    def _add_task(latest: dict) -> str:
        tlist = latest.setdefault("tasks", [])
        latest_ids = {str(t.get("id")) for t in tlist if isinstance(t, dict)}
        if task["id"] in latest_ids:
            if args.id:
                raise RuntimeError(f"任务 ID 已存在: {args.id}")
            task["id"] = generate_task_id(latest_ids)
        tlist.append(task)
        return str(task["id"])

    cfg, final_id = update_config(_add_task)
    ui.ok(f"已添加任务 {final_id}: {name}")
    ui.info(
        f"定时: {cron} | 系统时区: {scheduler.system_tz_label()} | 配置时区: {cfg.get('timezone') or 'Asia/Shanghai'}"
    )
    if args.sync:
        try:
            lines = scheduler.sync_crontab(cfg)
            ui.ok(f"已同步 crontab，共 {len(lines)} 条")
        except Exception as exc:
            ui.err(f"同步 crontab 失败: {exc}")
            return 1
    else:
        ui.info("提示：运行 tgq cron sync 可同步定时任务到 crontab")
    return 0


def cmd_rm(args) -> int:
    _, task = remove_task_by_key(args.key)
    if not task:
        ui.err(f"未找到任务: {args.key}")
        return 1
    ui.ok(f"已删除任务 {task.get('id')} ({task.get('name')})")
    ui.info("提示：运行 tgq cron sync 更新定时任务")
    return 0


def cmd_enable(args, enabled: bool) -> int:
    def _toggle(latest: dict):
        task = find_task(latest, args.key)
        if not task:
            return None
        task["enabled"] = enabled
        return task

    _, task = update_config(_toggle)
    if not task:
        ui.err(f"未找到任务: {args.key}")
        return 1
    ui.ok(f"任务 {task.get('id')} 已{'启用' if enabled else '停用'}")
    ui.info("提示：运行 tgq cron sync 更新定时任务")
    return 0


def _notify_unattended_data_error(cfg: dict | None, kind: str, error: str) -> None:
    append_log(f"[tgq] {kind}: {error}")
    if not isinstance(cfg, dict):
        return
    try:
        cfg_http = copy.deepcopy(cfg)
        notify_part = cfg_http.setdefault("notify", {})
        if isinstance(notify_part, dict):
            tg_part = notify_part.setdefault("tg_saved", {})
            if isinstance(tg_part, dict):
                tg_part["enabled"] = False
        title = f"⚠️ TGQ {kind}"
        body = f"定时签到因数据文件异常中止，请尽快检查。\n错误: {error}\n排查: 运行 tgq doctor"
        notify.dispatch_notifications(cfg_http, title, body, {"type": "error", "kind": kind, "error": error})
    except Exception:
        pass


def cmd_run(args) -> int:
    as_json = bool(getattr(args, "json", False))
    scheduled_id = getattr(args, "scheduled_id", None)
    unattended = scheduled_id is not None or not sys.stdin.isatty()
    try:
        cfg = load_config()
    except ConfigError as exc:
        if unattended:
            fallback_cfg = load_config(backup_on_error=False, allow_corrupt=True)
            _notify_unattended_data_error(fallback_cfg, "配置文件损坏", str(exc))
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc), "results": []}, ensure_ascii=False))
        else:
            ui.err(str(exc))
        return 1
    targets = list(args.targets or [])
    if scheduled_id is not None and targets:
        msg = "--scheduled-id 不能与位置参数同时使用"
        if as_json:
            print(json.dumps({"ok": False, "error": msg, "results": []}, ensure_ascii=False))
        else:
            ui.err(msg)
        return 1
    run_all = False
    task_ids = None
    if scheduled_id is None:
        if not targets or "all" in targets:
            run_all = True
        else:
            for key in targets:
                if not find_task(cfg, str(key)):
                    if as_json:
                        print(json.dumps({"ok": False, "error": f"未找到任务: {key}", "results": []}, ensure_ascii=False))
                    else:
                        ui.err(f"未找到任务: {key}")
                    return 1
            task_ids = targets
    from . import runner
    from .menu import print_run_results

    try:
        results = asyncio.run(
            runner.run_tasks(
                cfg,
                task_ids,
                run_all=run_all,
                force=bool(args.force),
                no_delay=bool(args.no_delay),
                scheduled_id=scheduled_id,
            )
        )
    except StateError as exc:
        if unattended:
            _notify_unattended_data_error(cfg, "状态文件损坏", str(exc))
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc), "results": []}, ensure_ascii=False))
        else:
            ui.err(str(exc))
        return 1
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc), "results": []}, ensure_ascii=False))
        else:
            ui.err(f"执行失败: {exc}")
        return 1
    has_task_fail = any(res.get("status") not in ("ok", "skipped") for res in results)
    has_notify_fail = any(
        isinstance(n, dict) and not n.get("ok")
        for res in results
        for n in (res.get("notifications") or [])
    )
    if as_json:
        print(
            json.dumps(
                {
                    "ok": not has_task_fail and not has_notify_fail,
                    "results": results,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print_run_results(results)
    if has_task_fail:
        return 1
    if has_notify_fail:
        return 2
    return 0


def cmd_notify_test(args) -> int:
    cfg = load_config()
    from .menu import _print_push_results, send_test_push

    channel = args.channel or "all"
    results = send_test_push(cfg, channel)
    _print_push_results(results)
    if not results:
        return 1
    return 0 if all(item.get("ok") for item in results) else 1


def cmd_notify_qq_bind(args) -> int:
    cfg = load_config()
    if not qqbot_qr.has_crypto():
        ui.err("缺少 cryptography 依赖，无法解密绑定结果。请执行: pip install cryptography")
        return 1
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
        return 130
    except Exception as exc:
        ui.err(f"绑定失败: {exc}")
        return 1
    _, summary = update_config(lambda c: apply_qq_binding(c, result))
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
    return 0


def cmd_cron(args) -> int:
    action = args.cron_cmd
    if action == "rm":
        try:
            scheduler.remove_crontab()
        except Exception as exc:
            ui.err(f"清除 crontab 失败: {exc}")
            return 1
        ui.ok("已清除全部 tgq 定时任务")
        return 0
    if action == "sync":
        cfg = load_config()
        try:
            lines = scheduler.sync_crontab(cfg)
        except Exception as exc:
            ui.err(f"同步 crontab 失败: {exc}")
            return 1
        ui.ok(f"已同步 crontab，共 {len(lines)} 条 tgq 定时任务")
        return 0
    if action == "show":
        cfg = load_config(backup_on_error=False, allow_corrupt=True)
        as_json = bool(getattr(args, "json", False))
        try:
            block = scheduler.get_current_block()
            synced = scheduler.is_synced(cfg)
        except Exception as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            else:
                ui.err(f"读取 crontab 失败: {exc}")
            return 1
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "timezone": cfg.get("timezone") or "Asia/Shanghai",
                        "system_timezone": scheduler.system_tz_label(),
                        "synced": synced,
                        "lines": block,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        print(f"配置时区: {cfg.get('timezone') or 'Asia/Shanghai'}")
        print(f"系统时区: {scheduler.system_tz_label()}")
        ui.warn("crontab 不写 CRON_TZ；Alpine BusyBox crond 使用系统时区。")
        print(f"同步状态: {'已同步' if synced else '未同步'}")
        if block:
            print(scheduler.BLOCK_START)
            for line in block:
                print(line)
            print(scheduler.BLOCK_END)
        else:
            ui.info("当前没有 tgq 定时任务块")
        return 0
    ui.err("未知 cron 子命令")
    return 1


def cmd_log(args) -> int:
    tail = read_log_tail(args.lines)
    if tail:
        print(tail)
    else:
        ui.info("暂无日志")
    return 0


def cmd_config(args) -> int:
    as_json = bool(getattr(args, "json", False))
    if args.timezone:
        new_tz = args.timezone.strip()
        if not validate_timezone(new_tz):
            if as_json:
                print(json.dumps({"ok": False, "error": f"无效时区（或系统缺少 tzdata）: {new_tz}"}, ensure_ascii=False))
            else:
                ui.err(f"无效时区（或系统缺少 tzdata）: {new_tz}")
            return 1
        cfg, _ = update_config(lambda c: c.__setitem__("timezone", new_tz))
        if not as_json:
            ui.ok(f"时区已设置为 {cfg['timezone']}")
    else:
        cfg = load_config()
    print(json.dumps(redact_config(cfg), indent=2, ensure_ascii=False))
    return 0


def cmd_doctor(args) -> int:
    from .doctor import run_doctor

    report = run_doctor(online=bool(getattr(args, "online", False)))
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(ui.cyan(ui.bold(f"tgq doctor (v{report['version']})")))
        ui.hr()
        for item in report["checks"]:
            st = item["status"]
            label = f"{item['name']}: {item['detail']}"
            if st == "ok":
                ui.ok(label)
            elif st == "warn":
                ui.warn(label)
            else:
                ui.err(label)
    return 0 if report["ok"] else 1


def cmd_balance_test(args) -> int:
    from . import runner

    text = str(args.text or "")
    regex = str(args.regex or "")
    value = runner.extract_balance(text, regex)
    semantic = runner.classify_reply(text)
    payload = {
        "matched": value is not None,
        "balance": value,
        "formatted": runner.format_balance(value) if value is not None else None,
        "semantic_status": semantic,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        if value is not None:
            ui.ok(f"提取成功: {payload['formatted']} | 语义判定: {semantic}")
        else:
            ui.warn(f"未提取到余额 | 语义判定: {semantic}")
    return 0 if value is not None else 1


def cmd_update(args) -> int:
    install_dir = get_install_dir()
    try:
        command = build_install_command("update", install_dir=install_dir, bin_dir=find_bin_dir(install_dir))
    except FileNotFoundError as exc:
        ui.err(str(exc))
        return 1
    proc = subprocess.run(command, check=False)
    return int(proc.returncode)


def cmd_uninstall(args) -> int:
    install_dir = get_install_dir()
    try:
        command = build_install_command(
            "uninstall",
            install_dir=install_dir,
            bin_dir=find_bin_dir(install_dir),
            yes=bool(args.yes),
        )
    except FileNotFoundError as exc:
        ui.err(str(exc))
        return 1
    proc = subprocess.run(command, check=False)
    return int(proc.returncode)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgq",
        description="轻量 Telegram 个人号定时签到 CLI 管理工具",
    )
    parser.add_argument("-v", "--version", action="version", version=f"tgq {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand")

    p_login = subparsers.add_parser("login", help="配置并登录 Telegram")
    p_login.set_defaults(func=cmd_login)

    p_logout = subparsers.add_parser("logout", help="退出 Telegram 登录")
    p_logout.add_argument("--local-only", action="store_true", help="仅删除本地会话文件，不连网注销服务端会话")
    p_logout.set_defaults(func=cmd_logout)

    p_status = subparsers.add_parser("status", help="检查 Telegram 在线状态")
    p_status.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_status.set_defaults(func=cmd_status)

    p_groups = subparsers.add_parser("groups", help="查看群组列表")
    p_groups.add_argument("--limit", type=int, default=50)
    p_groups.set_defaults(func=cmd_groups)

    p_ls = subparsers.add_parser("ls", help="列出签到任务")
    p_ls.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_ls.set_defaults(func=cmd_ls)

    p_add = subparsers.add_parser("add", help="添加签到任务")
    p_add.add_argument("--id", default=None)
    p_add.add_argument("--name", default="")
    p_add.add_argument("--chat", default="")
    p_add.add_argument("--title", default="")
    p_add.add_argument("--command", default="/checkin@HyVPS_Bot")
    p_add.add_argument("--cron", default=None)
    p_add.add_argument("--delay-min", type=int, default=0)
    p_add.add_argument("--delay-max", type=int, default=1800)
    p_add.add_argument("--wait-reply", type=int, default=15)
    p_add.add_argument("--reply-from", default="")
    p_add.add_argument("--retries", type=int, default=1)
    p_add.add_argument("--retry-delay", type=int, default=120)
    p_add.add_argument("--notify-on", default="all")
    p_add.add_argument("--balance-threshold", type=float, default=None, help="余额低于该阈值时报警")
    p_add.add_argument("--balance-regex", default="", help="自定义余额提取正则（留空用默认）")
    p_add.add_argument(
        "--balance-alert-mode",
        choices=("first", "daily", "always"),
        default="first",
        help="余额报警频率（默认 first：首次跌破，恢复时自动通知）",
    )
    p_add.add_argument("--success-regex", default="", help="自定义成功回复正则")
    p_add.add_argument("--duplicate-regex", default="", help="自定义重复签到回复正则")
    p_add.add_argument("--failure-regex", default="", help="自定义失败回复正则")
    p_add.add_argument("--strict-reply", action="store_true", help="无法判定回复语义或超时时视为失败")
    p_add.add_argument("--disabled", action="store_true")
    p_add.add_argument("--sync", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_rm = subparsers.add_parser("rm", help="删除签到任务")
    p_rm.add_argument("key", help="任务序号 / ID / 名称")
    p_rm.set_defaults(func=cmd_rm)

    p_enable = subparsers.add_parser("enable", help="启用任务")
    p_enable.add_argument("key", help="任务序号 / ID / 名称")
    p_enable.set_defaults(func=lambda args: cmd_enable(args, True))

    p_disable = subparsers.add_parser("disable", help="停用任务")
    p_disable.add_argument("key", help="任务序号 / ID / 名称")
    p_disable.set_defaults(func=lambda args: cmd_enable(args, False))

    p_run = subparsers.add_parser("run", help="立即执行签到任务")
    p_run.add_argument("targets", nargs="*", help="任务序号 / ID / 名称，或 all")
    p_run.add_argument("--scheduled-id", default=None, help="仅供 cron 调用：按精确任务 ID 执行（仅启用任务，不回退序号/名称）")
    p_run.add_argument("--force", action="store_true", help="忽略今日已签到记录并跳过随机延迟")
    p_run.add_argument("--no-delay", action="store_true", help="跳过随机延迟")
    p_run.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_run.set_defaults(func=cmd_run)

    p_notify = subparsers.add_parser("notify", help="推送测试与 QQ 绑定")
    notify_sub = p_notify.add_subparsers(dest="notify_cmd", required=True)
    p_notify_test = notify_sub.add_parser("test", help="发送测试推送")
    p_notify_test.add_argument(
        "channel",
        nargs="?",
        default="all",
        help="all / tg_saved / tg / qqbot / webhook",
    )
    p_notify_test.set_defaults(func=cmd_notify_test)
    p_notify_bind = notify_sub.add_parser("qq-bind", help="链接绑定 QQ 官方机器人")
    p_notify_bind.set_defaults(func=cmd_notify_qq_bind)

    p_cron = subparsers.add_parser("cron", help="管理 crontab 定时任务")
    cron_sub = p_cron.add_subparsers(dest="cron_cmd", required=True)
    for action in ("sync", "rm", "show"):
        p_action = cron_sub.add_parser(action, help=f"cron {action}")
        if action == "show":
            p_action.add_argument("--json", action="store_true", help="以 JSON 输出")
        p_action.set_defaults(func=cmd_cron)

    p_log = subparsers.add_parser("log", help="查看最近日志")
    p_log.add_argument("--lines", type=int, default=50)
    p_log.set_defaults(func=cmd_log)

    p_config = subparsers.add_parser("config", help="查看脱敏配置")
    p_config.add_argument("--timezone", default=None, help="设置时区")
    p_config.add_argument("--json", action="store_true", help="以 JSON 输出（默认即为 JSON）")
    p_config.set_defaults(func=cmd_config)

    p_doctor = subparsers.add_parser("doctor", help="检查环境、配置、权限与定时任务健康状态")
    p_doctor.add_argument("--online", action="store_true", help="联网检查 Telegram 登录态")
    p_doctor.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_doctor.set_defaults(func=cmd_doctor)

    p_btest = subparsers.add_parser("balance-test", help="测试余额提取与回复语义判定")
    p_btest.add_argument("--text", required=True, help="模拟的机器人回复文本")
    p_btest.add_argument("--regex", default="", help="自定义余额正则（留空用默认）")
    p_btest.add_argument("--json", action="store_true", help="以 JSON 输出")
    p_btest.set_defaults(func=cmd_balance_test)

    p_update = subparsers.add_parser("update", help="更新 tgq")
    p_update.set_defaults(func=cmd_update)

    p_uninstall = subparsers.add_parser("uninstall", help="卸载 tgq")
    p_uninstall.add_argument("--yes", action="store_true")
    p_uninstall.set_defaults(func=cmd_uninstall)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "subcommand", None):
        if not sys.stdin.isatty():
            parser.print_help(sys.stderr)
            return 2
        try:
            from . import menu

            return int(menu.run_menu() or 0)
        except (KeyboardInterrupt, ui.UserCancelled):
            print()
            return 130
        except Exception as exc:
            ui.err(str(exc))
            ui.info("提示：可运行 tgq doctor 检查配置文件与环境状态。")
            return 1
    try:
        return int(args.func(args))
    except (KeyboardInterrupt, ui.UserCancelled):
        print()
        ui.warn("已取消")
        return 130
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            ui.err(str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
