#!/usr/bin/env bash
set -euo pipefail

REPO="${TGQ_REPO:-x1BF52/tgq}"
BRANCH="${TGQ_BRANCH:-main}"
GH_PROXY="${TGQ_GH_PROXY:-}"
PIP_INDEX="${TGQ_PIP_INDEX:-}"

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
  --branch <name>     GitHub 分支（默认 main，也可用 TGQ_BRANCH）
  --gh-proxy <url>    GitHub 下载代理前缀（也可用 TGQ_GH_PROXY）
  --pip-index <url>   pip 镜像源（也可用 TGQ_PIP_INDEX）
  --local             从当前脚本所在目录复制文件，不联网下载源码
  --update            更新已安装的 tgq（保留 data 目录）
  --uninstall         卸载 tgq
  --yes, -y           非交互自动确认
  -h, --help          显示帮助
EOF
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
      shift 2
      ;;
    --repo=*)
      REPO="${1#*=}"
      shift
      ;;
    --branch)
      BRANCH="${2:?--branch 需要分支名}"
      shift 2
      ;;
    --branch=*)
      BRANCH="${1#*=}"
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
    _self_dir="$(cd "$(dirname "$_self")" && pwd)"
    if [[ -f "$_self_dir/tgq" && -d "$_self_dir/tgq_cli" ]]; then
      INSTALL_DIR="$_self_dir"
    fi
  fi
fi
if [[ ("$MODE" == "update" || "$MODE" == "uninstall") && "$BIN_EXPLICIT" -eq 0 ]]; then
  for _cand in "/usr/local/bin/tgq" "$HOME/.local/bin/tgq"; do
    if [[ -L "$_cand" ]]; then
      _target="$(readlink -f "$_cand" 2>/dev/null || true)"
      _expect="$(readlink -f "$INSTALL_DIR/tgq" 2>/dev/null || printf '%s' "$INSTALL_DIR/tgq")"
      if [[ -n "$_target" && "$_target" == "$_expect" ]]; then
        BIN_DIR="$(dirname "$_cand")"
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
    "${sudo_cmd[@]}" apt-get update -y
    "${sudo_cmd[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${pkgs[@]}"
  elif command -v dnf >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    "${sudo_cmd[@]}" dnf install -y --setopt=install_weak_deps=False "${pkgs[@]}"
  elif command -v yum >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(python3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    "${sudo_cmd[@]}" yum install -y "${pkgs[@]}"
  elif command -v apk >/dev/null 2>&1; then
    [[ "$need_python" -eq 1 ]] && pkgs+=(python3)
    [[ "$need_venv" -eq 1 ]] && pkgs+=(py3-pip)
    [[ "$need_curl" -eq 1 ]] && pkgs+=(curl)
    [[ "$need_tar" -eq 1 ]] && pkgs+=(tar)
    [[ "$need_ca" -eq 1 ]] && pkgs+=(ca-certificates)
    info "安装缺少的系统依赖: ${pkgs[*]}"
    "${sudo_cmd[@]}" apk add --no-cache "${pkgs[@]}"
  else
    warn "未检测到受支持的包管理器（apt-get/dnf/yum/apk），请手动安装 python3/venv/curl/tar"
  fi
}

install_from_dir() {
  local src="$1"
  if [[ ! -f "$src/tgq" || ! -f "$src/requirements.txt" || ! -d "$src/tgq_cli" ]]; then
    err "源码目录不完整，缺少 tgq / requirements.txt / tgq_cli: $src"
    exit 1
  fi
  mkdir -p "$INSTALL_DIR"
  rm -rf "$INSTALL_DIR/tgq_cli.new" "$INSTALL_DIR/tgq_cli.old"
  tar -C "$src" \
    --exclude='./.git' \
    --exclude='./.venv' \
    --exclude='./venv' \
    --exclude='./data' \
    --exclude='./tgq_cli' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -cf - . | tar -C "$INSTALL_DIR" -xf -
  # 清理旧版本残余文件：先解到 tgq_cli.new 再原子替换
  mkdir -p "$INSTALL_DIR/tgq_cli.new"
  tar -C "$src/tgq_cli" --exclude='__pycache__' --exclude='*.pyc' -cf - . | tar -C "$INSTALL_DIR/tgq_cli.new" -xf -
  if [[ -d "$INSTALL_DIR/tgq_cli" ]]; then
    mv "$INSTALL_DIR/tgq_cli" "$INSTALL_DIR/tgq_cli.old"
  fi
  mv "$INSTALL_DIR/tgq_cli.new" "$INSTALL_DIR/tgq_cli"
  rm -rf "$INSTALL_DIR/tgq_cli.old"
}

copy_local() {
  local src="$1"
  if [[ "$src" == "$INSTALL_DIR" ]]; then
    info "源目录与安装目录相同，跳过复制"
    return 0
  fi
  install_from_dir "$src"
}

download_remote() {
  TMP_DIR="$(mktemp -d)"
  local url="https://github.com/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
  if [[ -n "$GH_PROXY" ]]; then
    local proxy="${GH_PROXY%/}"
    if [[ "$proxy" == */gh ]]; then
      url="${proxy}/${REPO}/archive/refs/heads/${BRANCH}.tar.gz"
    else
      url="${proxy}/${url}"
    fi
  fi
  info "下载源码: $url"
  if ! curl -fsSL --connect-timeout 15 --retry 2 -o "$TMP_DIR/tgq.tar.gz" "$url"; then
    err "下载失败，请检查网络或设置 TGQ_GH_PROXY"
    exit 1
  fi
  mkdir -p "$TMP_DIR/src"
  if ! tar -xzf "$TMP_DIR/tgq.tar.gz" -C "$TMP_DIR/src"; then
    err "解压源码失败"
    exit 1
  fi
  local src_dir=""
  local entry=""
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
  install_from_dir "$src_dir"
}

