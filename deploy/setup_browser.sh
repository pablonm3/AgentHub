#!/usr/bin/env bash
# Set up, under your home folder and without sudo, the headless browser the harness's UI test
# step (13b) drives through the Playwright MCP server. Run it on the server, from the checkout,
# as the user that runs the app.
#
#   usage: deploy/setup_browser.sh
#
#   1. reads the pinned @playwright/mcp version from workflows/feature-v1/workflow.yaml and
#      asks that version's own Playwright which chromium-headless-shell revision it expects;
#   2. installs that revision (~/.cache/ms-playwright/);
#   3. fetches, with `apt-get download`, the system libraries `ldd` reports missing for it and
#      unpacks them (~/.local/share/chromium-deps/);
#   4. puts a colour emoji font in place (~/.local/share/fonts/NotoColorEmoji.ttf);
#   5. writes the wrapper ~/.local/bin/chromium-headless-shell, which starts the browser with
#      those libraries;
#   6. starts the browser through the wrapper and saves a screenshot of a page with emoji
#      (~/.cache/agenthub-browser-check/check.png);
#   then prints PLAYWRIGHT_MCP_BROWSER and PLAYWRIGHT_MCP_EXECUTABLE_PATH: set them in the
#   environment of the app process and restart it. No process manager config is changed.
#
# Needs no sudo and writes only under $HOME. Safe to run again: each part that is already in
# place is left alone. Run it again after the pinned @playwright/mcp version changes. Fetching
# libraries or the font needs apt-get and dpkg-deb, and Ubuntu 24.04 or later (or Debian 13)
# on x86_64; elsewhere the script stops and names what is missing.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
WORKFLOW_REL="workflows/feature-v1/workflow.yaml"   # the only place that pins @playwright/mcp
WORKFLOW_FILE="$(cd "$HERE/.." && pwd)/$WORKFLOW_REL"
DEPS_DIR="$HOME/.local/share/chromium-deps"
LIB_DIR="$DEPS_DIR/root/usr/lib/x86_64-linux-gnu"
FONT="$HOME/.local/share/fonts/NotoColorEmoji.ttf"
WRAPPER="$HOME/.local/bin/chromium-headless-shell"
CHECK_DIR="$HOME/.cache/agenthub-browser-check"
CHECK_TIMEOUT_S=60
FONT_TMP=""
trap 'if [ -n "$FONT_TMP" ]; then rm -rf "$FONT_TMP"; fi' EXIT

fail() {
  echo "error: $*" >&2
  exit 1
}

need() {   # $1: a command; $2: what it is needed for
  command -v "$1" >/dev/null 2>&1 || fail "$1 is not on PATH; it is needed $2"
}

pinned_mcp_version() {
  [ -r "$WORKFLOW_FILE" ] || fail "cannot read $WORKFLOW_FILE"
  local versions count
  versions="$(grep -o '@playwright/mcp@[0-9A-Za-z.+-]*' "$WORKFLOW_FILE" | sed 's|^@playwright/mcp@||' | sort -u || true)"
  count="$(printf '%s' "$versions" | grep -c . || true)"
  [ "$count" = 1 ] || fail "expected one @playwright/mcp@<version> pin in $WORKFLOW_FILE, found $count: $(echo $versions)"
  printf '%s\n' "$versions"
}

playwright() {   # the Playwright that the pinned @playwright/mcp itself runs
  npx -y -p "@playwright/mcp@$MCP_VERSION" playwright "$@"
}

browser_binary() {   # the installed binary; nothing until Playwright has written its last marker
  [ -f "$INSTALL_DIR/INSTALLATION_COMPLETE" ] || return 0
  find "$INSTALL_DIR" -maxdepth 2 -type f \( -name chrome-headless-shell -o -name headless_shell \) -perm -u+x -print -quit
}

missing_libs() {   # library files ldd cannot resolve; $1: a folder to add to the library path
  if [ -n "${1:-}" ]; then
    LD_LIBRARY_PATH="$1${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ldd "$BROWSER_BIN"
  else
    ldd "$BROWSER_BIN"
  fi | awk '/not found/ {print $1}' | sort -u
}

package_for() {   # the package of Ubuntu 24.04 and later (and Debian 13) that holds a library file
  case "$1" in
    libatk-1.0.so.0) echo libatk1.0-0t64 ;;
    libatk-bridge-2.0.so.0) echo libatk-bridge2.0-0t64 ;;
    libatspi.so.0) echo libatspi2.0-0t64 ;;
    libXdamage.so.1) echo libxdamage1 ;;
    libasound.so.2) echo libasound2t64 ;;
    *) return 1 ;;
  esac
}

