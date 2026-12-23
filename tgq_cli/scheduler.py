from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

from .config import ensure_data_dir, file_lock, get_data_dir, get_install_dir, validate_task_id

_ASCII_INT_RE = re.compile(r"[0-9]{1,4}")

BLOCK_START = "# >>> tgq >>>"
BLOCK_END = "# <<< tgq <<<"

_CRON_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_CRON_DOWS = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}
_CRON_FIELDS = (
    (0, 59, None),
    (0, 23, None),
    (1, 31, None),
    (1, 12, _CRON_MONTHS),
    (0, 7, _CRON_DOWS),
)


def _parse_cron_atom(atom: str, lo: int, hi: int, names: dict[str, int] | None) -> int | None:
    if _ASCII_INT_RE.fullmatch(atom):
        val = int(atom)
        return val if lo <= val <= hi else None
    if names is not None:
        return names.get(atom.lower())
    return None


def _valid_cron_field(field: str, lo: int, hi: int, names: dict[str, int] | None) -> bool:
    if not field:
        return False
    for item in field.split(","):
        if not item:
            return False
        if "/" in item:
            parts = item.split("/")
            if len(parts) != 2 or not _ASCII_INT_RE.fullmatch(parts[1]) or int(parts[1]) <= 0:
                return False
            base = parts[0]
        else:
            base = item
        if base == "*":
            continue
        if "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2:
                return False
            start = _parse_cron_atom(bounds[0], lo, hi, names)
            end = _parse_cron_atom(bounds[1], lo, hi, names)
            if start is None or end is None or start > end:
                return False
            continue
        if _parse_cron_atom(base, lo, hi, names) is None:
            return False
    return True


def validate_cron(expr: str) -> bool:
    if not isinstance(expr, str):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in expr):
        return False
    parts = expr.strip().split()
    if len(parts) != 5:
        return False
    return all(_valid_cron_field(part, lo, hi, names) for part, (lo, hi, names) in zip(parts, _CRON_FIELDS))


def normalize_cron(expr: str) -> str:
    if not validate_cron(expr):
        raise ValueError(f"无效的 cron 表达式: {expr!r}")
    return " ".join(expr.strip().split())


def find_tgq_bin() -> str:
    local_bin = (get_install_dir() / "tgq").resolve()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    found = shutil.which("tgq")
    if found:
        return str(Path(found).resolve())
    return str(local_bin)


def build_cron_lines(
    cfg: dict,
    *,
    tgq_bin: str | None = None,
    data_dir: Path | None = None,
) -> list[str]:
    raw_data_dir = Path(data_dir) if data_dir is not None else get_data_dir()
    binary = tgq_bin if tgq_bin is not None else find_tgq_bin()
    if any(ch in str(raw_data_dir) or ch in str(binary) for ch in ("\n", "\r")):
        raise ValueError("TGQ_HOME 或 tgq 路径不能包含换行符")
    target_data_dir = raw_data_dir.expanduser().resolve(strict=False)
    tasks = cfg.get("tasks") if isinstance(cfg, dict) else None
    if not isinstance(tasks, list):
        return []
    lines: list[str] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        if not task.get("enabled", False):
            continue
        task_id = str(task.get("id") or "")
        raw_cron = str(task.get("cron") or "")
        if not validate_task_id(task_id) or not validate_cron(raw_cron):
            continue
        cron = normalize_cron(raw_cron)
        cron_log = target_data_dir / "logs" / "cron.log"
        cmd = (
            f"umask 077; TGQ_HOME={shlex.quote(str(target_data_dir))} "
            f"{shlex.quote(binary)} run --scheduled-id={shlex.quote(task_id)} "
            f">> {shlex.quote(str(cron_log))} 2>&1"
        ).replace("%", r"\%")
        lines.append(f"{cron} {cmd}")
    return lines


def merge_crontab(existing: str, block_lines: list[str]) -> str:
    kept: list[str] = []
    in_block = False
    for line in (existing or "").splitlines():
        stripped = line.strip()
        if stripped == BLOCK_START:
            if in_block:
                raise ValueError("crontab 中存在嵌套或未闭合的 tgq 标记块")
            in_block = True
            continue
        if stripped == BLOCK_END:
            if not in_block:
                raise ValueError("crontab 中存在多余的 tgq 结束标记")
            in_block = False
            continue
        if in_block:
            continue
        kept.append(line)
    if in_block:
        raise ValueError("crontab 中的 tgq 标记块缺少结束标记 (# <<< tgq <<<)")
    if block_lines:
        kept.append(BLOCK_START)
        kept.extend(str(line) for line in block_lines)
        kept.append(BLOCK_END)
    text = "\n".join(kept).rstrip("\n")
    return f"{text}\n" if text else ""


def _c_locale_env() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def read_crontab() -> str:
    try:
        proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, env=_c_locale_env())
    except FileNotFoundError as exc:
        raise RuntimeError("未找到 crontab 命令，请先安装 cron / cronie") from exc
    except OSError as exc:
        raise RuntimeError(f"无法执行 crontab: {exc}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        lower = stderr.lower()
        if "no crontab for" in lower or ("can't open" in lower and "no such file" in lower):
            return ""
        raise RuntimeError(f"crontab -l 失败: {stderr or proc.returncode}")
    return proc.stdout or ""


def write_crontab(text: str) -> None:
    try:
        proc = subprocess.run(["crontab", "-"], input=text, text=True, capture_output=True, env=_c_locale_env())
    except FileNotFoundError as exc:
        raise RuntimeError("未找到 crontab 命令，请先安装 cron / cronie") from exc
    except OSError as exc:
        raise RuntimeError(f"无法执行 crontab: {exc}") from exc
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"写入 crontab 失败: {stderr or proc.returncode}")


def sync_crontab(cfg: dict) -> list[str]:
    ensure_data_dir()
    with file_lock("cron.lock"):
        lines = build_cron_lines(cfg)
        existing = read_crontab()
        write_crontab(merge_crontab(existing, lines))
        return lines


def remove_crontab() -> None:
    ensure_data_dir()
    with file_lock("cron.lock"):
        existing = read_crontab()
        write_crontab(merge_crontab(existing, []))


def get_current_block() -> list[str]:
    text = read_crontab()
    block: list[str] = []
    in_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == BLOCK_START:
            if in_block:
                raise ValueError("crontab 中存在嵌套或未闭合的 tgq 标记块")
            in_block = True
            continue
        if stripped == BLOCK_END:
            if not in_block:
                raise ValueError("crontab 中存在多余的 tgq 结束标记")
            in_block = False
            continue
        if in_block:
            block.append(line)
    if in_block:
        raise ValueError("crontab 中的 tgq 标记块缺少结束标记 (# <<< tgq <<<)")
    return block


def is_synced(cfg: dict) -> bool:
    try:
        return get_current_block() == build_cron_lines(cfg)
    except (RuntimeError, ValueError):
        return False


def default_cron_for_system() -> str:
    sys_tz = system_tz_label().upper()
    return "5 0 * * *" if sys_tz in ("UTC", "ETC/UTC", "GMT") else "5 8 * * *"


def system_tz_label() -> str:
    env_tz = os.environ.get("TZ", "").strip()
    if env_tz:
        return env_tz
    try:
        tzfile = Path("/etc/timezone")
        if tzfile.is_file():
            label = tzfile.read_text(encoding="utf-8", errors="ignore").strip()
            if label:
                return label
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            label = target.split(marker, 1)[1].strip("/")
            if label:
                return label
    except OSError:
        pass
    try:
        return time.tzname[0] or "UTC"
    except Exception:
        return "UTC"