do_uninstall() {
  if [[ -z "$INSTALL_DIR" || "$INSTALL_DIR" == "/" || "$INSTALL_DIR" == "$HOME" ]]; then
    err "拒绝卸载不安全的目录: $INSTALL_DIR"
    exit 1
  fi
  local keep_data=1
  if [[ "$ASSUME_YES" -ne 1 ]]; then
    local answer=""
    printf '确定卸载 tgq 吗？[y/N] '
    read -r answer || true
    case "$answer" in
      y|Y|yes|YES) ;;
      *)
        info "已取消"
        return 0
        ;;
    esac
    printf '是否保留数据目录 %s/data？[Y/n] ' "$INSTALL_DIR"
    read -r answer || true
    case "$answer" in
      n|N|no|NO) keep_data=0 ;;
      *) keep_data=1 ;;
    esac
  fi

  if [[ -x "$INSTALL_DIR/tgq" ]]; then
    if ! "$INSTALL_DIR/tgq" cron rm >/dev/null 2>&1; then
      warn "自动移除 crontab 失败，请手工执行 crontab -e 删除 # >>> tgq >>> 与 # <<< tgq <<< 之间的内容"
    fi
  else
    warn "未找到 $INSTALL_DIR/tgq，请确认是否需要手工清理 crontab 中的 tgq 块"
  fi

  if [[ -L "$BIN_DIR/tgq" ]]; then
    local link_target=""
    local raw_target=""
    local expect_target=""
    link_target="$(readlink -f "$BIN_DIR/tgq" 2>/dev/null || true)"
    raw_target="$(readlink "$BIN_DIR/tgq" 2>/dev/null || true)"
    expect_target="$(readlink -f "$INSTALL_DIR/tgq" 2>/dev/null || printf '%s' "$INSTALL_DIR/tgq")"
    if [[ ( -n "$link_target" && "$link_target" == "$expect_target" ) || ( -n "$raw_target" && "$raw_target" == "$INSTALL_DIR/tgq" ) ]]; then
      rm -f "$BIN_DIR/tgq" || true
    fi
  fi
  if [[ -e "$INSTALL_DIR" ]]; then
    if [[ "$keep_data" -eq 1 && -d "$INSTALL_DIR/data" ]]; then
      local entry=""
      for entry in "$INSTALL_DIR"/* "$INSTALL_DIR"/.[!.]* "$INSTALL_DIR"/..?*; do
        [[ -e "$entry" || -L "$entry" ]] || continue
        if [[ "$(basename "$entry")" == "data" ]]; then
          continue
        fi
        rm -rf "$entry" || true
      done
      info "已保留数据目录: $INSTALL_DIR/data"
    else
      rm -rf "$INSTALL_DIR"
    fi
  fi
  ok "tgq 已卸载"
}

if [[ "$MODE" == "uninstall" ]]; then
  do_uninstall
  exit 0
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

if [[ "$MODE" == "update" ]]; then
  info "开始更新 tgq..."
fi

if [[ "$LOCAL" -eq 1 ]]; then
  SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  info "本地安装: $SRC_DIR -> $INSTALL_DIR"
  copy_local "$SRC_DIR"
else
  download_remote
fi

mkdir -p "$INSTALL_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs"
chmod 700 "$INSTALL_DIR/data" "$INSTALL_DIR/data/logs" 2>/dev/null || true

VENV_DIR="$INSTALL_DIR/venv"
if [[ -x "$VENV_DIR/bin/python" ]]; then
  if ! "$VENV_DIR/bin/python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    warn "检测到旧版本虚拟环境 ($("$VENV_DIR/bin/python" --version 2>&1))，低于 Python 3.10，将重建..."
    rm -rf "$VENV_DIR"
  fi
fi
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  info "创建虚拟环境..."
  if ! "$PYTHON_BIN" -m venv "$VENV_DIR"; then
    err "创建虚拟环境失败，请确认已安装 python3-venv / py3-pip"
    exit 1
  fi
fi

if [[ ! -f "$INSTALL_DIR/requirements.txt" ]]; then
  err "未找到 requirements.txt"
  exit 1
fi

info "安装 Python 依赖..."
if [[ -n "$PIP_INDEX" ]]; then
  "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -i "$PIP_INDEX" -r "$INSTALL_DIR/requirements.txt"
else
  "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check -r "$INSTALL_DIR/requirements.txt"
fi

info "尽力安装 cryptography（仅 QQ 链接绑定需要，失败不影响基本功能）..."
if [[ -n "$PIP_INDEX" ]]; then
  if ! "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: -i "$PIP_INDEX" cryptography; then
    warn "cryptography 安装失败（不影响基本签到；QQ 链接一键绑定需要它，可稍后手动安装）"
  fi
else
  if ! "$VENV_DIR/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: cryptography; then
    warn "cryptography 安装失败（不影响基本签到；QQ 链接一键绑定需要它，可稍后手动安装）"
  fi
fi

chmod +x "$INSTALL_DIR/tgq"
if [[ -f "$INSTALL_DIR/install.sh" ]]; then
  chmod +x "$INSTALL_DIR/install.sh"
fi
mkdir -p "$BIN_DIR"
ln -sfn "$INSTALL_DIR/tgq" "$BIN_DIR/tgq"
chmod 700 "$INSTALL_DIR/data" 2>/dev/null || true

ok "tgq 安装完成"
echo "  安装目录: $INSTALL_DIR"
echo "  命令链接: $BIN_DIR/tgq"
echo "  数据目录: $INSTALL_DIR/data"
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
  warn "请将 $BIN_DIR 加入 PATH，例如: export PATH=\"$BIN_DIR:\$PATH\""
fi
