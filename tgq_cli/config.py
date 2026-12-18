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
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")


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


def find_bin_dir(install_dir: Path | None = None) -> Path | None:
    target = ((install_dir or get_install_dir()) / "tgq").resolve()
    for candidate in (Path("/usr/local/bin/tgq"), Path.home() / ".local" / "bin" / "tgq"):
        try:
            if candidate.is_symlink() and candidate.resolve() == target:
                return candidate.parent
        except OSError:
            continue
    return None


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


def load_config(*, backup_on_error: bool = True) -> dict:
    cfg = default_config()
    path = _config_path()
    try:
        with path.open("r", encoding="utf-8") as fh:
            loaded = json.load(fh)
    except OSError:
        return cfg
    except ValueError:
        if backup_on_error:
            _backup_corrupt_file(path)
        return cfg
    if not isinstance(loaded, dict):
        if backup_on_error:
            _backup_corrupt_file(path)
        return cfg
    return _deep_merge(cfg, loaded)


def _backup_corrupt_file(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size > 0:
            bak = path.with_name(path.name + ".bak")
            shutil.copy2(path, bak)
            try:
                os.chmod(bak, 0o600)
            except OSError:
                pass
            print(f"[警告] {path} 解析失败，已备份至 {bak} 并回退默认值", file=sys.stderr)
    except OSError:
        pass


def save_config(cfg: dict) -> None:
    ensure_data_dir()
    atomic_write_json(_config_path(), cfg)


def load_state() -> dict:
    path = _state_path()
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError:
        return {"tasks": {}}
    except ValueError:
        _backup_corrupt_file(path)
        return {"tasks": {}}
    if not isinstance(data, dict):
        _backup_corrupt_file(path)
        return {"tasks": {}}
        return {"tasks": {}}
    if not isinstance(data.get("tasks"), dict):
        data["tasks"] = {}
    return data


def save_state(state: dict) -> None:
    ensure_data_dir()
    atomic_write_json(_state_path(), state)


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
    return out


def validate_task_id(task_id: str) -> bool:
    return isinstance(task_id, str) and bool(_TASK_ID_RE.fullmatch(task_id))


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
    return {
        "id": task_id,
        "name": str(name),
        "chat_id": chat_id,
        "chat_title": str(chat_title),
        "command": str(command),
        "cron": str(cron).strip() or "5 8 * * *",
        "delay_min": max(0, _as_int(delay_min, 0)),
        "delay_max": max(0, _as_int(delay_max, 1800)),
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