download_packages() {   # into $DEPS_DIR/debs; a package whose .deb is already there is not fetched again
  local pkg wanted=()
  mkdir -p "$DEPS_DIR/debs"
  for pkg in "$@"; do
    compgen -G "$DEPS_DIR/debs/${pkg}_*.deb" >/dev/null || wanted+=("$pkg")
  done
  [ "${#wanted[@]}" -gt 0 ] || return 0
  # apt-get download writes into the current folder
  if ! (cd "$DEPS_DIR/debs" && apt-get download "${wanted[@]}") 2>&1 | sed 's/^/    /'; then
    fail "apt-get download failed for: ${wanted[*]} (a package name not found, no network, or stale package lists, which only an administrator can refresh)"
  fi
}

wrapper_in_place() {   # executable, and names this browser build and the library folder
  [ -f "$WRAPPER" ] && [ -x "$WRAPPER" ] || return 1
  grep -qF -- "${BROWSER_BIN#"$(dirname "$INSTALL_DIR")/"}" "$WRAPPER" && grep -qF -- "${LIB_DIR#"$HOME/"}" "$WRAPPER"
}

write_wrapper() {   # through a temp file, so a browser started meanwhile never reads half a file
  local tmp="$WRAPPER.tmp.$$"
  mkdir -p "$(dirname "$WRAPPER")"
  cat >"$tmp" <<EOF
#!/bin/sh
# Written by deploy/setup_browser.sh: Playwright's chromium-headless-shell, started with the
# libraries unpacked under ~/.local/share/chromium-deps (no sudo). Run the script again
# after the pinned @playwright/mcp version changes.
LD_LIBRARY_PATH="$LIB_DIR\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}" \\
  exec "$BROWSER_BIN" "\$@"
EOF
  chmod 755 "$tmp"
  mv -f "$tmp" "$WRAPPER"
}

fetch_missing_libs() {   # $@: the library files the browser misses even with the deps folder; fetches and unpacks their packages
  local files="$*" arch lib pkg deb missing_after_unpack packages=() unknown=()
  arch="$(uname -m)"
  [ "$arch" = x86_64 ] || fail "the browser misses $files and this CPU is $arch: fetching them is supported on x86_64 only"
  need apt-get "to fetch the libraries the browser misses ($files)"
  need dpkg-deb "to unpack the libraries the browser misses ($files)"
  for lib in "$@"; do
    if pkg="$(package_for "$lib")"; then packages+=("$pkg"); else unknown+=("$lib"); fi
  done
  [ "${#unknown[@]}" = 0 ] || fail "no known package holds ${unknown[*]} (the script knows those of Ubuntu 24.04 and later and Debian 13)"
  echo "3/6 libraries: fetching ${packages[*]} for $files"
  download_packages "${packages[@]}"
  mkdir -p "$DEPS_DIR/root"
  for pkg in "${packages[@]}"; do
    for deb in "$DEPS_DIR/debs/${pkg}"_*.deb; do
      dpkg-deb -x "$deb" "$DEPS_DIR/root"
    done
  done
  missing_after_unpack="$(missing_libs "$LIB_DIR")" || fail "\`ldd $BROWSER_BIN\` failed"
  [ -z "$missing_after_unpack" ] || fail "still missing after unpacking: $(echo $missing_after_unpack)"
  echo "    unpacked under $DEPS_DIR/root"
}

check_browser() {   # prints the screenshot's path, or fails with the browser's last lines
  local png="$CHECK_DIR/check.png" log="$CHECK_DIR/browser.log" code=0
  mkdir -p "$CHECK_DIR"
  # ASCII only: the emoji are character references (rocket, check mark, rainbow)
  cat >"$CHECK_DIR/check.html" <<'EOF'
<!doctype html>
<meta charset="utf-8">
<p style="font: 32px sans-serif">AgentHub browser check &#x1F680; &#x2705; &#x1F308;</p>
EOF
  rm -f "$png"
  # --no-sandbox, as Playwright passes it: a server that forbids unprivileged user namespaces
  # stops Chromium's own sandbox with "No usable sandbox!"
  timeout "$CHECK_TIMEOUT_S" "$WRAPPER" --no-sandbox --screenshot="$png" --window-size=800,200 \
    "file://$CHECK_DIR/check.html" >"$log" 2>&1 || code=$?
  if [ "$code" = 124 ]; then
    fail "the browser did not start: no screenshot after ${CHECK_TIMEOUT_S} s ($log): $(tail -n 5 "$log" | tr '\n' ' ')"
  elif [ "$code" != 0 ]; then
    fail "the browser did not start (exit $code, $log): $(tail -n 5 "$log" | tr '\n' ' ')"
  elif [ ! -s "$png" ]; then
    fail "the browser did not start: it exited 0 without writing $png ($log): $(tail -n 5 "$log" | tr '\n' ' ')"
  fi
  echo "$png"
}

