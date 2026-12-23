from __future__ import annotations

import copy
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

REDACTED = "***REDACTED***"
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,31}")
RESERVED_TASK_IDS = frozenset({"all"})
INSTALL_MARKER_NAME = ".tgq-installed"


class ConfigError(RuntimeError):
    """Raised when config.json exists but cannot be read or parsed."""


class StateError(RuntimeError):
    """Raised when state.json exists but cannot be read or parsed."""


@contextmanager
def file_lock(name: str, *, blocking: bool = True):
    if fcntl is None:
        yield True
        return
    data_dir = ensure_data_dir()
    lock_path = data_dir / name
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flags)
            acquired = True
        except BlockingIOError:
            if blocking:
                raise
            acquired = False
        yield acquired
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@asynccontextmanager
async def async_file_lock(name: str):
    if fcntl is None:
        yield True
        return
    import asyncio

    data_dir = ensure_data_dir()
    lock_path = data_dir / name
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        acquired = True
        yield True
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def get_data_dir() -> Path:
    raw = os.environ.get("TGQ_HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config" / "tgq"


def get_install_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def read_install_meta(install_dir: Path | None = None) -> dict[str, str]:
    root = install_dir or get_install_dir()
    marker = root / INSTALL_MARKER_NAME
    meta: dict[str, str] = {}
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return meta
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        meta[key.strip()] = value.strip()
    return meta


def find_bin_dir(install_dir: Path | None = None) -> Path | None:
    root = install_dir or get_install_dir()
    meta = read_install_meta(root)
    raw_meta_bin = meta.get("BIN_DIR", "").strip()
    if raw_meta_bin:
        return Path(raw_meta_bin)
    target = (root / "tgq").resolve()
    for candidate in (Path("/usr/local/bin/tgq"), Path.home() / ".local" / "bin" / "tgq"):
        try:
            if candidate.is_symlink() and candidate.resolve() == target:
                return candidate.parent
        except OSError:
            continue
    return None


def build_install_command(
    mode: str,
    *,
    install_dir: Path | None = None,
    bin_dir: Path | None = None,
    yes: bool = False,
) -> list[str]:
    root = install_dir or get_install_dir()
    install_sh = root / "install.sh"
    if not install_sh.exists():
        raise FileNotFoundError(f"未找到安装脚本: {install_sh}")
    flag = "--update" if mode == "update" else "--uninstall"
    command = ["bash", str(install_sh), flag, "--dir", str(root)]
    resolved_bin = bin_dir if bin_dir is not None else find_bin_dir(root)
    if resolved_bin is not None:
        command.extend(["--bin", str(resolved_bin)])
    if yes:
        command.append("--yes")
    return command


def parse_chat_id(raw: object) -> int | str:
    text = str(raw or "").strip()
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    return text


def validate_timezone(tz_name: str) -> bool:
    name = str(tz_name or "").strip()
    if not name:
        return False
    try:
        ZoneInfo(name)
        return True
    except Exception:
        return name in ("UTC", "Asia/Shanghai")


def ensure_data_dir() -> Path:
    data_dir = get_data_dir()
    logs_dir = data_dir / "logs"
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for path in (data_dir, logs_dir):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return data_dir


def get_tz(tz_name: str) -> tzinfo:
    name = tz_name if isinstance(tz_name, str) else ""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        return timezone.utc


def today_str(tz_name: str, now: datetime | None = None) -> str:
    tz = get_tz(tz_name)
    if now is None:
        return datetime.now(tz).strftime("%Y-%m-%d")
    if now.tzinfo is None:
        return now.replace(tzinfo=tz).strftime("%Y-%m-%d")
    return now.astimezone(tz).strftime("%Y-%m-%d")


def default_config() -> dict:
    return {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "telegram": {
            "api_id": None,
            "api_hash": "",
            "phone": "",
            "user_info": "",
        },
        "proxy": {
            "enabled": False,
            "scheme": "socks5",  # socks5 | http
            "host": "127.0.0.1",
            "port": 1080,
            "username": "",
            "password": "",
        },
        "notify": {
            "tg_saved": {"enabled": False},
            "qqbot": {
                "enabled": False,
                "app_id": "",
                "app_secret": "",
                "scene": "c2c",  # c2c | group | channel | dms
                "target": "",
                "sandbox": False,
                "markdown": True,
                "sanitize_urls": True,
                "token_url": "",
                "server": "",
            },
            "webhook": {
                "enabled": False,
                "url": "",
                "headers": {},
            },
        },
        "tasks": [],
    }


def atomic_write_json(path: Path, data: dict, mode: int = 0o600) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _config_path() -> Path:
    return get_data_dir() / "config.json"


def _state_path() -> Path:
    return get_data_dir() / "state.json"


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    if not isinstance(override, dict):
        return result
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _backup_corrupt_file(path: Path) -> Path | None:
    try:
        if path.is_file() and path.stat().st_size > 0:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            bak = path.with_name(f"{path.name}.bak.{stamp}")
            counter = 1
            while bak.exists():
                bak = path.with_name(f"{path.name}.bak.{stamp}.{counter}")
                counter += 1
            shutil.copy2(path, bak)
            try:
                os.chmod(bak, 0o600)
            except OSError:
                pass
            print(f"[警告] {path} 解析失败，已备份至 {bak}", file=sys.stderr)
            return bak
    except OSError:
        pass
    return None


def _validate_config_schema(loaded: dict) -> str:
    for key in ("telegram", "proxy", "notify"):
        if key in loaded and not isinstance(loaded[key], dict):
            return f"{key} 字段必须是 JSON 对象"
    if "tasks" in loaded and not isinstance(loaded["tasks"], list):
        return "tasks 字段必须是 JSON 数组"
    notify_val = loaded.get("notify")
    if isinstance(notify_val, dict):
        for ch in ("tg_saved", "qqbot", "webhook"):
            if ch in notify_val and not isinstance(notify_val[ch], dict):
                return f"notify.{ch} 字段必须是 JSON 对象"
    return ""


def _sanitize_corrupt_sections(loaded: dict) -> dict:
    cleaned = dict(loaded)
    for key in ("telegram", "proxy", "notify"):
        if key in cleaned and not isinstance(cleaned[key], dict):
            cleaned.pop(key, None)
    if "tasks" in cleaned and not isinstance(cleaned["tasks"], list):
        cleaned.pop("tasks", None)
    if isinstance(cleaned.get("notify"), dict):
        notify_copy = dict(cleaned["notify"])
        for ch in ("tg_saved", "qqbot", "webhook"):
            if ch in notify_copy and not isinstance(notify_copy[ch], dict):
                notify_copy.pop(ch, None)
        cleaned["notify"] = notify_copy
    return cleaned


def load_config(*, backup_on_error: bool = True, allow_corrupt: bool = False) -> dict:
    cfg = default_config()
    path = _config_path()
    try:
        with path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
    except FileNotFoundError:
        return cfg
    except OSError as exc:
        if allow_corrupt:
            return cfg
        raise ConfigError(f"无法读取配置文件 {path}: {exc}") from exc
    except ValueError as exc:
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            return cfg
        hint = f"（已备份至 {bak}）" if bak else ""
        raise ConfigError(f"配置文件损坏 {path}: {exc}{hint}") from exc
    if not isinstance(loaded, dict):
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            return cfg
        hint = f"（已备份至 {bak}）" if bak else ""
        raise ConfigError(f"配置文件格式无效（根节点不是 JSON 对象）: {path}{hint}")
    schema_err = _validate_config_schema(loaded)
    if schema_err:
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            return _deep_merge(cfg, _sanitize_corrupt_sections(loaded))
        hint = f"（已备份至 {bak}）" if bak else ""
        raise ConfigError(f"配置文件结构无效（{schema_err}）: {path}{hint}")
    return _deep_merge(cfg, loaded)


def save_config(cfg: dict) -> None:
    ensure_data_dir()
    atomic_write_json(_config_path(), cfg)


def update_config(mutator) -> tuple[dict, object]:
    """Read-modify-write config.json under config.lock."""
    ensure_data_dir()
    with file_lock("config.lock"):
        cfg = load_config()
        result = mutator(cfg)
        save_config(cfg)
        return cfg, result


def load_state(*, backup_on_error: bool = True, allow_corrupt: bool = False) -> dict:
    path = _state_path()
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"tasks": {}}
    except OSError as exc:
        if allow_corrupt:
            return {"tasks": {}}
        raise StateError(f"无法读取状态文件 {path}: {exc}") from exc
    except ValueError as exc:
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            return {"tasks": {}}
        hint = f"（已备份至 {bak}）" if bak else ""
        raise StateError(f"状态文件损坏 {path}: {exc}{hint}") from exc
    if not isinstance(data, dict):
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            return {"tasks": {}}
        hint = f"（已备份至 {bak}）" if bak else ""
        raise StateError(f"状态文件格式无效（根节点不是 JSON 对象）: {path}{hint}")
    tasks = data.get("tasks")
    if tasks is None:
        data["tasks"] = {}
    elif not isinstance(tasks, dict):
        bak = _backup_corrupt_file(path) if backup_on_error else None
        if allow_corrupt:
            data["tasks"] = {}
        else:
            hint = f"（已备份至 {bak}）" if bak else ""
            raise StateError(f"状态文件 tasks 字段无效: {path}{hint}")
    return data


