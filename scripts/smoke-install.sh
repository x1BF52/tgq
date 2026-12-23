#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SMOKE="$(mktemp -d)"
cleanup() { rm -rf "$SMOKE"; }
trap cleanup EXIT

REAL_PY="$(command -v python3)"
mkdir -p "$SMOKE/app/venv/bin" "$SMOKE/bin" "$SMOKE/fakebin" "$SMOKE/stubs"
touch "$SMOKE/stubs/telethon.py" "$SMOKE/stubs/python_socks.py"

# Fake venv python: intercepts `-m pip` for offline testing, adds stub deps for smoke check.
cat > "$SMOKE/app/venv/bin/python" <<EOF
#!/usr/bin/env bash
if [[ "\${1:-}" == "-m" && "\${2:-}" == "pip" ]]; then
  if [[ "\${FAKE_PIP_FAIL:-0}" == "1" ]]; then
    echo "simulated pip failure" >&2
    exit 1
  fi
  exit 0
fi
export PYTHONPATH="$SMOKE/stubs\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$REAL_PY" "\$@"
EOF
chmod +x "$SMOKE/app/venv/bin/python"

# Fake crontab so uninstall never touches host crontab.
cat > "$SMOKE/fakebin/crontab" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-l" ]]; then
  echo "no crontab for test" >&2
  exit 1
fi
cat >/dev/null
exit 0
EOF
chmod +x "$SMOKE/fakebin/crontab"