# ---------------------------------------------------------------- 1/6 version and revision
need npx "to run the pinned @playwright/mcp version's Playwright"
need ldd "to find the libraries the browser misses"
MCP_VERSION="$(pinned_mcp_version)"
dry_run="$(playwright install --dry-run chromium-headless-shell 2>&1)" \
  || fail "\`npx -y -p @playwright/mcp@$MCP_VERSION playwright install --dry-run chromium-headless-shell\` failed: $dry_run"
INSTALL_DIR="$(printf '%s\n' "$dry_run" | awk '$1 == "Install" && $2 == "location:" && $3 ~ /chromium_headless_shell-/ {print $3; exit}')"
REVISION="${INSTALL_DIR##*-}"
case "$REVISION" in
  "" | *[!0-9]*) fail "no install folder for chromium_headless_shell in the output of \`npx -y -p @playwright/mcp@$MCP_VERSION playwright install --dry-run chromium-headless-shell\`: $dry_run" ;;
esac
echo "1/6 version: @playwright/mcp $MCP_VERSION ($WORKFLOW_REL) -> chromium-headless-shell revision $REVISION"

# ---------------------------------------------------------------- 2/6 browser
BROWSER_BIN="$(browser_binary)"
if [ -n "$BROWSER_BIN" ]; then
  echo "2/6 browser: already in place ($INSTALL_DIR)"
else
  echo "2/6 browser: installing revision $REVISION into $INSTALL_DIR"
  playwright install chromium-headless-shell || fail "\`npx -y -p @playwright/mcp@$MCP_VERSION playwright install chromium-headless-shell\` failed"
  BROWSER_BIN="$(browser_binary)"
  [ -n "$BROWSER_BIN" ] || fail "the install ended without a browser binary under $INSTALL_DIR"
  echo "    installed: $BROWSER_BIN"
fi

# ---------------------------------------------------------------- 3/6 libraries
missing="$(missing_libs)" || fail "\`ldd $BROWSER_BIN\` failed"
if [ -z "$missing" ]; then
  echo "3/6 libraries: none missing on this system; nothing fetched"
else
  missing_with_deps="$(missing_libs "$LIB_DIR")" || fail "\`ldd $BROWSER_BIN\` failed"
  if [ -z "$missing_with_deps" ]; then
    echo "3/6 libraries: already in place ($(echo "$missing" | wc -l) under $DEPS_DIR/root)"
  else
    fetch_missing_libs $missing_with_deps
  fi
fi

# ---------------------------------------------------------------- 4/6 emoji font
if [ -f "$FONT" ]; then
  echo "4/6 emoji font: already in place ($FONT)"
else
  need apt-get "to fetch the colour emoji font (or put a NotoColorEmoji.ttf at $FONT by hand)"
  need dpkg-deb "to unpack the colour emoji font (or put a NotoColorEmoji.ttf at $FONT by hand)"
  echo "4/6 emoji font: fetching fonts-noto-color-emoji"
  download_packages fonts-noto-color-emoji
  FONT_TMP="$(mktemp -d)"
  for deb in "$DEPS_DIR/debs"/fonts-noto-color-emoji_*.deb; do
    dpkg-deb -x "$deb" "$FONT_TMP"
  done
  source_font="$(find "$FONT_TMP" -name NotoColorEmoji.ttf -print -quit)"
  [ -n "$source_font" ] || fail "fonts-noto-color-emoji holds no NotoColorEmoji.ttf"
  install -D -m 644 "$source_font" "$FONT"
  echo "    installed: $FONT"
fi

# ---------------------------------------------------------------- 5/6 wrapper
if wrapper_in_place; then
  echo "5/6 wrapper: already in place ($WRAPPER)"
else
  if [ -e "$WRAPPER" ]; then how=updated; else how=written; fi
  write_wrapper
  echo "5/6 wrapper: $how ($WRAPPER starts $BROWSER_BIN)"
fi

# ---------------------------------------------------------------- 6/6 check
png="$(check_browser)"
echo "6/6 check: the browser started; screenshot: $png"

echo
echo "Set these two in the environment of the app process, then restart it"
echo "(this script changes no process manager config):"
echo "PLAYWRIGHT_MCP_BROWSER=chromium"
echo "PLAYWRIGHT_MCP_EXECUTABLE_PATH=$WRAPPER"
