from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import __version__, notify, scheduler, tg_client
from .config import get_data_dir, load_config, session_path


def _check_json_file(path, label: str) -> dict:
    bak = path.with_name(path.name + ".bak")
    if not path.exists():
        detail = f"{path} 尚未创建"
        if bak.exists():
            return {"name": label, "status": "warn", "detail": f"{detail}（检测到备份 {bak.name}）"}
        return {"name": label, "status": "ok", "detail": detail}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"name": label, "status": "fail", "detail": f"{path} 根节点不是 JSON 对象"}
    except Exception as exc:
        return {"name": label, "status": "fail", "detail": f"{path} 解析失败: {exc}"}
    if bak.exists():
        return {"name": label, "status": "warn", "detail": f"正常，但存在损坏备份 {bak.name}"}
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

    # 3. Data dir permissions
    data_dir = get_data_dir()
    if data_dir.is_dir():
        mode = data_dir.stat().st_mode & 0o777
        if mode & 0o077:
            checks.append({"name": "data_dir", "status": "warn", "detail": f"{data_dir} 权限过宽 ({oct(mode)}，建议 0o700)"})
        else:
            checks.append({"name": "data_dir", "status": "ok", "detail": f"{data_dir} ({oct(mode)})"})
    else:
        checks.append({"name": "data_dir", "status": "warn", "detail": f"{data_dir} 尚未创建"})

    # 4 & 5. config.json / state.json
    checks.append(_check_json_file(data_dir / "config.json", "config"))
    checks.append(_check_json_file(data_dir / "state.json", "state"))

    cfg = load_config(backup_on_error=False)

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
    tz_valid = cfg_tz in ("UTC", "Asia/Shanghai")
    try:
        ZoneInfo(cfg_tz)
        tz_valid = True
    except Exception:
        pass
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
    tasks = cfg.get("tasks") if isinstance(cfg.get("tasks"), list) else []
    enabled_tasks = [t for t in tasks if isinstance(t, dict) and t.get("enabled", True)]
    bad_crons = [str(t.get("id") or "?") for t in tasks if isinstance(t, dict) and not scheduler.validate_cron(str(t.get("cron") or ""))]
    if bad_crons:
        checks.append({"name": "tasks", "status": "fail", "detail": f"存在非法 cron 的任务: {', '.join(bad_crons)}"})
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
    webhook = notify_cfg.get("webhook") if isinstance(notify_cfg.get("webhook"), dict) else {}
    if isinstance(notify_cfg.get("tg_saved"), dict) and notify_cfg["tg_saved"].get("enabled"):
        enabled_ch.append("tg_saved")
    if isinstance(notify_cfg.get("qqbot"), dict) and notify_cfg["qqbot"].get("enabled"):
        enabled_ch.append("qqbot")
    if webhook.get("enabled"):
        enabled_ch.append("webhook")
    if webhook.get("enabled") and not notify.is_valid_webhook_url(str(webhook.get("url") or "")):
        checks.append({"name": "notify", "status": "fail", "detail": "Webhook URL 无效"})
    elif not enabled_ch:
        checks.append({"name": "notify", "status": "ok", "detail": "未启用推送渠道"})
    else:
        checks.append({"name": "notify", "status": "ok", "detail": f"已启用: {', '.join(enabled_ch)}"})

    overall_ok = all(item["status"] != "fail" for item in checks)
    return {"ok": overall_ok, "version": __version__, "checks": checks}