def save_state(state: dict) -> None:
    ensure_data_dir()
    atomic_write_json(_state_path(), state)


def remove_task_state(task_id: str) -> bool:
    if not task_id:
        return False
    ensure_data_dir()
    with file_lock("state.lock"):
        state = load_state(allow_corrupt=True)
        tasks_state = state.get("tasks")
        if isinstance(tasks_state, dict) and task_id in tasks_state:
            tasks_state.pop(task_id, None)
            save_state(state)
            return True
    return False


def remove_task_by_key(key: str) -> tuple[dict, dict | None]:
    removed: dict | None = None

    def _mutate(cfg: dict) -> dict | None:
        nonlocal removed
        task = find_task(cfg, key)
        if not task:
            return None
        removed = task
        cfg["tasks"] = [item for item in (cfg.get("tasks") or []) if item is not task]
        return task

    cfg, task = update_config(_mutate)
    if isinstance(task, dict):
        try:
            remove_task_state(str(task.get("id") or ""))
        except OSError:
            pass
    return cfg, removed


def apply_qq_binding(cfg: dict, result: dict) -> dict:
    qq = cfg.setdefault("notify", {}).setdefault("qqbot", {})
    old_app_id = str(qq.get("app_id") or "")
    new_app_id = str(result.get("app_id") or "").strip()
    new_secret = str(result.get("app_secret") or "").strip()
    if new_app_id:
        qq["app_id"] = new_app_id
    if new_secret:
        qq["app_secret"] = new_secret
    user_openid = str(result.get("user_openid") or "").strip()
    scene = str(qq.get("scene") or "c2c")
    if old_app_id and new_app_id and old_app_id != new_app_id and scene == "c2c":
        qq["target"] = ""
    if user_openid and scene == "c2c":
        qq["target"] = user_openid
    qq["enabled"] = True
    return {
        "app_id": str(qq.get("app_id") or ""),
        "has_secret": bool(new_secret),
        "user_openid": user_openid,
        "scene": scene,
        "target": str(qq.get("target") or ""),
    }


