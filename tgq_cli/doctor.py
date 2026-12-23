from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import __version__, notify, runner, scheduler, tg_client
from .config import get_data_dir, load_config, session_path, validate_task_id, validate_timezone


def _find_backups(path: Path) -> list[str]:
    parent = path.parent
    if not parent.is_dir():
        return []
    prefix = path.name + ".bak"
    return sorted(p.name for p in parent.iterdir() if p.name == prefix or p.name.startswith(prefix + "."))


def _check_json_file(path: Path, label: str) -> dict:
    backups = _find_backups(path)
    if not path.exists():
        detail = f"{path} 尚未创建"
        if backups:
            return {"name": label, "status": "warn", "detail": f"{detail}（检测到备份 {', '.join(backups[-2:])}）"}
        return {"name": label, "status": "ok", "detail": detail}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"name": label, "status": "fail", "detail": f"{path} 根节点不是 JSON 对象"}
    except Exception as exc:
        return {"name": label, "status": "fail", "detail": f"{path} 解析失败: {exc}"}
    if label == "config":
        from .config import _validate_config_schema

        schema_err = _validate_config_schema(data)
        if schema_err:
            return {"name": label, "status": "fail", "detail": f"{path} 结构无效: {schema_err}"}
    if label == "state" and "tasks" in data and not isinstance(data.get("tasks"), dict):
        return {"name": label, "status": "fail", "detail": f"{path} 中 tasks 字段不是对象"}
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return {"name": label, "status": "warn", "detail": f"{path} 权限过宽 ({oct(mode)}，建议 0o600)"}
    if backups:
        return {"name": label, "status": "warn", "detail": f"正常，但存在损坏备份 {', '.join(backups[-2:])}"}
    return {"name": label, "status": "ok", "detail": f"正常 ({path})"}