# Build a fake remote tarball & fake curl to test prepare_remote_source() end-to-end.
mkdir -p "$SMOKE/tarstage/tgq-main"
tar -C "$REPO_ROOT" --exclude='./.git' --exclude='./.venv' --exclude='./venv' --exclude='./data' -cf - . | tar -C "$SMOKE/tarstage/tgq-main" -xf -
tar -C "$SMOKE/tarstage" -czf "$SMOKE/remote.tar.gz" tgq-main
cat > "$SMOKE/fakebin/curl" <<EOF
#!/usr/bin/env bash
out=""
while [[ \$# -gt 0 ]]; do
  if [[ "\$1" == "-o" ]]; then
    out="\$2"
    shift 2
  else
    shift
  fi
done
cp "$SMOKE/remote.tar.gz" "\$out"
EOF
chmod +x "$SMOKE/fakebin/curl"
export PATH="$SMOKE/fakebin:$PATH"

echo "1) Fresh remote install downloads, extracts, writes marker, excludes scripts/..."
bash "$REPO_ROOT/install.sh" --dir "$SMOKE/app" --bin "$SMOKE/bin" --repo test/tgq --branch v0.4.0 >/dev/null
grep -qx 'MANAGED_BY=tgq' "$SMOKE/app/.tgq-installed"
grep -qx "BIN_DIR=$SMOKE/bin" "$SMOKE/app/.tgq-installed"
grep -qx 'REPO=test/tgq' "$SMOKE/app/.tgq-installed"
grep -qx 'BRANCH=v0.4.0' "$SMOKE/app/.tgq-installed"
[[ -L "$SMOKE/bin/tgq" ]]
[[ ! -e "$SMOKE/app/scripts" ]]
"$SMOKE/bin/tgq" -v | grep -q 'tgq '

echo "2) Path traversal to unsafe directory is rejected..."
if bash "$REPO_ROOT/install.sh" --local --dir "/opt/nonexistent_tgq_dir/../../etc" --bin "$SMOKE/bin" >/dev/null 2>&1; then
  echo "Install unexpectedly allowed traversal to /etc" >&2
  exit 1
fi

echo "3) Launcher ignores decoy tgq_cli package in current working directory..."
mkdir -p "$SMOKE/decoy/tgq_cli"
cat > "$SMOKE/decoy/tgq_cli/__init__.py" <<'EOF'
raise RuntimeError("DECOY IMPORTED")
EOF
(cd "$SMOKE/decoy" && "$SMOKE/bin/tgq" -v | grep -q 'tgq ')

echo "4) Failed pip during --update keeps existing installed code intact..."
mkdir -p "$SMOKE/src-v2"
cp -a "$REPO_ROOT/." "$SMOKE/src-v2/"
rm -rf "$SMOKE/src-v2/.git"
sed -i 's/__version__ = ".*"/__version__ = "9.9.9"/' "$SMOKE/src-v2/tgq_cli/__init__.py"
if FAKE_PIP_FAIL=1 bash "$SMOKE/src-v2/install.sh" --local --update --dir "$SMOKE/app" --bin "$SMOKE/bin" >/dev/null 2>&1; then
  echo "Update unexpectedly succeeded when pip failed" >&2
  exit 1
fi
! "$SMOKE/bin/tgq" -v | grep -q '9.9.9'

echo "5) Broken code during --update rolls back to previous working version..."
mkdir -p "$SMOKE/src-broken"
cp -a "$REPO_ROOT/." "$SMOKE/src-broken/"
rm -rf "$SMOKE/src-broken/.git"
printf 'def broken(:\n' > "$SMOKE/src-broken/tgq_cli/__main__.py"
if bash "$SMOKE/src-broken/install.sh" --local --update --dir "$SMOKE/app" --bin "$SMOKE/bin" >/dev/null 2>&1; then
  echo "Update unexpectedly succeeded on broken syntax" >&2
  exit 1
fi
"$SMOKE/bin/tgq" -v | grep -q 'tgq '

echo "6) Uninstall cancel exits with code 2 and changes nothing..."
rc=0
printf 'n\n' | bash "$SMOKE/app/install.sh" --uninstall --dir "$SMOKE/app" --bin "$SMOKE/bin" >/dev/null 2>&1 || rc=$?
[[ "$rc" -eq 2 ]]
[[ -f "$SMOKE/app/tgq" ]]

echo "7) Uninstall refuses Git repo and unmarked directory, allows legacy .venv install..."
mkdir -p "$SMOKE/gitrepo/.git" "$SMOKE/unmarked" "$SMOKE/legacy/.venv" "$SMOKE/legacy/tgq_cli"
cp "$SMOKE/app/install.sh" "$SMOKE/gitrepo/install.sh"
if bash "$SMOKE/gitrepo/install.sh" --uninstall --yes --dir "$SMOKE/gitrepo" >/dev/null 2>&1; then
  echo "Uninstall unexpectedly allowed Git repo" >&2
  exit 1
fi
[[ -d "$SMOKE/gitrepo/.git" ]]
if bash "$REPO_ROOT/install.sh" --uninstall --yes --dir "$SMOKE/unmarked" >/dev/null 2>&1; then
  echo "Uninstall unexpectedly allowed unmarked directory" >&2
  exit 1
fi
touch "$SMOKE/legacy/tgq" "$SMOKE/legacy/tgq_cli/__init__.py"
bash "$REPO_ROOT/install.sh" --uninstall --yes --dir "$SMOKE/legacy" >/dev/null
[[ ! -e "$SMOKE/legacy" ]]

echo "8) Uninstall removes managed entries, keeps data and unrelated files..."
printf 'keep-me\n' > "$SMOKE/app/unrelated.txt"
printf '{"version": 1}\n' > "$SMOKE/app/data/config.json"
bash "$SMOKE/app/install.sh" --uninstall --yes --dir "$SMOKE/app" --bin "$SMOKE/bin" >/dev/null
[[ ! -e "$SMOKE/bin/tgq" ]]
[[ ! -e "$SMOKE/app/tgq" ]]
[[ ! -e "$SMOKE/app/tgq_cli" ]]
[[ -f "$SMOKE/app/unrelated.txt" ]]
[[ -f "$SMOKE/app/data/config.json" ]]

echo "OK: tgq install.sh smoke test passed."
