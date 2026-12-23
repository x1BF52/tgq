#!/usr/bin/env bash
set -euo pipefail

REPO="${TGQ_REPO:-x1BF52/tgq}"
BRANCH="${TGQ_BRANCH:-main}"
GH_PROXY="${TGQ_GH_PROXY:-}"
PIP_INDEX="${TGQ_PIP_INDEX:-}"

REPO_EXPLICIT=0
BRANCH_EXPLICIT=0
[[ -n "${TGQ_REPO:-}" ]] && REPO_EXPLICIT=1
[[ -n "${TGQ_BRANCH:-}" ]] && BRANCH_EXPLICIT=1

if [[ "$(id -u)" -eq 0 ]]; then
  INSTALL_DIR="/opt/tgq"
  BIN_DIR="/usr/local/bin"
else
  INSTALL_DIR="$HOME/.local/share/tgq"
  BIN_DIR="$HOME/.local/bin"
fi

MODE="install"
LOCAL=0
ASSUME_YES=0
DIR_EXPLICIT=0
BIN_EXPLICIT=0
TMP_DIR=""
SRC_DIR=""
MARKER_FILE=".tgq-installed"

cleanup() {
  if [[ -n "$TMP_DIR" && -d "$TMP_DIR" ]]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

info() { printf '[信息] %s\n' "$*"; }
ok() { printf '\033[32m[成功] %s\033[0m\n' "$*"; }
warn() { printf '\033[33m[提示] %s\033[0m\n' "$*"; }
err() { printf '\033[31m[错误] %s\033[0m\n' "$*" >&2; }

usage() {
  cat <<'EOF'
tgq 安装 / 更新 / 卸载脚本

用法:
  bash install.sh [选项]

选项:
  --dir <path>        指定安装目录（默认 root: /opt/tgq，非 root: ~/.local/share/tgq）
  --bin <path>        指定命令软链接目录（默认 root: /usr/local/bin，非 root: ~/.local/bin）
  --repo <owner/repo> GitHub 仓库（默认 x1BF52/tgq，也可用 TGQ_REPO）
  --branch <name>     GitHub 分支或标签（默认 main，也可用 TGQ_BRANCH）
  --gh-proxy <url>    GitHub 下载代理前缀（仅 HTTPS，也可用 TGQ_GH_PROXY）
  --pip-index <url>   pip 镜像源（也可用 TGQ_PIP_INDEX）
  --local             从当前脚本所在目录复制文件，不联网下载源码
  --update            更新已安装的 tgq（保留 data 目录，失败自动回滚）
  --uninstall         卸载 tgq
  --yes, -y           非交互自动确认
  -h, --help          显示帮助
EOF
}

normalize_path() {
  local p="${1:-}"
  if [[ -z "$p" ]]; then
    err "路径不能为空"
    return 1
  fi
  if [[ "$p" == *$'\n'* || "$p" == *$'\r'* ]]; then
    err "路径不能包含换行符"
    return 1
  fi
  case "$p" in
    "~") p="$HOME" ;;
    "~/"*) p="$HOME/${p#~/}" ;;
    /*) ;;
    *) p="$PWD/$p" ;;
  esac
  if [[ -d "$p" ]]; then
    (cd -P "$p" && pwd)
    return 0
  fi
  # 词法折叠 . 与 ..，避免不存在父路径绕过安全目录检查
  local -a parts=() stack=()
  local IFS='/' seg=""
  read -r -a parts <<< "$p"
  for seg in "${parts[@]}"; do
    if [[ -z "$seg" || "$seg" == "." ]]; then
      continue
    elif [[ "$seg" == ".." ]]; then
      if [[ ${#stack[@]} -gt 0 ]]; then
        unset 'stack[${#stack[@]}-1]'
        stack=("${stack[@]+"${stack[@]}"}")
      fi
    else
      stack+=("$seg")
    fi
  done
  local joined=""
  if [[ ${#stack[@]} -eq 0 ]]; then
    joined="/"
  else
    for seg in "${stack[@]}"; do
      joined+="/$seg"
    done
  fi
  # 如果折叠后的父目录真实存在，继续解析父目录符号链接
  local dir base
  dir="$(dirname "$joined")"
  base="$(basename "$joined")"
  if [[ "$joined" != "/" && -d "$dir" ]]; then
    dir="$(cd -P "$dir" && pwd)"
    if [[ "$dir" == "/" ]]; then
      printf '/%s\n' "$base"
    else
      printf '%s/%s\n' "$dir" "$base"
    fi
    return 0
  fi
  printf '%s\n' "$joined"
}

is_unsafe_dir() {
  local d="${1:-}"
  local norm_home=""
  norm_home="$(normalize_path "${HOME:-/nonexistent}" 2>/dev/null || printf '%s' "${HOME:-}")"
  case "$d" in
    ""|"/"|"/opt"|"/usr"|"/usr/local"|"/etc"|"/var"|"/tmp"|"/root"|"/home"|"/bin"|"/sbin")
      return 0
      ;;
  esac
  if [[ -n "$norm_home" && "$d" == "$norm_home" ]]; then
    return 0
  fi
  return 1
}

has_install_marker() {
  local dir="$1"
  [[ -f "$dir/$MARKER_FILE" ]] && grep -qx 'MANAGED_BY=tgq' "$dir/$MARKER_FILE" 2>/dev/null
}

is_legacy_managed_dir() {
  local dir="$1"
  [[ ! -e "$dir/.git" && -f "$dir/tgq" && -f "$dir/tgq_cli/__init__.py" && ( -d "$dir/venv" || -d "$dir/.venv" ) ]]
}

load_install_meta() {
  local dir="$1"
  local mf="$dir/$MARKER_FILE"
  [[ -f "$mf" ]] || return 0
  local k v
  while IFS='=' read -r k v; do
    case "$k" in
      BIN_DIR)
        if [[ "$BIN_EXPLICIT" -eq 0 && -n "$v" ]]; then
          BIN_DIR="$v"
        fi
        ;;
      REPO)
        if [[ "$REPO_EXPLICIT" -eq 0 && -n "$v" ]]; then
          REPO="$v"
        fi
        ;;
      BRANCH)
        if [[ "$BRANCH_EXPLICIT" -eq 0 && -n "$v" ]]; then
          BRANCH="$v"
        fi
        ;;
    esac
  done < "$mf"
}

write_install_meta() {
  local dir="$1"
  local tmp_m="$dir/.${MARKER_FILE}.tmp.$$"
  printf 'MANAGED_BY=tgq\nINSTALL_DIR=%s\nBIN_DIR=%s\nREPO=%s\nBRANCH=%s\n' \
    "$dir" "$BIN_DIR" "$REPO" "$BRANCH" > "$tmp_m"
  chmod 644 "$tmp_m" 2>/dev/null || true
  mv -f "$tmp_m" "$dir/$MARKER_FILE"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir)
      INSTALL_DIR="${2:?--dir 需要路径}"
      DIR_EXPLICIT=1
      shift 2
      ;;
    --dir=*)
      INSTALL_DIR="${1#*=}"
      DIR_EXPLICIT=1
      shift
      ;;
    --bin)
      BIN_DIR="${2:?--bin 需要路径}"
      BIN_EXPLICIT=1
      shift 2
      ;;
    --bin=*)
      BIN_DIR="${1#*=}"
      BIN_EXPLICIT=1
      shift
      ;;
    --repo)
      REPO="${2:?--repo 需要 owner/repo}"
      REPO_EXPLICIT=1
      shift 2
      ;;
    --repo=*)
      REPO="${1#*=}"
      REPO_EXPLICIT=1
      shift
      ;;
    --branch)
      BRANCH="${2:?--branch 需要分支或标签名}"
      BRANCH_EXPLICIT=1
      shift 2
      ;;
    --branch=*)
      BRANCH="${1#*=}"
      BRANCH_EXPLICIT=1
      shift
      ;;
    --gh-proxy)
      GH_PROXY="${2:?--gh-proxy 需要 URL}"
      shift 2
      ;;
    --gh-proxy=*)
      GH_PROXY="${1#*=}"
      shift
      ;;
    --pip-index)
      PIP_INDEX="${2:?--pip-index 需要 URL}"
      shift 2
      ;;
    --pip-index=*)
      PIP_INDEX="${1#*=}"
      shift
      ;;
    --local)
      LOCAL=1
      shift
      ;;
    --update)
      MODE="update"
      shift
      ;;
    --uninstall)
      MODE="uninstall"
      shift
      ;;
    --yes|-y)
      ASSUME_YES=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      err "未知参数: $1"
      usage
      exit 1
      ;;
  esac
done

if [[ ("$MODE" == "update" || "$MODE" == "uninstall") && "$DIR_EXPLICIT" -eq 0 ]]; then
  _self="${BASH_SOURCE[0]:-}"
  if [[ -n "$_self" && -f "$_self" ]]; then
    _self_dir="$(cd -P "$(dirname "$_self")" && pwd)"
    if [[ -f "$_self_dir/tgq" && -d "$_self_dir/tgq_cli" ]]; then
      INSTALL_DIR="$_self_dir"
    fi
  fi
fi

INSTALL_DIR="$(normalize_path "$INSTALL_DIR")"
if [[ "$MODE" == "update" || "$MODE" == "uninstall" ]]; then
  load_install_meta "$INSTALL_DIR"
fi
BIN_DIR="$(normalize_path "$BIN_DIR")"

if [[ ("$MODE" == "update" || "$MODE" == "uninstall") && "$BIN_EXPLICIT" -eq 0 ]]; then
  for _cand in "$BIN_DIR/tgq" "/usr/local/bin/tgq" "$HOME/.local/bin/tgq"; do
    if [[ -L "$_cand" ]]; then
      _target="$(readlink -f "$_cand" 2>/dev/null || true)"
      _expect="$(readlink -f "$INSTALL_DIR/tgq" 2>/dev/null || printf '%s' "$INSTALL_DIR/tgq")"
      if [[ -n "$_target" && "$_target" == "$_expect" ]]; then
        BIN_DIR="$(normalize_path "$(dirname "$_cand")")"
        break
      fi
    fi
  done
fi

ensure_deps() {
  local need_python=0 need_venv=0 need_curl=0 need_tar=0 need_ca=0
  if command -v python3 >/dev/null 2>&1; then
    python3 -c "import venv, ensurepip" >/dev/null 2>&1 || need_venv=1
  else
    need_python=1
    need_venv=1
  fi
  if [[ "$LOCAL" -ne 1 ]]; then
    command -v curl >/dev/null 2>&1 || need_curl=1
  fi
  command -v tar >/dev/null 2>&1 || need_tar=1
  if [[ ! -f /etc/ssl/certs/ca-certificates.crt && ! -f /etc/pki/tls/certs/ca-bundle.crt ]]; then
    need_ca=1
  fi
  if [[ $((need_python + need_venv + need_curl + need_tar + need_ca)) -eq 0 ]]; then
    return 0
  fi

  local -a sudo_cmd=()
  if [[ "$(id -u)" -ne 0 ]]; then
    if command -v sudo >/dev/null 2>&1; then
      sudo_cmd=(sudo)
    else
      warn "缺少依赖且当前不是 root，将尝试继续（如失败请手动安装 python3/venv/curl/tar）"
    fi
  fi

  local -a pkgs=()
  if command -v apt-get >/dev/null 2>&1; then
    # 不装 python3-pip 且禁用 recommends，避免 apt 顺带拉取 gcc/g++/build-essential/python3-dev
    # python3-venv 自带 ensurepip，会在虚拟环境内自动提供 pip
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-venv)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    ${sudo_cmd[@]+"${sudo_cmd[@]}"} apt-get update -y
    ${sudo_cmd[@]+"${sudo_cmd[@]}"} env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${pkgs[@]}"
  elif command -v dnf >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    ${sudo_cmd[@]+"${sudo_cmd[@]}"} dnf install -y --setopt=install_weak_deps=False "${pkgs[@]}"
  elif command -v yum >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    ${sudo_cmd[@]+"${sudo_cmd[@]}"} yum install -y "${pkgs[@]}"
  elif command -v apk >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(py3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    ${sudo_cmd[@]+"${sudo_cmd[@]}"} apk add --no-cache "${pkgs[@]}"
  else
    warn "未检测到受支持的包管理器（apt-get/dnf/yum/apk），请手动安装 python3/venv/curl/tar"
  fi
}

validate_source_dir() {
  local src="$1"
  if [[ ! -f "$src/tgq" || ! -f "$src/requirements.txt" || ! -f "$src/tgq_cli/__init__.py" ]]; then
    err "源码目录不完整，缺少 tgq / requirements.txt / tgq_cli/__init__.py: $src"
    exit 1
  fi
}

prepare_remote_source() {
  if [[ -n "$GH_PROXY" ]]; then
    if [[ "$GH_PROXY" != https://* ]]; then
      err "TGQ_GH_PROXY / --gh-proxy 必须使用 https:// 前缀: $GH_PROXY"
      exit 1
    fi
    warn "将通过自定义代理下载源码（请仅使用你信任的代理）: $GH_PROXY"
  fi

  local proxy="${GH_PROXY%/}"
  local -a urls=()
  local path_heads="${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
  local path_tags="${REPO}/archive/refs/tags/${BRANCH}.tar.gz"
  if [[ -n "$proxy" ]]; then
    if [[ "$proxy" == */gh ]]; then
      urls=("${proxy}/${path_heads}" "${proxy}/${path_tags}")
    else
      urls=("${proxy}/https://github.com/${path_heads}" "${proxy}/https://github.com/${path_tags}")
    fi
  else
    urls=("https://github.com/${path_heads}" "https://github.com/${path_tags}")
  fi

  local downloaded=0 url=""
  for url in "${urls[@]}"; do
    info "下载源码: $url"
    if curl -fsSL --connect-timeout 15 --retry 2 -o "$TMP_DIR/tgq.tar.gz" "$url"; then
      downloaded=1
      break
    fi
  done
  if [[ "$downloaded" -ne 1 ]]; then
    err "下载失败，请检查网络、分支/标签名或设置 TGQ_GH_PROXY"
    exit 1
  fi

  mkdir -p "$TMP_DIR/src"
  if ! tar -xzf "$TMP_DIR/tgq.tar.gz" -C "$TMP_DIR/src"; then
    err "解压源码失败"
    exit 1
  fi
  local src_dir="" entry=""
  for entry in "$TMP_DIR/src"/*; do
    if [[ -d "$entry" ]]; then
      src_dir="$entry"
      break
    fi
  done
  if [[ -z "$src_dir" ]]; then
    err "源码压缩包内容为空"
    exit 1
  fi
  validate_source_dir "$src_dir"
  SRC_DIR="$src_dir"
}

MANAGED_CODE_ENTRIES=(tgq tgq_cli install.sh requirements.txt README.md tests scripts .gitignore)
MANAGED_ALL_ENTRIES=(tgq tgq_cli venv .venv tests scripts install.sh requirements.txt README.md .gitignore "$MARKER_FILE" __pycache__ tgq_cli.old tgq_cli.new)

snapshot_code_backup() {
  local backup_dir="$1"
  mkdir -p "$backup_dir"
  local item=""
  for item in "${MANAGED_CODE_ENTRIES[@]}" "$MARKER_FILE"; do
    if [[ -e "$INSTALL_DIR/$item" || -L "$INSTALL_DIR/$item" ]]; then
      cp -a "$INSTALL_DIR/$item" "$backup_dir/$item"
    fi
  done
}

restore_code_backup() {
  local backup_dir="$1"
  [[ -d "$backup_dir" ]] || return 1
  rm -rf "$INSTALL_DIR/tgq_cli.new" "$INSTALL_DIR/tgq_cli.old"
  local item=""
  for item in "${MANAGED_CODE_ENTRIES[@]}" "$MARKER_FILE"; do
    rm -rf "$INSTALL_DIR/$item"
    if [[ -e "$backup_dir/$item" || -L "$backup_dir/$item" ]]; then
      cp -a "$backup_dir/$item" "$INSTALL_DIR/$item"
    fi
  done
}

install_code_from_dir() {
  local src="$1"
  if [[ "$src" == "$INSTALL_DIR" ]]; then
    info "源目录与安装目录相同，跳过复制"
    return 0
  fi
  mkdir -p "$INSTALL_DIR"
  rm -rf "$INSTALL_DIR/tgq_cli.new" "$INSTALL_DIR/tgq_cli.old"
  tar -C "$src" \
    --exclude='./.git' \
    --exclude='./.venv' \
    --exclude='./venv' \
    --exclude='./data' \
    --exclude='./scripts' \
    --exclude='./tgq_cli' \
    --exclude="./$MARKER_FILE" \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -cf - . | tar -C "$INSTALL_DIR" -xf -
  mkdir -p "$INSTALL_DIR/tgq_cli.new"
  tar -C "$src/tgq_cli" --exclude='__pycache__' --exclude='*.pyc' -cf - . | tar -C "$INSTALL_DIR/tgq_cli.new" -xf -
  if [[ -d "$INSTALL_DIR/tgq_cli" ]]; then
    mv "$INSTALL_DIR/tgq_cli" "$INSTALL_DIR/tgq_cli.old"
  fi
  if ! mv "$INSTALL_DIR/tgq_cli.new" "$INSTALL_DIR/tgq_cli"; then
    if [[ -d "$INSTALL_DIR/tgq_cli.old" ]]; then
      mv "$INSTALL_DIR/tgq_cli.old" "$INSTALL_DIR/tgq_cli" || true
    fi
    return 1
  fi
  rm -rf "$INSTALL_DIR/tgq_cli.old"
  chmod +x "$INSTALL_DIR/tgq"
  if [[ -f "$INSTALL_DIR/install.sh" ]]; then
    chmod +x "$INSTALL_DIR/install.sh"
  fi
}

smoke_check_install() {
  local venv_py="$INSTALL_DIR/venv/bin/python"
  [[ -x "$INSTALL_DIR/tgq" ]] || return 1
  [[ -x "$venv_py" ]] || return 1
  "$INSTALL_DIR/tgq" -v >/dev/null 2>&1 || return 1
  "$venv_py" -c 'import sys; sys.path.insert(0, sys.argv[1]); import tgq_cli, tgq_cli.__main__, tgq_cli.runner, tgq_cli.notify' "$INSTALL_DIR" >/dev/null 2>&1 || return 1
  if [[ "${TGQ_SMOKE_SKIP_DEPS:-0}" != "1" ]]; then
    "$venv_py" -c 'import telethon, python_socks' >/dev/null 2>&1 || return 1
  fi
}

remove_symlink_if_ours() {
  local link_path="$1"
  [[ -L "$link_path" ]] || return 0
  local link_target="" raw_target="" expect_target=""
  link_target="$(readlink -f "$link_path" 2>/dev/null || true)"
  raw_target="$(readlink "$link_path" 2>/dev/null || true)"
  expect_target="$(readlink -f "$INSTALL_DIR/tgq" 2>/dev/null || printf '%s' "$INSTALL_DIR/tgq")"
  if [[ ( -n "$link_target" && "$link_target" == "$expect_target" ) || ( -n "$raw_target" && "$raw_target" == "$INSTALL_DIR/tgq" ) ]]; then
    rm -f "$link_path" || true
  fi
}

do_uninstall() {
  if is_unsafe_dir "$INSTALL_DIR"; then
    err "拒绝卸载不安全的目录: $INSTALL_DIR"
    exit 1
  fi
  if [[ -e "$INSTALL_DIR/.git" ]]; then
    err "检测到 Git 源码仓库 ($INSTALL_DIR/.git)，拒绝卸载源码目录"
    exit 1
  fi
  if [[ -e "$INSTALL_DIR" ]] && ! has_install_marker "$INSTALL_DIR" && ! is_legacy_managed_dir "$INSTALL_DIR"; then
    err "目录 $INSTALL_DIR 缺少 tgq 安装标记 ($MARKER_FILE)，拒绝删除非托管目录"
    exit 1
  fi

  local keep_data=1
  if [[ "$ASSUME_YES" -ne 1 ]]; then
    local answer=""
    printf '确定卸载 tgq (%s) 吗？[y/N] ' "$INSTALL_DIR"
    read -r answer || true
    case "$answer" in
      y|Y|yes|YES) ;;
      *)
        info "已取消"
        return 2
        ;;
    esac
    if [[ -d "$INSTALL_DIR/data" ]]; then
      printf '是否保留数据目录 %s/data？[Y/n] ' "$INSTALL_DIR"
      read -r answer || true
      case "$answer" in
        n|N|no|NO) keep_data=0 ;;
        *) keep_data=1 ;;
      esac
    fi
  fi

  if [[ -x "$INSTALL_DIR/tgq" ]]; then
    if ! "$INSTALL_DIR/tgq" cron rm >/dev/null 2>&1; then
      warn "自动移除 crontab 失败，请手工执行 crontab -e 删除 # >>> tgq >>> 与 # <<< tgq <<< 之间的内容"
    fi
  else
    warn "未找到 $INSTALL_DIR/tgq，请确认是否需要手工清理 crontab 中的 tgq 块"
  fi

  remove_symlink_if_ours "$BIN_DIR/tgq"
  remove_symlink_if_ours "/usr/local/bin/tgq"
  remove_symlink_if_ours "$HOME/.local/bin/tgq"

  if [[ -d "$INSTALL_DIR" ]]; then
    local entry=""
    for entry in "${MANAGED_ALL_ENTRIES[@]}"; do
      if [[ -e "$INSTALL_DIR/$entry" || -L "$INSTALL_DIR/$entry" ]]; then
        rm -rf "$INSTALL_DIR/$entry"
      fi
    done
    if [[ "$keep_data" -eq 0 && -d "$INSTALL_DIR/data" ]]; then
      rm -rf "$INSTALL_DIR/data"
    elif [[ "$keep_data" -eq 1 && -d "$INSTALL_DIR/data" ]]; then
      info "已保留数据目录: $INSTALL_DIR/data"
    fi
    rmdir "$INSTALL_DIR" 2>/dev/null || true
  fi
  if [[ -n "${TGQ_HOME:-}" ]]; then
    local norm_tgq_home=""
    norm_tgq_home="$(normalize_path "$TGQ_HOME" 2>/dev/null || printf '%s' "$TGQ_HOME")"
    if [[ "$norm_tgq_home" != "$INSTALL_DIR/data" && -d "$norm_tgq_home" ]]; then
      info "外部数据目录未改动（如需删除请手动清理）: $norm_tgq_home"
    fi
  fi
  ok "tgq 已卸载"
}

if [[ "$MODE" == "uninstall" ]]; then
  rc=0
  do_uninstall || rc=$?
  exit "$rc"
fi

if is_unsafe_dir "$INSTALL_DIR"; then
  err "拒绝安装到不安全的目录: $INSTALL_DIR"
  exit 1
fi

ensure_deps

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  err "未找到 python3，请先安装 Python 3.10+"
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  err "需要 Python 3.10+，当前版本: $("$PYTHON_BIN" --version 2>&1)"
  exit 1
fi

TMP_DIR="$(mktemp -d)"

if [[ "$MODE" == "update" ]]; then
  info "开始更新 tgq..."
fi

if [[ "$LOCAL" -eq 1 ]]; then
  SRC_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  validate_source_dir "$SRC_DIR"
  info "本地安装: $SRC_DIR -> $INSTALL_DIR"
else
  prepare_remote_source
fi

mkdir -p "$INSTALL_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs"
chmod 700 "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs" 2>/dev/null || true

# 先准备虚拟环境与依赖；更新失败时旧代码保持可用
VENV_DIR="$INSTALL_DIR/venv"
STAGED_VENV=""
OLD_VENV=""
NEED_NEW_VENV=0
if [[ -x "$VENV_DIR/bin/python" ]]; then
  if ! "$VENV_DIR/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    warn "检测到旧版本虚拟环境 ($("$VENV_DIR/bin/python" --version 2>&1))，低于 Python 3.10，将暂存重建..."
    NEED_NEW_VENV=1
  fi
else
  NEED_NEW_VENV=1
fi

TARGET_VENV="$VENV_DIR"
if [[ "$NEED_NEW_VENV" -eq 1 ]]; then
  if [[ -d "$VENV_DIR" ]]; then
    STAGED_VENV="$INSTALL_DIR/venv.new.$$"
    TARGET_VENV="$STAGED_VENV"
  fi
  info "创建虚拟环境..."
  if ! "$PYTHON_BIN" -m venv "$TARGET_VENV"; then
    rm -rf "$STAGED_VENV"
    err "创建虚拟环境失败，请确认已安装 python3-venv / py3-pip"
    exit 1
  fi
fi

info "安装 Python 依赖..."
if [[ -n "$PIP_INDEX" ]]; then
  if ! "$TARGET_VENV/bin/python" -m pip install --disable-pip-version-check -i "$PIP_INDEX" -r "$SRC_DIR/requirements.txt"; then
    [[ -n "$STAGED_VENV" ]] && rm -rf "$STAGED_VENV"
    err "Python 依赖安装失败，现有程序未修改"
    exit 1
  fi
else
  if ! "$TARGET_VENV/bin/python" -m pip install --disable-pip-version-check -r "$SRC_DIR/requirements.txt"; then
    [[ -n "$STAGED_VENV" ]] && rm -rf "$STAGED_VENV"
    err "Python 依赖安装失败，现有程序未修改"
    exit 1
  fi
fi

info "尽力安装 cryptography（仅 QQ 链接绑定需要，失败不影响基本功能）..."
if [[ -n "$PIP_INDEX" ]]; then
  if ! "$TARGET_VENV/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: -i "$PIP_INDEX" cryptography; then
    warn "cryptography 安装失败（不影响基本签到；QQ 链接一键绑定需要它，可稍后手动安装）"
  fi
else
  if ! "$TARGET_VENV/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: cryptography; then
    warn "cryptography 安装失败（不影响基本签到；QQ 链接一键绑定需要它，可稍后手动安装）"
  fi
fi

if [[ -n "$STAGED_VENV" ]]; then
  OLD_VENV="$INSTALL_DIR/venv.old.$$"
  rm -rf "$OLD_VENV"
  mv "$VENV_DIR" "$OLD_VENV"
  if ! mv "$STAGED_VENV" "$VENV_DIR"; then
    mv "$OLD_VENV" "$VENV_DIR" || true
    rm -rf "$STAGED_VENV"
    err "切换虚拟环境失败，已保留原环境"
    exit 1
  fi
fi

HAS_BACKUP=0
BACKUP_DIR="$TMP_DIR/code-backup"
if [[ "$SRC_DIR" != "$INSTALL_DIR" && -f "$INSTALL_DIR/tgq" && -d "$INSTALL_DIR/tgq_cli" ]]; then
  snapshot_code_backup "$BACKUP_DIR"
  HAS_BACKUP=1
fi

if ! install_code_from_dir "$SRC_DIR" || ! smoke_check_install || ! write_install_meta "$INSTALL_DIR"; then
  if [[ "$HAS_BACKUP" -eq 1 ]]; then
    warn "新版本校验失败，正在回滚至旧版本..."
    restore_code_backup "$BACKUP_DIR" || err "回滚代码失败，请手动检查 $INSTALL_DIR"
  fi
  if [[ -n "$OLD_VENV" && -d "$OLD_VENV" ]]; then
    rm -rf "$VENV_DIR"
    mv "$OLD_VENV" "$VENV_DIR" || err "回滚虚拟环境失败，请手动检查 $OLD_VENV"
  fi
  err "安装或更新校验失败"
  exit 1
fi

if [[ -n "$OLD_VENV" && -d "$OLD_VENV" ]]; then
  rm -rf "$OLD_VENV"
fi
chmod 700 "$INSTALL_DIR/data" 2>/dev/null || true

mkdir -p "$BIN_DIR"
if [[ -e "$BIN_DIR/tgq" && ! -L "$BIN_DIR/tgq" ]]; then
  warn "$BIN_DIR/tgq 已存在且不是软链接，跳过覆盖（请手动检查或使用 --bin 指定其他目录）"
else
  ln -sfn "$INSTALL_DIR/tgq" "$BIN_DIR/tgq"
fi

ok "tgq 安装完成"
echo "  安装目录: $INSTALL_DIR"
echo "  命令链接: $BIN_DIR/tgq"
echo "  数据目录: $INSTALL_DIR/data"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  warn "请将 $BIN_DIR 加入 PATH，例如: export PATH=\"$BIN_DIR:\$PATH\""
fi