def redact_config(cfg: dict) -> dict:
    out = copy.deepcopy(cfg)

    def redact_field(container: object, key: str) -> None:
        if not isinstance(container, dict):
            return
        value = container.get(key)
        if value not in (None, ""):
            container[key] = REDACTED

    redact_field(out.get("telegram"), "api_hash")
    redact_field(out.get("telegram"), "phone")
    redact_field(out.get("proxy"), "password")
    notify_cfg = out.get("notify")
    if isinstance(notify_cfg, dict):
        redact_field(notify_cfg.get("qqbot"), "app_secret")
        webhook = notify_cfg.get("webhook")
        if isinstance(webhook, dict):
            if webhook.get("url") not in (None, ""):
                webhook["url"] = REDACTED
            headers = webhook.get("headers")
            if isinstance(headers, dict):
                webhook["headers"] = {
                    key: (value if value in (None, "") else REDACTED)
                    for key, value in headers.items()
                }
            elif headers not in (None, ""):
                webhook["headers"] = REDACTED
    return out


def validate_task_id(task_id: str) -> bool:
    return (
        isinstance(task_id, str)
        and bool(_TASK_ID_RE.fullmatch(task_id))
        and task_id.lower() not in RESERVED_TASK_IDS
    )


def generate_task_id(existing_ids: set[str], prefix: str = "t") -> str:
    existing = existing_ids or set()
    for _ in range(1000):
        candidate = f"{prefix}{secrets.token_hex(3)}"
        if candidate not in existing:
            return candidate
    index = 0
    while True:
        candidate = f"{prefix}{index:06x}"
        if candidate not in existing:
            return candidate
        index += 1