def run_doctor(*, online: bool = False) -> dict:
    checks: list[dict] = []

    # 1. Python version
    vi = sys.version_info
    py_ver = f"{vi.major}.{vi.minor}.{vi.micro}"
    if vi >= (3, 10):
        checks.append({"name": "python", "status": "ok", "detail": f"Python {py_ver}"})
    else:
        checks.append({"name": "python", "status": "fail", "detail": f"Python {py_ver}（需要 3.10+）"})

    # 2. Dependencies
    missing_req = [m for m in ("telethon", "python_socks") if importlib.util.find_spec(m) is None]
    has_crypto = importlib.util.find_spec("cryptography") is not None
    if missing_req:
        checks.append({"name": "deps", "status": "fail", "detail": f"缺少必需依赖: {', '.join(missing_req)}"})
    elif not has_crypto:
        checks.append({"name": "deps", "status": "warn", "detail": "核心依赖齐全；缺少可选依赖 cryptography（仅 QQ 链接绑定需要）"})
    else:
        checks.append({"name": "deps", "status": "ok", "detail": "telethon / python_socks / cryptography 齐全"})

    # 3. Data & logs dir permissions
    data_dir = get_data_dir()
    if data_dir.is_dir():
        perm_warns: list[str] = []
        mode = data_dir.stat().st_mode & 0o777
        if mode & 0o077:
            perm_warns.append(f"{data_dir} ({oct(mode)}，建议 0o700)")
        logs_dir = data_dir / "logs"
        if logs_dir.is_dir():
            lmode = logs_dir.stat().st_mode & 0o777
            if lmode & 0o077:
                perm_warns.append(f"{logs_dir} ({oct(lmode)}，建议 0o700)")
            for log_name in ("tgq.log", "cron.log"):
                lp = logs_dir / log_name
                if lp.is_file():
                    fpmode = lp.stat().st_mode & 0o777
                    if fpmode & 0o077:
                        perm_warns.append(f"{lp} ({oct(fpmode)}，建议 0o600)")
        if perm_warns:
            checks.append({"name": "data_dir", "status": "warn", "detail": f"权限过宽: {'; '.join(perm_warns)}"})
        else:
            checks.append({"name": "data_dir", "status": "ok", "detail": f"{data_dir} ({oct(mode)})"})
    else:
        checks.append({"name": "data_dir", "status": "warn", "detail": f"{data_dir} 尚未创建"})

    # 4 & 5. config.json / state.json
    checks.append(_check_json_file(data_dir / "config.json", "config"))
    checks.append(_check_json_file(data_dir / "state.json", "state"))

    cfg = load_config(backup_on_error=False, allow_corrupt=True)

    # 6. Telegram & session
    tg = cfg.get("telegram") if isinstance(cfg.get("telegram"), dict) else {}
    has_creds = bool(tg.get("api_id") and str(tg.get("api_hash") or "").strip())
    sess = session_path().with_suffix(".session")
    if not has_creds:
        checks.append({"name": "telegram", "status": "warn", "detail": "未配置 api_id / api_hash（运行 tgq login）"})
    elif not sess.is_file():
        checks.append({"name": "telegram", "status": "warn", "detail": f"已配置凭据，但未找到会话文件 {sess}（运行 tgq login）"})
    else:
        smode = sess.stat().st_mode & 0o777
        if smode & 0o077:
            checks.append({"name": "telegram", "status": "warn", "detail": f"会话文件权限过宽 ({oct(smode)}，建议 0o600)"})
        elif online:
            try:
                logged_in, display = asyncio.run(tg_client.get_login_status(cfg))
                if logged_in:
                    checks.append({"name": "telegram", "status": "ok", "detail": f"在线: {display}"})
                else:
                    checks.append({"name": "telegram", "status": "fail", "detail": f"会话未授权: {display}"})
            except Exception as exc:
                checks.append({"name": "telegram", "status": "fail", "detail": f"在线检查失败: {exc}"})
        else:
            user_info = str(tg.get("user_info") or "未知用户")
            checks.append({"name": "telegram", "status": "ok", "detail": f"会话存在 (0o600，缓存用户: {user_info}；加 --online 可测连网)"})

    # 7. Proxy validation
    proxy_cfg = cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {}
    if proxy_cfg.get("enabled"):
        try:
            tg_client.build_proxy_arg(proxy_cfg)
            checks.append({"name": "proxy", "status": "ok", "detail": f"{proxy_cfg.get('scheme', 'socks5')}://{proxy_cfg.get('host')}:{proxy_cfg.get('port', 1080)}"})
        except Exception as exc:
            checks.append({"name": "proxy", "status": "fail", "detail": f"代理配置无效: {exc}"})

    # 8. Timezone
    cfg_tz = str(cfg.get("timezone") or "Asia/Shanghai")
    sys_tz = scheduler.system_tz_label()
    tz_valid = validate_timezone(cfg_tz)
    if not tz_valid:
        checks.append({"name": "timezone", "status": "fail", "detail": f"无效配置时区: {cfg_tz}"})
    elif cfg_tz != sys_tz:
        same_offset = False
        offset_label = ""
        try:
            now_utc = datetime.now(timezone.utc)
            off_cfg = now_utc.astimezone(ZoneInfo(cfg_tz)).utcoffset()
            off_sys = now_utc.astimezone(ZoneInfo(sys_tz)).utcoffset()
            if off_cfg is not None and off_cfg == off_sys:
                same_offset = True
                total_min = int(off_cfg.total_seconds() // 60)
                sign = "+" if total_min >= 0 else "-"
                hh, mm = divmod(abs(total_min), 60)
                offset_label = f"UTC{sign}{hh:02d}:{mm:02d}"
        except Exception:
            pass
        if same_offset:
            checks.append({"name": "timezone", "status": "ok", "detail": f"{cfg_tz}（与系统 {sys_tz} 同为 {offset_label}）"})
        else:
            checks.append({"name": "timezone", "status": "warn", "detail": f"配置时区 {cfg_tz} 与系统时区 {sys_tz} 不同（cron 按系统时区触发）"})
    else:
        checks.append({"name": "timezone", "status": "ok", "detail": f"{cfg_tz}（与系统一致）"})

    # 9. Tasks
    raw_tasks = cfg.get("tasks")
    if not isinstance(raw_tasks, list):
        checks.append({"name": "tasks", "status": "fail", "detail": "tasks 字段格式无效（应为数组）"})
    else:
        tasks = [t for t in raw_tasks if isinstance(t, dict)]
        enabled_tasks = [t for t in tasks if t.get("enabled", False)]
        task_errors: list[str] = []
        seen_ids: set[str] = set()
        if len(tasks) != len(raw_tasks):
            task_errors.append("存在非对象任务项")
        for idx, t in enumerate(tasks, 1):
            tid = str(t.get("id") or "")
            if not validate_task_id(tid):
                task_errors.append(f"第 {idx} 项任务 ID 无效: {tid!r}")
            elif tid in seen_ids:
                task_errors.append(f"重复任务 ID: {tid}")
            else:
                seen_ids.add(tid)
            if not str(t.get("chat_id") if t.get("chat_id") is not None else "").strip():
                task_errors.append(f"任务 {tid or idx} 缺少目标群 chat_id")
            if not str(t.get("command") or "").strip():
                task_errors.append(f"任务 {tid or idx} 缺少签到命令")
            if not scheduler.validate_cron(str(t.get("cron") or "")):
                task_errors.append(f"任务 {tid or idx} cron 非法")
            for field in ("balance_regex", "success_regex", "duplicate_regex", "failure_regex"):
                pat = str(t.get(field) or "").strip()
                if pat:
                    if len(pat) > runner.MAX_BALANCE_REGEX_LEN:
                        task_errors.append(f"任务 {tid or idx} {field} 过长")
                    else:
                        try:
                            re.compile(pat)
                        except re.error:
                            task_errors.append(f"任务 {tid or idx} {field} 正则无效")
        if task_errors:
            checks.append({"name": "tasks", "status": "fail", "detail": "; ".join(task_errors[:4])})
        elif not tasks:
            checks.append({"name": "tasks", "status": "warn", "detail": "暂无任务（运行 tgq add）"})
        else:
            checks.append({"name": "tasks", "status": "ok", "detail": f"共 {len(tasks)} 个任务（启用 {len(enabled_tasks)} 个）"})

    # 10. Crontab
    try:
        block = scheduler.get_current_block()
        synced = scheduler.is_synced(cfg)
        if synced:
            checks.append({"name": "crontab", "status": "ok", "detail": f"已同步（{len(block)} 条）"})
        else:
            checks.append({"name": "crontab", "status": "warn", "detail": "未同步（运行 tgq cron sync）"})
    except ValueError as exc:
        checks.append({"name": "crontab", "status": "fail", "detail": str(exc)})
    except Exception as exc:
        checks.append({"name": "crontab", "status": "warn", "detail": f"无法读取 crontab: {exc}"})

    # 11. Notify
    notify_cfg = cfg.get("notify") if isinstance(cfg.get("notify"), dict) else {}
    enabled_ch = []
    notify_errors: list[str] = []
    notify_warns: list[str] = []
    tg_saved = notify_cfg.get("tg_saved") if isinstance(notify_cfg.get("tg_saved"), dict) else {}
    qqbot = notify_cfg.get("qqbot") if isinstance(notify_cfg.get("qqbot"), dict) else {}
    webhook = notify_cfg.get("webhook") if isinstance(notify_cfg.get("webhook"), dict) else {}
    if tg_saved.get("enabled"):
        enabled_ch.append("tg_saved")
    if qqbot.get("enabled"):
        enabled_ch.append("qqbot")
        if not str(qqbot.get("app_id") or "").strip() or not str(qqbot.get("app_secret") or "").strip() or not str(qqbot.get("target") or "").strip():
            notify_errors.append("QQ 机器人已启用但缺少 app_id / app_secret / target")
        scene = str(qqbot.get("scene") or "c2c").strip().lower()
        if scene not in notify.QQ_SCENES:
            notify_errors.append(f"QQ 机器人 scene 无效: {scene}")
        raw_token_url = str(qqbot.get("token_url") or "").strip()
        if raw_token_url:
            _, tok_err = notify._resolve_token_url(raw_token_url)
            if tok_err:
                notify_errors.append(f"QQ token_url 无效: {tok_err}")
        raw_server = str(qqbot.get("server") or "").strip()
        if raw_server:
            if not notify.is_valid_qq_api_base(raw_server):
                notify_errors.append("QQ API server 必须是无查询串的 HTTPS URL")
            elif raw_server.rstrip("/") not in (notify.QQ_API_BASE, notify.QQ_SANDBOX_BASE):
                notify_warns.append(f"QQ 使用自定义 API Server ({raw_server})，该服务器将接收机器人 Access Token")
    if webhook.get("enabled"):
        enabled_ch.append("webhook")
        if not notify.is_valid_webhook_url(str(webhook.get("url") or "")):
            notify_errors.append("Webhook URL 无效")
        _, hdr_err = notify.validate_webhook_headers(webhook.get("headers"))
        if hdr_err:
            notify_errors.append(f"Webhook 请求头无效: {hdr_err}")

    if notify_errors:
        checks.append({"name": "notify", "status": "fail", "detail": "; ".join(notify_errors)})
    elif notify_warns:
        checks.append({"name": "notify", "status": "warn", "detail": f"已启用: {', '.join(enabled_ch)}（{'; '.join(notify_warns)}）"})
    elif not enabled_ch:
        checks.append({"name": "notify", "status": "ok", "detail": "未启用推送渠道"})
    else:
        checks.append({"name": "notify", "status": "ok", "detail": f"已启用: {', '.join(enabled_ch)}"})

    overall_ok = all(item["status"] != "fail" for item in checks)
    return {"ok": overall_ok, "version": __version__, "checks": checks}