def _as_int(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _as_optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(text)
    except (TypeError, ValueError):
        return None
    return num if num == num and num not in (float("inf"), float("-inf")) else None


def make_task(
    task_id: str | None = None,
    name: str = "",
    chat_id: int | str = "",
    chat_title: str = "",
    command: str = "/checkin",
    cron: str = "5 8 * * *",
    delay_min: int = 0,
    delay_max: int = 1800,
    wait_reply: int = 15,
    reply_from: str = "",
    retries: int = 1,
    retry_delay: int = 120,
    enabled: bool = True,
    notify_on: str = "all",
    balance_threshold: float | None = None,
    balance_regex: str = "",
    balance_alert_mode: str = "first",
    success_regex: str = "",
    duplicate_regex: str = "",
    failure_regex: str = "",
    unknown_as_ok: bool = True,
    **kwargs: object,
) -> dict:
    if task_id is None:
        task_id = kwargs.pop("id", None)  # type: ignore[assignment]
    if task_id is None:
        task_id = generate_task_id(set())
    task_id = str(task_id)
    if isinstance(chat_id, str):
        stripped = chat_id.strip()
        if re.fullmatch(r"-?\d+", stripped):
            chat_id = int(stripped)
        else:
            chat_id = stripped
    notify = str(notify_on or "all").strip().lower()
    if notify not in ("all", "fail", "none"):
        notify = "all"
    alert_mode = str(balance_alert_mode or "first").strip().lower()
    if alert_mode not in ("first", "daily", "always"):
        alert_mode = "first"
    dmin = max(0, _as_int(delay_min, 0))
    dmax = max(dmin, _as_int(delay_max, 1800))
    return {
        "id": task_id,
        "name": str(name),
        "chat_id": chat_id,
        "chat_title": str(chat_title),
        "command": str(command),
        "cron": str(cron).strip() or "5 8 * * *",
        "delay_min": dmin,
        "delay_max": dmax,
        "wait_reply": max(0, _as_int(wait_reply, 15)),
        "reply_from": str(reply_from or ""),
        "retries": max(0, _as_int(retries, 1)),
        "retry_delay": max(1, _as_int(retry_delay, 120)),
        "enabled": bool(enabled),
        "notify_on": notify,
        "balance_threshold": _as_optional_float(balance_threshold),
        "balance_regex": str(balance_regex or "").strip(),
        "balance_alert_mode": alert_mode,
        "success_regex": str(success_regex or "").strip(),
        "duplicate_regex": str(duplicate_regex or "").strip(),
        "failure_regex": str(failure_regex or "").strip(),
        "unknown_as_ok": bool(unknown_as_ok),
    }


def find_task_by_id(cfg: dict, task_id: str) -> dict | None:
    tasks = cfg.get("tasks") if isinstance(cfg, dict) else None
    if not isinstance(tasks, list):
        return None
    target = str(task_id).strip() if task_id is not None else ""
    if not target:
        return None
    for task in tasks:
        if isinstance(task, dict) and str(task.get("id", "")) == target:
            return task
    return None


def find_task(cfg: dict, key: str) -> dict | None:
    tasks = cfg.get("tasks") if isinstance(cfg, dict) else None
    if not isinstance(tasks, list):
        return None
    key_str = str(key).strip() if key is not None else ""
    if not key_str:
        return None
    for task in tasks:
        if isinstance(task, dict) and str(task.get("id", "")) == key_str:
            return task
    if key_str.isdigit():
        index = int(key_str)
        if 1 <= index <= len(tasks):
            task = tasks[index - 1]
            if isinstance(task, dict):
                return task
    for task in tasks:
        if isinstance(task, dict) and str(task.get("name", "")) == key_str:
            return task
    return None


def append_log(line: str, max_bytes: int = 2 * 1024 * 1024) -> None:
    data_dir = ensure_data_dir()
    log_path = data_dir / "logs" / "tgq.log"
    payload = (str(line).rstrip("\n") + "\n").encode("utf-8")
    try:
        with file_lock("log.lock"):
            if log_path.exists():
                size = log_path.stat().st_size
                if size > 0 and max_bytes > 0 and size + len(payload) > max_bytes:
                    os.replace(log_path, log_path.with_name("tgq.log.1"))
            fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
    except OSError:
        pass


def harden_and_rotate_cron_log(max_bytes: int = 2 * 1024 * 1024) -> None:
    data_dir = ensure_data_dir()
    cron_log = data_dir / "logs" / "cron.log"
    try:
        with file_lock("log.lock"):
            if not cron_log.is_file():
                return
            try:
                os.chmod(cron_log, 0o600)
            except OSError:
                pass
            if max_bytes > 0 and cron_log.stat().st_size > max_bytes:
                rotated = cron_log.with_name("cron.log.1")
                shutil.copy2(cron_log, rotated)
                try:
                    os.chmod(rotated, 0o600)
                except OSError:
                    pass
                with cron_log.open("r+b") as fh:
                    fh.truncate(0)
    except OSError:
        pass


def read_log_tail(lines: int = 50) -> str:
    if lines <= 0:
        return ""
    path = get_data_dir() / "logs" / "tgq.log"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    tail = text.splitlines()[-lines:]
    return "\n".join(tail)


def session_path() -> Path:
    return get_data_dir() / "tgq"


def harden_session_file() -> None:
    data_dir = get_data_dir()
    for name in ("tgq.session", "tgq.session-journal", "tgq.session-wal", "tgq.session-shm"):
        path = data_dir / name
        try:
            if path.is_file():
                os.chmod(path, 0o600)
        except OSError:
            pass
