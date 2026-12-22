#!/usr/bin/env bash
set -euo pipefail
# ---------------------------------------------------------------------------
# install-foundations.sh — portable installer for 𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. foundation layer
#
# Handles (each foundation comes from its own public channel; the Runtime
# Pack never carries them, and an existing working install is left alone):
#   loctree / loctree-mcp  — npm: @loctree/loctree
#   aicx / aicx-mcp       — npm: @loctree/aicx
#   vc-frame               — GitHub releases: Loctree/vc-frame, the release this runtime pins
#                            in config/source-components.json (.sha256 + Developer ID verified)
#   vc-terminal (macOS)    — GitHub releases: Loctree/vc-terminal, pinned the same way; the
#                            stapled app is placed only when /Applications has none
#   prview                 — GitHub releases: vetcoders/prview-rs (SHA256SUMS-verified)
#   screenscribe           — PyPI: screenscribe, installed through uv or pipx
#
# Usage:
#   bash scripts/install-foundations.sh                   # install/validate foundations
#   bash scripts/install-foundations.sh --all             # + framework-owned extras
#   bash scripts/install-foundations.sh loctree           # Loctree product binaries
#   bash scripts/install-foundations.sh aicx              # AICX product binaries
#   bash scripts/install-foundations.sh vc-frame          # install vc-frame from its release, then validate
#   bash scripts/install-foundations.sh --check           # dry-run: show what would install
#   bash scripts/install-foundations.sh --prefix /usr/local  # custom install prefix
#
# Product spine (audit SF-2): vc-frame is an independent product with its own
# release. A compatible vc-frame already on PATH is kept; otherwise its pinned
# release is installed into a versioned store with the launcher bin linked to
# it. Real provisioning ends at resolver admission (S2), before the carrier
# publishes the runtime configuration, so a real run does not inspect the
# cockpit and the carrier does not repeat it after publication. The --check
# cockpit inspection covers:
#   1. binary exists AND runs
#   2. product identity (vc-frame, not stock zellij)
#   3. live physical config.kdl; Launchpad is the layout asset (Frame owns host chrome)
#   4. operator scripts (at least vc-composer.sh) install-managed or present
#   5. launch door on PATH (vc-start and/or vibecrafted)
# The carrier owns the final rideable operator surface, not this product step.
# ---------------------------------------------------------------------------

LOCTREE_NPM_PACKAGE="@loctree/loctree"
AICX_NPM_PACKAGE="@loctree/aicx"
PRVIEW_REPO="vetcoders/prview-rs"
PRVIEW_RELEASE_BASE="${PRVIEW_RELEASE_BASE:-https://github.com/$PRVIEW_REPO/releases/latest/download}"
# Every published Darwin binary of prview, vc-frame and vc-terminal carries
# this Developer ID team.
PUBLISHER_MACOS_TEAM_ID="MW223P3NPX"
SCREENSCRIBE_PACKAGE="screenscribe"

# Agent CLIs — npm packages when the vendor publishes an official package.
AGENT_PACKAGES=(
  "claude:@anthropic-ai/claude-code"
  "codex:@openai/codex"
  "junie:@jetbrains/junie"
  "grok:@xai-official/grok"
)

AGENT_MANUAL_INSTALLS=(
  "agy|Install Google Antigravity CLI from its vendor distribution, then run: agy install"
  "cursor-agent|Install the Cursor CLI: curl https://cursor.com/install -fsS | bash"
)

# Script/source resolution (used by the optional sandbox installer).
# Respects VIBECRAFTED_SOURCE when set; otherwise resolves the parent of
# scripts/install-foundations.sh.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="${VIBECRAFTED_SOURCE:-$(cd "$SCRIPT_DIR/.." && pwd)}"

# Runtime roots: one shell definition, shared with install-runtime.sh and
# pinned to install.sh by tests/tui/test_runtime_roots_parity.py.
# shellcheck source=scripts/lib/runtime-roots.sh
source "$SCRIPT_DIR/lib/runtime-roots.sh"

VIBECRAFTED_HOME="$(default_vibecrafted_home)"
VIBECRAFTED_RUNTIME_HOME="$(default_vibecrafted_runtime_home)"
PREFIX="${VIBECRAFTED_BIN:-$VIBECRAFTED_RUNTIME_HOME/bin}"
LAUNCHER_PREFIX="${VIBECRAFTED_LAUNCHER_BIN:-$HOME/.local/bin}"
CHECK_ONLY=0
INSTALL_ALL=0
AGENTS_REQUIRED=0
# Product foundations install from their own public channels (npm, GitHub
# releases, PyPI) — the Runtime Pack never carries them, precisely so an
# install can never deliver a stale vendored copy. The channels exist to make
# strictness safe: a foundation the channel cannot deliver is a HARD FAIL by
# default. Set REQUIRE_FOUNDATIONS=0
# only for environments that knowingly run without the product spine, e.g.
# hermetic CI exercising the installer itself. vc-frame joined them when it
# got its own GitHub release (Vibecrafted 4.6.0 stopped carrying it).
REQUIRE_FOUNDATIONS="${REQUIRE_FOUNDATIONS:-1}"
TARGETS=()
FOUNDATION_PRIVATE_BIN=""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

die()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }
info() { printf '\033[36m▸\033[0m %s\n' "$*"; }
ok()   { printf '\033[32m✓\033[0m %s\n' "$*"; }
FOUNDATION_LAST_WARNING=""
warn() { FOUNDATION_LAST_WARNING="$*"; printf '\033[33m!\033[0m %s\n' "$*" >&2; }

# CI keeps the last few stderr lines and drops earlier stdout. Repeat the
# required-failure name at the end of stderr. The runtime installer already
# captures the full stream and publishes what this tail would discard.
REQUIRED_FAILURES=()

note_required_failure() {
  REQUIRED_FAILURES+=("$1")
  exit_code=1
}

emit_required_failure_names() {
  local name
  if [[ ${#REQUIRED_FAILURES[@]} -eq 0 ]]; then
    return 0
  fi
  for name in "${REQUIRED_FAILURES[@]}"; do
    printf 'required foundation failed: %s\n' "$name" >&2
  done
}

detect_os() {
  case "$(uname -s)" in
    Linux*)   echo "linux" ;;
    Darwin*)  echo "macos" ;;
    MINGW*|MSYS*|CYGWIN*) echo "windows" ;;
    *)        die "Unsupported OS: $(uname -s)" ;;
  esac
}

detect_arch() {
  case "$(uname -m)" in
    x86_64|amd64)   echo "x86_64" ;;
    aarch64|arm64)   echo "aarch64" ;;
    armv7l)          echo "armv7" ;;
    *)               die "Unsupported architecture: $(uname -m)" ;;
  esac
}

has_cmd() { command -v "$1" >/dev/null 2>&1; }

# Download one release file into a fresh work directory. Success is a
# non-empty file, not curl's status alone: macOS /usr/bin/curl 8.14 with
# --retry exits 0 after a failed transfer, which turned a missing asset into
# a false checksum refusal.
fetch_release_file() {
  curl -fsSL --retry 3 "$1" -o "$2" && [[ -s "$2" ]]
}

is_interactive() { [[ -t 0 && -t 1 ]]; }

# Resolve a working user command first, then this install's private npm fallback.
binary_path() {
  local bin="$1" candidate entry remaining="${PATH}:"
  while [[ "$remaining" == *:* ]]; do
    entry="${remaining%%:*}"
    remaining="${remaining#*:}"
    candidate="${entry:-.}/$bin"
    [[ -x "$candidate" ]] || continue
    if "$candidate" --version >/dev/null 2>&1 ||
      "$candidate" --help >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  [[ -n "$FOUNDATION_PRIVATE_BIN" ]] || return 1
  candidate="$FOUNDATION_PRIVATE_BIN/$bin"
  [[ -x "$candidate" ]] || return 1
  "$candidate" --version >/dev/null 2>&1 || "$candidate" --help >/dev/null 2>&1
  printf '%s\n' "$candidate"
}

binary_runs() { binary_path "$1" >/dev/null; }

# Sole live vc-frame config directory owned by the product.
_vcframe_config_roots() {
  local xdg="$HOME/.config"
  printf '%s\n' "$xdg/vibecrafted/vc-frame"
}

# COCKPIT READY — hard product spine after binary is on PATH.
# Prints findings; returns 0 only when the operator can ride.
verify_vcframe_cockpit() {
  local bin cfg_root cfg layout composer door fails=0
  local ver=""

  if ! has_cmd vc-frame; then
    warn "cockpit: vc-frame not on PATH"
    return 1
  fi
  bin="$(command -v vc-frame)"

  if ! binary_runs vc-frame; then
    warn "cockpit: vc-frame at $bin does not run (--version/--help failed)"
    return 1
  fi

  ver="$(vc-frame --version 2>/dev/null | head -1 || true)"
  # Product identity: refuse stock zellij masquerading as the frame.
  if printf '%s' "$ver" | grep -iE '^zellij([[:space:]]|$)' >/dev/null \
    && ! printf '%s' "$ver" | grep -i 'vc-frame' >/dev/null; then
    warn "cockpit: binary looks like stock zellij ($ver), not product vc-frame"
    fails=1
  fi
  if ! printf '%s' "$ver" | grep -iE 'vc-frame|zellij' >/dev/null; then
    # Unknown version string — still require build-info or setup to respond.
    if ! vc-frame --build-info >/dev/null 2>&1 && ! vc-frame setup --check >/dev/null 2>&1; then
      warn "cockpit: vc-frame produces no version/build-info/setup signal"
      fails=1
    fi
  fi
  ok "cockpit: binary runs ($ver) @ $bin"

  cfg_root=""
  while IFS= read -r candidate; do
    [[ -n "$candidate" ]] || continue
    if [[ -d "$candidate" && ! -L "$candidate" && -f "$candidate/config.kdl" && ! -L "$candidate/config.kdl" ]]; then
      cfg_root="$candidate"
      break
    fi
  done < <(_vcframe_config_roots)

  if [[ -z "$cfg_root" ]]; then
    warn "cockpit: no live config.kdl under ~/.config/vibecrafted/vc-frame"
    warn "  fix: run make install from the Vibecrafted checkout with your verified Runtime Pack"
    fails=1
  else
    cfg="$cfg_root/config.kdl"
    ok "cockpit: config @ $cfg"
    # Frame owns embedded host chrome (8764a248). Shipped config.kdl omits
    # default_layout on purpose. Launchpad is checked below as a layout asset,
    # with the built-in vibecrafted fallback only when that asset is absent.
    # Super/Cmd product contract (install projection must not leave hollow copy).
    if grep -q 'support_kitty_keyboard_protocol[[:space:]]*false' "$cfg" 2>/dev/null; then
      warn "cockpit: support_kitty_keyboard_protocol is false — Super/Cmd chords die"
      fails=1
    fi
    if ! grep -q 'bind "Super' "$cfg" 2>/dev/null; then
      warn "cockpit: no Super/* keybinds in live config (Cmd switcher missing)"
      fails=1
    fi
  fi

  # Launchpad layout asset (operator.kdl or vibecrafted.kdl). The built-in
  # default_layout vibecrafted path remains only when no asset file is present.
  layout=""
  if [[ -n "$cfg_root" ]]; then
    for candidate in \
      "$cfg_root/layouts/operator.kdl" \
      "$cfg_root/layouts/vibecrafted.kdl"
    do
      if [[ -f "$candidate" ]] && grep -q 'Launchpad' "$candidate" 2>/dev/null; then
        layout="$candidate"
        break
      fi
    done
  fi
  if [[ -n "$layout" ]]; then
    ok "cockpit: Launchpad layout @ $layout"
  else
    # Built-in default_layout vibecrafted may carry Launchpad without a file copy.
    if [[ -n "$cfg_root" ]] && grep -qE 'default_layout[[:space:]]+"vibecrafted"' "$cfg_root/config.kdl" 2>/dev/null; then
      ok "cockpit: Launchpad via built-in default_layout vibecrafted"
    else
      warn "cockpit: no Launchpad layout file and default_layout is not vibecrafted"
      fails=1
    fi
  fi

  composer=""
  if [[ -n "$cfg_root" ]]; then
    candidate="$cfg_root/vc-composer.sh"
    if [[ -x "$candidate" && ! -L "$candidate" ]]; then
      # Reject tiny STALE stubs (legacy 606B antique).
      if [[ -f "$candidate" ]] && [[ "$(wc -c <"$candidate" | tr -d ' ')" -lt 1500 ]]; then
        warn "cockpit: $candidate looks like a STALE stub (<1.5KB) — reinstall the verified Runtime Pack"
        fails=1
      else
        composer="$candidate"
      fi
    fi
  fi
  if [[ -n "$composer" ]]; then
    ok "cockpit: operator composer @ $composer"
  else
    warn "cockpit: vc-composer.sh missing/unusable on live config path"
    fails=1
  fi

  door=""
  if has_cmd vc-start; then
    door="vc-start"
  elif has_cmd vibecrafted; then
    door="vibecrafted start"
  fi
  if [[ -n "$door" ]]; then
    ok "cockpit: launch door on PATH ($door)"
  else
    warn "cockpit: neither vc-start nor vibecrafted on PATH — no launch door"
    fails=1
  fi

  if (( fails )); then
    warn "cockpit: NOT READY — installer must not claim success without the above"
    return 1
  fi
  ok "cockpit: READY (binary + identity + config + Launchpad + scripts + door)"
  return 0
}

# ---------------------------------------------------------------------------
# Optional local source resolution
# ---------------------------------------------------------------------------
_realpath_quiet() {
  local path="$1"
  if [[ -d "$path" ]]; then
    (cd "$path" && pwd -P)
    return
  fi
  return 1
}

ensure_node() {
  has_cmd node && has_cmd npm && return 0

  # Try brew first (if available)
  if has_cmd brew; then
    info "Installing Node.js via Homebrew..."
    brew install node 2>&1 | tail -3 && has_cmd node && has_cmd npm && return 0
  fi

  # Download official Node.js binary — no sudo needed
  local os arch node_os node_arch node_version="v22.16.0"
  os="$(detect_os)"
  arch="$(detect_arch)"

  case "$os" in
    macos)  node_os="darwin" ;;
    linux)  node_os="linux" ;;
    *)      warn "No Node.js binary for $os"; return 1 ;;
  esac
  case "$arch" in
    x86_64)  node_arch="x64" ;;
    aarch64) node_arch="arm64" ;;
    *)       warn "No Node.js binary for $arch"; return 1 ;;
  esac

  local node_pkg="node-${node_version}-${node_os}-${node_arch}"
  local node_url="https://nodejs.org/dist/${node_version}/${node_pkg}.tar.gz"
  local node_dir="${VIBECRAFTED_HOME}/tools/node"

  if is_interactive; then
    printf '\n'
    info "Node.js is required for npm-installed agent CLIs."
    info "Installing to ${node_dir} (no sudo needed)."
    printf '  Press Enter to proceed, or Ctrl-C to skip: '
    read -r _
  else
    info "Installing Node.js ${node_version} to ${node_dir}..."
  fi

  has_cmd curl || { warn "curl required to download Node.js"; return 1; }

  local tmpdir
  tmpdir="$(mktemp -d)"
  if curl -fsSL -o "$tmpdir/node.tar.gz" "$node_url"; then
    mkdir -p "$node_dir"
    tar -xzf "$tmpdir/node.tar.gz" -C "$node_dir" --strip-components=1
    rm -rf "$tmpdir"
    export PATH="${node_dir}/bin:${PATH}"

    if has_cmd node && has_cmd npm; then
      ok "Node.js $(node --version) installed to ${node_dir}"
      return 0
    fi
  fi

  rm -rf "$tmpdir"
  warn "Could not install Node.js."
  return 1
}

npm_prefix_writable() {
  local prefix="$1" candidate
  [[ "$prefix" == /* ]] || return 1
  # npm needs both the global package directory and its executable links.
  # A missing directory is creatable only through a writable parent.
  for candidate in "$prefix" "$prefix/bin" "$prefix/lib/node_modules"; do
    while [[ ! -e "$candidate" && ! -L "$candidate" ]]; do
      candidate="${candidate%/*}"
      [[ -n "$candidate" ]] || candidate="/"
    done
    [[ -d "$candidate" && -w "$candidate" && -x "$candidate" ]] || return 1
  done
}

install_from_npm() {
  local package="$1" binary="${2:-$1}"

  if binary_runs "$binary"; then
    ok "$binary already installed: $(binary_path "$binary")"
    return 0
  fi

  ensure_node || {
    warn "npm not available — cannot install $package."
    return 1
  }

  local npm_prefix private_prefix=""
  local npm_args=(install -g "$package")
  npm_prefix="$(npm prefix -g 2>/dev/null || true)"
  if ! npm_prefix_writable "$npm_prefix"; then
    # Reuse the private Node prefix already searched by the command deck.
    # Override this invocation only; leave the user's npm configuration alone.
    private_prefix="$VIBECRAFTED_HOME/tools/node"
    if ! mkdir -p "$private_prefix/bin" || ! npm_prefix_writable "$private_prefix"; then
      warn "No writable npm prefix for $package: $private_prefix"
      return 1
    fi
    npm_args+=(--prefix "$private_prefix")
    info "Using user-writable npm prefix: $private_prefix"
  fi
  case "$package" in
    "$LOCTREE_NPM_PACKAGE"|"$AICX_NPM_PACKAGE")
      # An ambient or scoped registry must not redirect public foundations.
      npm_args+=(--registry=https://registry.npmjs.org
        --@loctree:registry=https://registry.npmjs.org)
      ;;
  esac
  info "Installing $package via npm..."
  npm "${npm_args[@]}" 2>&1 | tail -3 || {
    warn "npm install $package failed."
    return 1
  }

  if [[ -n "$private_prefix" ]]; then
    FOUNDATION_PRIVATE_BIN="$private_prefix/bin"
  fi
  # Earlier readiness probes can cache an obsolete shim. npm may have put its
  # replacement earlier on PATH without changing PATH in this Bash process.
  hash -r
  binary_runs "$binary"
}

install_loctree() {
  loctree_suite_ready() {
    local missing=() bin
    for bin in loct loctree loctree-mcp; do
      binary_runs "$bin" || missing+=("$bin")
    done
    if (( ${#missing[@]} == 0 )); then
      return 0
    fi
    warn "Loctree incomplete; missing or broken: ${missing[*]}"
    return 1
  }

  if loctree_suite_ready; then
    ok "loctree suite already installed: loct=$(binary_path loct), loctree-mcp=$(binary_path loctree-mcp)"
    return 0
  fi

  if (( CHECK_ONLY )); then
    info "Would install Loctree from npm: npm install -g $LOCTREE_NPM_PACKAGE"
    return 0
  fi

  install_from_npm "$LOCTREE_NPM_PACKAGE" loct || true
  if loctree_suite_ready; then
    ok "Loctree from npm: loct=$(binary_path loct), loctree-mcp=$(binary_path loctree-mcp)"
    return 0
  fi
  warn "Install Loctree from its channel, then rerun this check:"
  warn "  npm install -g $LOCTREE_NPM_PACKAGE"
  return 1
}

# ---------------------------------------------------------------------------
# pipx-installed Python products
# ---------------------------------------------------------------------------

ensure_pipx() {
  has_cmd pipx && return 0

  if has_cmd brew; then
    info "Installing pipx via Homebrew..."
    brew install pipx 2>&1 | tail -3 || true
    has_cmd pipx && return 0
  fi

  if has_cmd python3 && python3 -m pip --version >/dev/null 2>&1; then
    info "Installing pipx into the user Python environment..."
    _public_pypi python3 -m pip install --user pipx 2>&1 | tail -3 || true
    export PATH="$HOME/.local/bin:$PATH"
    has_cmd pipx && return 0
  fi

  warn "pipx is required to install ScreenScribe."
  return 1
}

# ScreenScribe needs Python >= 3.11. A clean Mac has no brew, uv or pipx and
# only the system python3 3.9, so the pipx path cannot run it there. uv brings
# its own Python: fetch the pinned uv release the way Node is fetched, checked
# against its published sha256.
UV_VERSION="0.9.7"
UV_RELEASE_BASE="${UV_RELEASE_BASE:-https://github.com/astral-sh/uv/releases/download/$UV_VERSION}"

ensure_uv() {
  has_cmd uv && return 0

  local uv_target
  case "$(detect_os)-$(detect_arch)" in
    macos-aarch64) uv_target="aarch64-apple-darwin" ;;
    macos-x86_64)  uv_target="x86_64-apple-darwin" ;;
    linux-x86_64)  uv_target="x86_64-unknown-linux-gnu" ;;
    linux-aarch64) uv_target="aarch64-unknown-linux-gnu" ;;
    *) return 1 ;;
  esac
  has_cmd curl || return 1

  local uv_url="${UV_RELEASE_BASE}/uv-${uv_target}.tar.gz"
  local uv_dir="${VIBECRAFTED_HOME}/tools/uv"
  info "Installing uv ${UV_VERSION} to ${uv_dir}..."

  local tmpdir expected
  tmpdir="$(mktemp -d)"
  if curl -fsSL -o "$tmpdir/uv.tar.gz" "$uv_url" \
    && curl -fsSL -o "$tmpdir/uv.tar.gz.sha256" "$uv_url.sha256"; then
    expected="$(awk '{print $1; exit}' "$tmpdir/uv.tar.gz.sha256")"
    if [[ -n "$expected" && "$expected" == "$(sha256_of "$tmpdir/uv.tar.gz")" ]]; then
      mkdir -p "$uv_dir/bin"
      tar -xzf "$tmpdir/uv.tar.gz" -C "$uv_dir/bin" --strip-components=1
      rm -rf "$tmpdir"
      export PATH="${uv_dir}/bin:${PATH}"
      if has_cmd uv; then
        ok "uv ${UV_VERSION} installed to ${uv_dir}"
        return 0
      fi
    else
      warn "uv ${UV_VERSION} download does not match its sha256; not installing it."
    fi
  fi

  rm -rf "$tmpdir"
  warn "Could not install uv."
  return 1
}

_public_pypi() (
  # Scope channel isolation to the command; retain the Founder's settings.
  unset UV_INDEX UV_EXTRA_INDEX_URL UV_INDEX_URL UV_DEFAULT_INDEX UV_FIND_LINKS
  unset UV_CONFIG_FILE UV_NO_INDEX PIP_EXTRA_INDEX_URL PIP_FIND_LINKS PIP_NO_INDEX
  export UV_NO_CONFIG=1 PIP_CONFIG_FILE=/dev/null
  export PIP_INDEX_URL=https://pypi.org/simple
  "$@"
)

install_screenscribe() {
  if binary_runs screenscribe; then
    ok "screenscribe already installed: $(command -v screenscribe)"
    return 0
  fi

  if (( CHECK_ONLY )); then
    info "Would install $SCREENSCRIBE_PACKAGE from PyPI via uv or pipx"
    return 0
  fi

  if has_cmd uv || ensure_uv; then
    info "Installing $SCREENSCRIBE_PACKAGE from PyPI via uv (Python >= 3.11)..."
    _public_pypi uv tool install --no-config --force --python '>=3.11' \
      --default-index https://pypi.org/simple "$SCREENSCRIBE_PACKAGE" || {
      warn "uv failed to install $SCREENSCRIBE_PACKAGE from PyPI."
      return 1
    }
    local tool_bin
    tool_bin="$(_public_pypi uv tool dir --bin)" || return 1
    export PATH="$tool_bin:$PATH"
    binary_runs screenscribe
    return
  fi

  ensure_pipx || return 1
  info "Installing $SCREENSCRIBE_PACKAGE from PyPI via pipx..."
  _public_pypi pipx install --force --index-url https://pypi.org/simple "$SCREENSCRIBE_PACKAGE" || {
    warn "pipx failed to install $SCREENSCRIBE_PACKAGE."
    warn "ScreenScribe needs Python >= 3.11; pipx uses its default interpreter unless told otherwise:"
    warn "  pipx install --python python3.12 $SCREENSCRIBE_PACKAGE"
    return 1
  }
  binary_runs screenscribe
}

# ---------------------------------------------------------------------------
# aicx installer
# ---------------------------------------------------------------------------

install_aicx() {
  aicx_ready() { binary_runs aicx && binary_runs aicx-mcp; }

  if aicx_ready; then
    ok "aicx already installed: aicx=$(binary_path aicx), aicx-mcp=$(binary_path aicx-mcp)"
    return 0
  fi

  if (( CHECK_ONLY )); then
    info "Would install AICX from npm: npm install -g $AICX_NPM_PACKAGE"
    return 0
  fi

  install_from_npm "$AICX_NPM_PACKAGE" aicx || true
  if aicx_ready; then
    ok "AICX from npm: aicx=$(binary_path aicx), aicx-mcp=$(binary_path aicx-mcp)"
    return 0
  fi
  warn "Install AICX from its channel, then rerun this check:"
  warn "  npm install -g $AICX_NPM_PACKAGE"
  return 1
}

# ---------------------------------------------------------------------------
# vc-frame — independent product, installed from its own GitHub release
#
# Vibecrafted no longer carries vc-frame (three products, three lifecycles).
# The runtime pins the vc-frame release it was built and tested with in
# config/source-components.json; a compatible vc-frame the user already has
# is kept and never replaced. external_products.py is the one owner of
# "compatible": version range, Vibecrafted runtime launchers skipped, first
# PATH hit final. The runtime config (config.kdl, layouts, composer) is
# published by the runtime installer and checked by the cockpit gate below.
# ---------------------------------------------------------------------------

EXTERNAL_PRODUCTS="$SOURCE_DIR/vibecrafted-core/vibecrafted_core/external_products.py"
SOURCE_COMPONENTS="$SOURCE_DIR/config/source-components.json"
# The runtime installer names its own interpreter; a direct run uses python3.
# An absolute path, so a resolver run under a narrowed PATH still finds it.
if [[ -n "${VIBECRAFTED_PYTHON:-}" && -x "$VIBECRAFTED_PYTHON" ]]; then
  FOUNDATIONS_PYTHON="$VIBECRAFTED_PYTHON"
else
  FOUNDATIONS_PYTHON="$(command -v python3 || true)"
fi
# Versioned, never rewritten in place: a running vc-frame server keeps the
# binary it started from while new clients follow the relinked launcher.
VCFRAME_STORE="${XDG_DATA_HOME:-$HOME/.local/share}/vc-frame"

# Prints "<repository URL> <version>" for one pinned source component.
source_component() {
  "$FOUNDATIONS_PYTHON" -I - "$SOURCE_COMPONENTS" "$1" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    component = json.load(stream)["components"][sys.argv[2]]
repository = component["repository"]
if repository.endswith(".git"):
    repository = repository[: -len(".git")]
print(repository, component["version"])
PY
}

# Prints the resolved vc-frame on success, the resolver's refusal otherwise.
vcframe_resolve() {
  [[ -n "$FOUNDATIONS_PYTHON" ]] || { echo "python3 is required to resolve vc-frame"; return 1; }
  "$FOUNDATIONS_PYTHON" -I "$EXTERNAL_PRODUCTS" frame 2>&1
}

vcframe_release_target() {
  case "$(detect_os)-$(detect_arch)" in
    macos-aarch64) printf 'aarch64-apple-darwin\n' ;;
    macos-x86_64)  printf 'x86_64-apple-darwin\n' ;;
    linux-x86_64)  printf 'x86_64-unknown-linux-musl\n' ;;
    linux-aarch64) printf 'aarch64-unknown-linux-musl\n' ;;
    *) return 1 ;;
  esac
}

# A Runtime Pack's own launcher (external_products.py owns the rule).
vcframe_link_is_runtime_launcher() {
  [[ -n "$FOUNDATIONS_PYTHON" && ( -f "$1" || -L "$1" ) ]] || return 1
  "$FOUNDATIONS_PYTHON" -I "$EXTERNAL_PRODUCTS" runtime-launcher "$1" >/dev/null 2>&1
}

# The launcher is ours only when it links into the versioned store.
vcframe_link_is_managed() {
  local link="$1" target
  [[ -L "$link" ]] || return 1
  target="$(readlink "$link")" || return 1
  [[ "$target" == "$VCFRAME_STORE/"*/vc-frame ]]
}

# Prints "major.minor.patch" from `vc-frame --version` (strips +g.../-rc... suffixes).
vcframe_binary_version() {
  local bin="$1" output
  output="$("$bin" --version 2>/dev/null | head -n 1 || true)"
  [[ -n "$output" && -n "$FOUNDATIONS_PYTHON" ]] || return 1
  "$FOUNDATIONS_PYTHON" -I - "$output" <<'PY'
import re
import sys

match = re.fullmatch(
    r"vc-frame\s+(\d+\.\d+\.\d+)(?:[-+][0-9A-Za-z.-]+)?\s*",
    sys.argv[1],
)
if not match:
    raise SystemExit(1)
print(match.group(1))
PY
}

# Returns 0 when semver $1 < semver $2, 1 otherwise.
semver_lt() {
  [[ -n "$FOUNDATIONS_PYTHON" ]] || return 1
  "$FOUNDATIONS_PYTHON" -I - "$1" "$2" <<'PY'
import sys

def parse(raw: str) -> tuple[int, int, int]:
    parts = raw.strip().split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(raw)
    return (int(parts[0]), int(parts[1]), int(parts[2]))

try:
    raise SystemExit(0 if parse(sys.argv[1]) < parse(sys.argv[2]) else 1)
except ValueError:
    raise SystemExit(1)
PY
}

# S4: only a managed store symlink, a receipted legacy file, or (on macOS)
# an authentic Developer-ID-signed io.vetcoders.vc-frame binary may be
# replaced during an upgrade. Never derive the expected hash from the
# launcher being replaced.
vcframe_link_is_signed_product() {
  local link="$1"
  [[ "$(detect_os)" == "macos" && -f "$link" && ! -L "$link" ]] || return 1
  codesign --verify --strict \
    -R "=anchor apple generic and identifier \"io.vetcoders.vc-frame\" and certificate leaf[subject.OU] = \"$PUBLISHER_MACOS_TEAM_ID\"" \
    "$link" >/dev/null 2>&1
}

vcframe_link_is_replaceable() {
  local link="$1" expected="${VIBECRAFTED_LEGACY_VCFRAME_SHA256:-}"
  vcframe_link_is_managed "$link" && return 0
  vcframe_link_is_signed_product "$link" && return 0
  [[ -f "$link" && ! -L "$link" && "$expected" =~ ^[[:xdigit:]]{64}$ ]] || return 1
  [[ "$(sha256_of "$link")" == "$expected" ]]
}

# The cockpit gate after a binary is in place.
vcframe_cockpit_or_hint() {
  if ! verify_vcframe_cockpit; then
    warn "Repair: run make install from the Vibecrafted checkout with your verified Runtime Pack."
    return 1
  fi
}

vcframe_prune_store() {
  "$FOUNDATIONS_PYTHON" -I - "$VCFRAME_STORE" "$1" "$2" <<'PY'
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

root, active, link = map(Path, sys.argv[1:])
flags = os.O_RDONLY | os.O_NOFOLLOW
root_fd = 9  # The publisher holds this directory's flock through pruning.
if root.resolve() != root.absolute() or not os.path.samestat(
    root.lstat(), os.fstat(root_fd)
):
    raise SystemExit(1)

def signature(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


candidates = []
for name in os.listdir(root_fd):
    if name == active.name or not re.fullmatch(r"\d+\.\d+\.\d+-[a-f0-9]{12}", name):
        continue
    try:
        metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.geteuid():
            candidates.append((metadata.st_mtime_ns, name, metadata))
    except FileNotFoundError:
        continue

lsof = shutil.which("lsof")
kept_previous = False
for _, name, metadata in sorted(candidates, reverse=True):
    directory = root / name
    binary = directory / "vc-frame"
    try:
        child = os.open(name, flags | os.O_DIRECTORY, dir_fd=root_fd)
        try:
            if not os.path.samestat(metadata, os.fstat(child)) or os.listdir(child) != ["vc-frame"]:
                continue
            observed = os.stat("vc-frame", dir_fd=child, follow_symlinks=False)
            if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1 or observed.st_uid != os.geteuid():
                continue
            with os.fdopen(os.open("vc-frame", flags | os.O_NONBLOCK, dir_fd=child), "rb") as stream:
                if signature(os.fstat(stream.fileno())) != signature(observed):
                    continue
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                if digest.hexdigest()[:12] != name.rsplit("-", 1)[1]:
                    continue
            if lsof:
                census = subprocess.run(
                    [lsof, "-nP", "-t", "--", str(binary)],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if census.stdout or census.returncode == 0:
                    continue
                if census.returncode != 1 or census.stderr:
                    # lsof found no usable answer for this candidate.
                    continue
            elif not kept_previous:
                kept_previous = True
                continue
            if (
                link.resolve() != active / "vc-frame"
                or not os.path.samestat(root.lstat(), os.fstat(root_fd))
                or not os.path.samestat(directory.lstat(), os.fstat(child))
                or signature(os.stat("vc-frame", dir_fd=child, follow_symlinks=False))
                != signature(observed)
            ):
                continue
            os.unlink("vc-frame", dir_fd=child)
            os.rmdir(name, dir_fd=root_fd)
        finally:
            os.close(child)
    except (OSError, subprocess.SubprocessError):
        continue
PY
}

install_vcframe() {
  local probe="" pin="" repository version target asset base link
  local installed_version="" downloaded_version="" needs_upgrade=0
  link="$LAUNCHER_PREFIX/vc-frame"
  if probe="$(vcframe_resolve)"; then
    if ! pin="$(source_component vc-frame 2>/dev/null)" || [[ "$pin" != *" "* ]]; then
      ok "vc-frame already installed: $probe"
      if (( CHECK_ONLY )); then vcframe_cockpit_or_hint; else return 0; fi
      return
    fi
    version="${pin##* }"
    installed_version="$(vcframe_binary_version "$probe" || true)"
    if [[ -n "$installed_version" ]] && semver_lt "$installed_version" "$version"; then
      needs_upgrade=1
      info "vc-frame $installed_version at $probe is older than pinned $version; upgrading"
    else
      ok "vc-frame already installed: $probe"
      # Keep the historical dry-run cockpit check; real provisioning precedes
      # runtime config publication and is admitted solely by the S2 resolver.
      if (( CHECK_ONLY )); then vcframe_cockpit_or_hint; else return 0; fi
      return
    fi
  fi
  # Off macOS a Runtime Pack carries the vc-frame engine (libexec/vc-frame)
  # and publishes this launcher in front of it before foundations run. The
  # resolver skips runtime launchers by design; this one is the runtime's own
  # frame, not another install. On macOS vc-frame is a separate product.
  if [[ "$(detect_os)" != "macos" ]] && vcframe_link_is_runtime_launcher "$link"; then
    ok "vc-frame is carried by the Runtime Pack: $link"
    if (( CHECK_ONLY )); then vcframe_cockpit_or_hint; return; fi
    return 0
  fi

  if [[ -z "$pin" ]]; then
    if ! pin="$(source_component vc-frame)" || [[ "$pin" != *" "* ]]; then
      warn "This runtime pins no vc-frame release in $SOURCE_COMPONENTS."
      return 1
    fi
  fi
  repository="${pin% *}"
  version="${pin##* }"
  base="${VCFRAME_RELEASE_BASE:-$repository/releases/download/v$version}"
  if ! target="$(vcframe_release_target)"; then
    warn "vc-frame publishes no release asset for $(detect_os)/$(detect_arch) ($repository)."
    return 1
  fi
  asset="vc-frame-${target}.tar.gz"

  if (( CHECK_ONLY )); then
    if (( needs_upgrade )); then
      info "Would upgrade vc-frame $installed_version -> $version from $base/$asset -> $VCFRAME_STORE/$version-<sha>/vc-frame, linked at $link"
    else
      info "vc-frame: $probe"
      info "Would install vc-frame $version from $base/$asset -> $VCFRAME_STORE/$version-<sha>/vc-frame, linked at $link"
    fi
    return 0
  fi

  if [[ -e "$link" || -L "$link" ]] && ! vcframe_link_is_replaceable "$link"; then
    warn "vc-frame: $probe"
    warn "$link belongs to another install; not overwriting it. Remove or update it, then rerun."
    return 1
  fi
  has_cmd curl || { warn "curl is required to download vc-frame."; return 1; }

  local work expected observed digest store
  work="$(mktemp -d "${TMPDIR:-/tmp}/vibecrafted-vc-frame.XXXXXX")" || return 1
  if ! fetch_release_file "$base/$asset" "$work/$asset" \
    || ! fetch_release_file "$base/$asset.sha256" "$work/$asset.sha256"; then
    warn "Could not download $asset (+ .sha256) from $base."
    rm -rf "$work"
    return 1
  fi
  expected="$(awk -v asset="$asset" '$2 == asset || $2 == "*" asset {print $1}' "$work/$asset.sha256")"
  observed="$(sha256_of "$work/$asset")"
  if [[ -z "$expected" || "$expected" != "$observed" ]]; then
    warn "vc-frame $asset does not match its release .sha256; refusing to install it."
    rm -rf "$work"
    return 1
  fi
  mkdir -p "$work/stage" || { rm -rf "$work"; return 1; }
  if ! tar -xzf "$work/$asset" -C "$work/stage" vc-frame 2>/dev/null \
    || [[ ! -f "$work/stage/vc-frame" || -L "$work/stage/vc-frame" ]]; then
    warn "vc-frame $asset carries no vc-frame binary."
    rm -rf "$work"
    return 1
  fi
  if [[ "$(detect_os)" == "macos" ]]; then
    local signature
    signature="$(codesign -dv "$work/stage/vc-frame" 2>&1 || true)"
    if ! codesign --verify --strict "$work/stage/vc-frame" >/dev/null 2>&1 \
      || ! grep -qx "TeamIdentifier=$PUBLISHER_MACOS_TEAM_ID" <<<"$signature" \
      || ! grep -qx "Identifier=io.vetcoders.vc-frame" <<<"$signature"; then
      warn "vc-frame $asset is not io.vetcoders.vc-frame signed by Developer ID team $PUBLISHER_MACOS_TEAM_ID; refusing to install it."
      rm -rf "$work"
      return 1
    fi
  fi
  chmod 0755 "$work/stage/vc-frame" || { rm -rf "$work"; return 1; }
  if ! probe="$(PATH="$work/stage" vcframe_resolve)"; then
    warn "Downloaded vc-frame is not compatible with this runtime: $probe"
    rm -rf "$work"
    return 1
  fi
  downloaded_version="$(vcframe_binary_version "$work/stage/vc-frame" || true)"
  if [[ -z "$downloaded_version" ]] || semver_lt "$downloaded_version" "$version"; then
    warn "Downloaded vc-frame reports '${downloaded_version:-unknown}', older than pinned $version; refusing to install it."
    rm -rf "$work"
    return 1
  fi

  # Content-addressed directory: a republished asset never rewrites the
  # binary that a running server was started from.
  digest="$(sha256_of "$work/stage/vc-frame")"
  store="$VCFRAME_STORE/$version-${digest:0:12}"
  # Serialize store publication and pruning across concurrent installers.
  mkdir -p "$VCFRAME_STORE" || { rm -rf "$work"; return 1; }
  if [[ -L "$VCFRAME_STORE" ]]; then
    warn "Refusing an aliased vc-frame store: $VCFRAME_STORE"
    rm -rf "$work"
    return 1
  fi
  publish_vcframe "$work" "$digest" "$store" "$link" "$version" "$base/$asset" 9<"$VCFRAME_STORE"
}

publish_vcframe() {
  local work="$1" digest="$2" store="$3" link="$4" version="$5" release="$6"
  local staged probe installed_version
  if ! "$FOUNDATIONS_PYTHON" -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'; then
    warn "Cannot acquire the vc-frame store lock: $VCFRAME_STORE"
    rm -rf "$work"
    return 1
  fi
  if [[ -L "$store" || -L "$store/vc-frame" ]]; then
    warn "Refusing an aliased vc-frame store entry: $store"
    rm -rf "$work"
    return 1
  fi
  if [[ -e "$store" ]]; then
    if [[ ! -d "$store" || ! -f "$store/vc-frame" ||
      "$(sha256_of "$store/vc-frame" 2>/dev/null)" != "$digest" ]]; then
      warn "$store exists with different contents; not overwriting it."
      rm -rf "$work"
      return 1
    fi
  else
    staged="$(mktemp -d "$VCFRAME_STORE/.staging.XXXXXX")" || { rm -rf "$work"; return 1; }
    if ! install -m 0755 "$work/stage/vc-frame" "$staged/vc-frame" \
      || ! mv "$staged" "$store"; then
      rm -rf "$staged" "$work"
      warn "Cannot stage vc-frame in $VCFRAME_STORE; check directory permissions and retry."
      return 1
    fi
  fi
  rm -rf "$work"

  # Atomic relink: rename(2) replaces the managed symlink in one step.
  mkdir -p "$LAUNCHER_PREFIX" || return 1
  # Recheck ownership after downloading; a changed foreign file must survive.
  if [[ -e "$link" || -L "$link" ]] && ! vcframe_link_is_replaceable "$link"; then
    warn "$link changed during provisioning; inspect its owner and retry the upgrade."
    return 1
  fi
  if ! ln -s "$store/vc-frame" "$link.new.$$"; then
    warn "Cannot stage the vc-frame launcher beside $link; check permissions and retry."
    return 1
  fi
  if ! mv -f "$link.new.$$" "$link"; then
    rm -f "$link.new.$$"
    warn "Cannot replace $link atomically; check permissions and retry."
    return 1
  fi
  case ":$PATH:" in
    *":$LAUNCHER_PREFIX:"*) ;;
    *) export PATH="$LAUNCHER_PREFIX:$PATH" ;;
  esac
  if ! probe="$(vcframe_resolve 9<&-)"; then
    warn "vc-frame installed at $store, but this PATH still resolves: $probe"
    return 1
  fi
  installed_version="$(vcframe_binary_version "$probe" 9<&- || true)"
  if [[ -n "$installed_version" ]] && semver_lt "$installed_version" "$version"; then
    warn "vc-frame $version installed at $store, but PATH resolves older $installed_version at $probe"
    return 1
  fi
  ok "Installed vc-frame $version from $release: $link -> $store/vc-frame"
  if ! vcframe_prune_store "$store" "$link"; then
    warn "Could not safely prune superseded vc-frame binaries in $VCFRAME_STORE."
  fi
  return 0
}

# ---------------------------------------------------------------------------
# vc-terminal — independent macOS app, installed from its own GitHub release
#
# The release carries the DMG for people and, for this installer, the stapled
# app as vc-terminal-<target>.zip + .sha256 (no disk image to mount). Only a
# missing /Applications/vc-terminal.app is placed here: replacing an app that
# exists, possibly running, is never a foundations run's decision.
# ---------------------------------------------------------------------------

VCTERMINAL_APP="/Applications/vc-terminal.app"

# Prints the admitted terminal on success, the resolver's refusal otherwise.
vcterminal_resolve() {
  [[ -n "$FOUNDATIONS_PYTHON" ]] || { echo "python3 is required to resolve vc-terminal"; return 1; }
  "$FOUNDATIONS_PYTHON" -I "$EXTERNAL_PRODUCTS" terminal 2>&1
}

install_vcterminal() {
  if [[ "$(detect_os)" != "macos" ]]; then
    if (( CHECK_ONLY )); then
      info "vc-terminal is a macOS app; nothing to install on $(detect_os)."
      return 0
    fi
    warn "vc-terminal requires macOS; omit this target on $(detect_os)."
    return 1
  fi
  local probe pin repository version base target asset
  if probe="$(vcterminal_resolve)"; then
    ok "vc-terminal already installed: $probe"
    return 0
  fi
  if ! pin="$(source_component vc-terminal)" || [[ "$pin" != *" "* ]]; then
    warn "This runtime pins no vc-terminal release in $SOURCE_COMPONENTS."
    return 1
  fi
  repository="${pin% *}"
  version="${pin##* }"
  base="${VCTERMINAL_RELEASE_BASE:-$repository/releases/download/v$version}"
  case "$(detect_arch)" in
    aarch64) target="aarch64-apple-darwin" ;;
    *)
      warn "vc-terminal publishes no build for macOS/$(detect_arch) ($repository)."
      return 1
      ;;
  esac
  asset="vc-terminal-${target}.zip"

  if (( CHECK_ONLY )); then
    info "vc-terminal: $probe"
    info "Would install vc-terminal $version from $base/$asset -> $VCTERMINAL_APP"
    return 0
  fi
  if [[ -e "$VCTERMINAL_APP" || -L "$VCTERMINAL_APP" ]]; then
    warn "vc-terminal: $probe"
    warn "$VCTERMINAL_APP is not admitted and was preserved; quit vc-terminal, explicitly replace it with signed vc-terminal $version from $repository/releases, then retry Upgrade."
    return 1
  fi
  has_cmd curl || { warn "curl is required to download vc-terminal."; return 1; }

  local work expected observed app signature shipped staged stage_root
  work="$(mktemp -d "${TMPDIR:-/tmp}/vibecrafted-vc-terminal.XXXXXX")" || return 1
  if ! fetch_release_file "$base/$asset" "$work/$asset" \
    || ! fetch_release_file "$base/$asset.sha256" "$work/$asset.sha256"; then
    warn "Could not download $asset (+ .sha256) from $base."
    rm -rf "$work"
    return 1
  fi
  expected="$(awk -v asset="$asset" '$2 == asset || $2 == "*" asset {print $1}' "$work/$asset.sha256")"
  observed="$(sha256_of "$work/$asset")"
  if [[ -z "$expected" || "$expected" != "$observed" ]]; then
    warn "vc-terminal $asset does not match its release .sha256; refusing to install it."
    rm -rf "$work"
    return 1
  fi
  mkdir -p "$work/stage" || { rm -rf "$work"; return 1; }
  app="$work/stage/vc-terminal.app"
  if ! ditto -x -k "$work/$asset" "$work/stage" 2>/dev/null || [[ ! -d "$app" || -L "$app" ]]; then
    warn "vc-terminal $asset carries no vc-terminal.app."
    rm -rf "$work"
    return 1
  fi
  signature="$(codesign -dv "$app" 2>&1 || true)"
  if ! codesign --verify --deep --strict "$app" >/dev/null 2>&1 \
    || ! grep -qx "TeamIdentifier=$PUBLISHER_MACOS_TEAM_ID" <<<"$signature" \
    || ! grep -qx "Identifier=io.vetcoders.vc-terminal" <<<"$signature"; then
    warn "vc-terminal $asset is not io.vetcoders.vc-terminal signed by Developer ID team $PUBLISHER_MACOS_TEAM_ID; refusing to install it."
    rm -rf "$work"
    return 1
  fi
  if ! spctl --assess --type execute "$app" >/dev/null 2>&1; then
    warn "Gatekeeper does not accept vc-terminal $asset (not notarized); refusing to install it."
    rm -rf "$work"
    return 1
  fi
  shipped="$(/usr/libexec/PlistBuddy -c 'Print CFBundleShortVersionString' "$app/Contents/Info.plist" 2>/dev/null || true)"
  if [[ "$shipped" != "$version" ]]; then
    warn "vc-terminal $asset carries version '${shipped:-unknown}', not the pinned $version; refusing to install it."
    rm -rf "$work"
    return 1
  fi

  # Stage on the destination filesystem. A private directory prevents a stale
  # PID-named copy from being merged into the new signed bundle by ditto.
  stage_root="$(mktemp -d "$(dirname "$VCTERMINAL_APP")/.vc-terminal.install.XXXXXX")" || {
    rm -rf "$work"
    warn "Cannot stage vc-terminal in Applications; check permissions and retry Upgrade."
    return 1
  }
  staged="$stage_root/vc-terminal.app"
  if ! ditto "$app" "$staged" 2>/dev/null; then
    rm -rf "$stage_root" "$work"
    warn "Cannot write $(dirname "$VCTERMINAL_APP"); open the vc-terminal $version DMG from $repository/releases and drag the app into Applications."
    return 1
  fi
  rm -rf "$work"
  # macOS RENAME_EXCL refuses an existing destination atomically, including
  # an app created after the earlier existence check; mv could nest or replace.
  if ! "$FOUNDATIONS_PYTHON" -I - "$staged" "$VCTERMINAL_APP" <<'PY'
import ctypes
import os
import sys

libc = ctypes.CDLL(None, use_errno=True)
rename = libc.renamex_np
rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
rename.restype = ctypes.c_int
if rename(os.fsencode(sys.argv[1]), os.fsencode(sys.argv[2]), 0x00000004) != 0:
    raise SystemExit(os.strerror(ctypes.get_errno()))
PY
  then
    rm -rf "$stage_root"
    warn "Cannot place $VCTERMINAL_APP without replacing an existing app; inspect Applications and retry Upgrade."
    return 1
  fi
  rmdir "$stage_root" || true
  if ! probe="$(vcterminal_resolve)"; then
    warn "vc-terminal placed at $VCTERMINAL_APP, but the runtime does not admit it: $probe"
    return 1
  fi
  ok "Installed vc-terminal $version from $base/$asset: $VCTERMINAL_APP"
}


# ---------------------------------------------------------------------------
# Agent CLI installer
# ---------------------------------------------------------------------------

install_agents() {
  local entry binary package hint installed=0 total=0

  for entry in "${AGENT_PACKAGES[@]}"; do
    binary="${entry%%:*}"
    package="${entry#*:}"
    total=$((total + 1))

    if has_cmd "$binary"; then
      ok "$binary already installed: $(command -v "$binary")"
      installed=$((installed + 1))
      continue
    fi

    if (( CHECK_ONLY )); then
      info "Would install $binary via: npm install -g $package"
      continue
    fi

    install_from_npm "$package" "$binary" && installed=$((installed + 1))
  done

  for entry in "${AGENT_MANUAL_INSTALLS[@]}"; do
    binary="${entry%%|*}"
    hint="${entry#*|}"
    total=$((total + 1))

    if has_cmd "$binary"; then
      ok "$binary already installed: $(command -v "$binary")"
      installed=$((installed + 1))
      continue
    fi

    if (( CHECK_ONLY )); then
      info "Would verify $binary; install manually: $hint"
    else
      warn "$binary not installed. $hint"
    fi
  done

  if (( installed == total )); then
    ok "All agent CLIs installed ($installed/$total)"
    return 0
  else
    warn "Agent CLIs: $installed/$total installed"
    if (( CHECK_ONLY )); then
      info "Check-only mode: missing agent CLIs are reported but do not fail the run"
      return 0
    fi
    return 1
  fi
}

# ---------------------------------------------------------------------------
# prview installer
# ---------------------------------------------------------------------------

prview_release_target() {
  case "$(detect_os)-$(detect_arch)" in
    macos-aarch64) printf 'aarch64-apple-darwin\n' ;;
    linux-x86_64)  printf 'x86_64-unknown-linux-gnu\n' ;;
    linux-aarch64) printf 'aarch64-unknown-linux-musl\n' ;;
    *) return 1 ;;
  esac
}

sha256_of() {
  if has_cmd shasum; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    sha256sum "$1" | awk '{print $1}'
  fi
}

# The latest GitHub release asset for this host, checked against the release's
# own SHA256SUMS and, on macOS, against the Developer ID team that signs every
# published prview. Lands in the launcher bin, which agents already search.
install_prview() {
  if binary_runs prview; then
    ok "prview already installed: $(command -v prview)"
    return 0
  fi

  local target asset
  if ! target="$(prview_release_target)"; then
    warn "prview publishes no GitHub release asset for $(detect_os)/$(detect_arch) ($PRVIEW_REPO)."
    return 1
  fi
  asset="prview-${target}.tar.gz"

  if (( CHECK_ONLY )); then
    info "Would install prview from GitHub releases: $PRVIEW_RELEASE_BASE/$asset -> $LAUNCHER_PREFIX/prview"
    return 0
  fi

  if [[ -e "$LAUNCHER_PREFIX/prview" || -L "$LAUNCHER_PREFIX/prview" ]]; then
    warn "$LAUNCHER_PREFIX/prview exists but does not run; not overwriting another install."
    return 1
  fi
  has_cmd curl || { warn "curl is required to download prview."; return 1; }
  local work expected observed version
  work="$(mktemp -d "${TMPDIR:-/tmp}/vibecrafted-prview.XXXXXX")" || return 1
  if ! fetch_release_file "$PRVIEW_RELEASE_BASE/$asset" "$work/$asset" \
    || ! fetch_release_file "$PRVIEW_RELEASE_BASE/SHA256SUMS" "$work/SHA256SUMS"; then
    warn "Could not download $asset from $PRVIEW_RELEASE_BASE."
    rm -rf "$work"
    return 1
  fi
  expected="$(awk -v asset="$asset" '$2 == asset || $2 == "*" asset {print $1}' "$work/SHA256SUMS")"
  observed="$(sha256_of "$work/$asset")"
  if [[ -z "$expected" || "$expected" != "$observed" ]]; then
    warn "prview $asset does not match the release SHA256SUMS; refusing to install it."
    rm -rf "$work"
    return 1
  fi
  if ! tar -xzf "$work/$asset" -C "$work" || [[ ! -f "$work/prview" ]]; then
    warn "prview $asset carries no prview binary."
    rm -rf "$work"
    return 1
  fi
  if [[ "$(detect_os)" == "macos" ]]; then
    local signature
    signature="$(codesign -dv "$work/prview" 2>&1 || true)"
    if ! grep -qx "TeamIdentifier=$PUBLISHER_MACOS_TEAM_ID" <<<"$signature"; then
      warn "prview $asset is not signed by Developer ID team $PUBLISHER_MACOS_TEAM_ID; refusing to install it."
      rm -rf "$work"
      return 1
    fi
  fi
  mkdir -p "$LAUNCHER_PREFIX"
  install -m 0755 "$work/prview" "$LAUNCHER_PREFIX/prview"
  rm -rf "$work"
  if ! version="$("$LAUNCHER_PREFIX/prview" --version 2>/dev/null)"; then
    warn "prview installed at $LAUNCHER_PREFIX/prview does not run."
    return 1
  fi
  ok "Installed $version from GitHub releases: $LAUNCHER_PREFIX/prview"
}

# ---------------------------------------------------------------------------
# Microsandbox installer hint
# ---------------------------------------------------------------------------

install_sandbox() {
  if binary_runs msbserver; then
    ok "msbserver already installed: $(command -v msbserver)"
    return 0
  fi

  local os arch source_root microsandbox_dir answer
  os="$(detect_os)"
  arch="$(detect_arch)"
  source_root="$(_realpath_quiet "$SOURCE_DIR/../experimental/microsandbox" 2>/dev/null || true)"
  microsandbox_dir="${MICROSANDBOX_SOURCE:-$source_root}"

  case "$os" in
    linux|macos) ;;
    *)
      warn "microsandbox is not supported on $os"
      return 1
      ;;
  esac

  if [[ "$os" == "linux" && ! -e /dev/kvm ]]; then
    warn "libkrun requires KVM on Linux; /dev/kvm is missing."
    return 1
  fi

  if (( CHECK_ONLY )); then
    info "Would install microsandbox runtime for ${os}/${arch}"
    info "  Source: ${microsandbox_dir:-<set MICROSANDBOX_SOURCE>}"
    return 0
  fi

  if is_interactive; then
    printf '\n'
    info "Detected libkrun-capable platform candidate (${os}/${arch})."
    printf '  Install microsandbox runtime from %s? (y/N): ' "${microsandbox_dir:-MICROSANDBOX_SOURCE}"
    read -r answer
    [[ "$answer" == "y" || "$answer" == "Y" ]] || {
      warn "Skipping optional microsandbox runtime."
      return 0
    }
  else
    warn "Skipping optional microsandbox runtime in non-interactive mode."
    warn "Run: cd ${microsandbox_dir:-/path/to/microsandbox} && make build"
    return 0
  fi

  [[ -n "$microsandbox_dir" && -f "$microsandbox_dir/Makefile" ]] || {
    warn "microsandbox source not found. Set MICROSANDBOX_SOURCE and rerun."
    return 1
  }
  make -C "$microsandbox_dir" build
}

# ---------------------------------------------------------------------------
# iTerm2 / locterm AutoLaunch plugin (macOS, opt-in)
# ---------------------------------------------------------------------------

iterm2_app_present() {
  [[ "$(detect_os)" == "macos" ]] || return 1
  local candidate
  for candidate in \
    "/Applications/iTerm.app" \
    "/Applications/locterm.app" \
    "$HOME/Applications/iTerm.app" \
    "$HOME/Applications/locterm.app"; do
    [[ -d "$candidate" ]] && return 0
  done
  return 1
}

install_iterm2_integration() {
  if ! iterm2_app_present; then
    info "iTerm2 / locterm not detected — skipping vibecrafted plugin install"
    return 0
  fi

  if (( CHECK_ONLY )); then
    info "Would install vibecrafted iTerm2 / locterm AutoLaunch plugin"
    return 0
  fi

  local answer
  if is_interactive; then
    printf '\n'
    info "Detected iTerm2 (or locterm) — install vibecrafted plugin? (y/N): "
    read -r answer
    case "${answer:-}" in
      [yY]|[yY][eE][sS]) ;;
      *)
        warn "Skipping vibecrafted iTerm2 plugin (run later: python -m vibecrafted_iterm2.install_autolaunch)"
        return 0
        ;;
    esac
  else
    warn "Skipping iTerm2 plugin install in non-interactive mode."
    warn "Run later: python -m vibecrafted_iterm2.install_autolaunch"
    return 0
  fi

  # The iTerm2 plugin is OPT-IN and OPTIONAL — its failure must NEVER abort the
  # whole install (it used to: a bare system python3 lacks vibecrafted_iterm2 and
  # returning 1 killed `make install-all` with Error 1). Prefer the installed
  # uv-tool entry point, then the uv-tool venv python, then PATH python; warn on
  # failure but always return 0.
  if command -v vibecrafted-iterm2-autolaunch >/dev/null 2>&1; then
    vibecrafted-iterm2-autolaunch --force \
      || warn "vibecrafted iTerm2 plugin install failed (non-fatal); rerun: vibecrafted-iterm2-autolaunch --force"
    return 0
  fi

  local python_bin=""
  local candidate
  for candidate in \
    "${VIBECRAFTED_PYTHON:-}" \
    "${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools/vibecrafted-iterm2/bin/python3" \
    "$(command -v python3 || true)" \
    "$(command -v python || true)"; do
    [[ -n "$candidate" && -x "$candidate" ]] && { python_bin="$candidate"; break; }
  done
  if [[ -z "$python_bin" ]]; then
    warn "no python on PATH — skipping vibecrafted iTerm2 plugin (non-fatal)"
    return 0
  fi

  "$python_bin" -m vibecrafted_iterm2.install_autolaunch --force \
    || warn "vibecrafted iTerm2 plugin install failed (non-fatal); rerun: vibecrafted-iterm2-autolaunch --force"
  return 0
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

usage() {
  cat <<EOF
Usage: install-foundations.sh [options] [targets...]

Targets:
  loctree         Install loctree + loctree-mcp from npm when missing
  aicx            Install aicx / aicx-mcp from npm when missing
  vc-frame        Install vc-frame from its pinned GitHub release when missing, then check the cockpit
                  (off macOS a Runtime Pack's own launcher is the frame it carries)
  vc-terminal     Place vc-terminal.app from its pinned GitHub release when missing (macOS)
  prview          Install prview from its GitHub release when missing
  screenscribe    Install screenscribe from PyPI through uv (fetched when missing) or pipx
  sandbox         Optional microsandbox/libkrun runtime
  iterm2-plugin   vibecrafted iTerm2 / locterm AutoLaunch plugin (macOS, opt-in)
  (no target)     Install missing required foundations from their channels

Options:
  --all        Install all foundations (including optional)
  --check      Dry-run: show what would be installed
  --prefix DIR Install framework-owned runtime binaries to DIR (default: $PREFIX)
  --help       Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --all)       INSTALL_ALL=1 ;;
    --check)     CHECK_ONLY=1 ;;
    --prefix)    shift; PREFIX="${1:?Missing prefix value}" ;;
    --help|-h)   usage; exit 0 ;;
    loctree)     TARGETS+=("loctree") ;;
    aicx)        TARGETS+=("aicx") ;;
    vc-frame)    TARGETS+=("vc-frame") ;;
    vc-terminal) TARGETS+=("vc-terminal") ;;
    agents)      TARGETS+=("agents"); AGENTS_REQUIRED=1 ;;
    prview)      TARGETS+=("prview") ;;
    screenscribe) TARGETS+=("screenscribe") ;;
    sandbox)     TARGETS+=("sandbox") ;;
    iterm2-plugin) TARGETS+=("iterm2-plugin") ;;
    *)           die "Unknown argument: $1" ;;
  esac
  shift
done

enforce_runtime_root_contract || exit 1

# Default: install required foundations
if (( ${#TARGETS[@]} == 0 )); then
  TARGETS=("loctree" "aicx" "vc-frame" "agents")
  if (( INSTALL_ALL )); then
    TARGETS+=("prview" "sandbox")
  fi
  # On macOS the runtime opens its sessions in vc-terminal.app, and users
  # always get the optional iTerm2 plugin prompt; that install function is a
  # no-op in non-interactive shells.
  if [[ "$(detect_os)" == "macos" ]]; then
    TARGETS+=("vc-terminal" "iterm2-plugin")
  fi
fi

printf '\n\033[1m  Foundation Installer\033[0m\n' >&2
printf '  ─────────────────────\n' >&2
printf '  Runtime bin:  %s\n' "$PREFIX" >&2
printf '  Launcher bin: %s\n\n' "$LAUNCHER_PREFIX" >&2

# Product foundations are externally channeled; a missing binary fails the
# install. REQUIRE_FOUNDATIONS=0 waives only non-terminal/frame targets.
foundation_channel_fail() {
  local name="$1"
  if (( CHECK_ONLY )); then
    warn "$name missing — --check reports only; a real install fails here."
  elif [[ "$name" == "vc-frame" || "$name" == "vc-terminal" ]]; then
    # S2 cannot be waived: the carrier must not publish without its products.
    local detail="${FOUNDATION_LAST_WARNING:-Cannot provision $name; check filesystem permissions and the pinned release.}"
    detail="${detail//$'\n'/ }"
    printf '%s Resolve this refusal and retry Upgrade.\n' "$detail" >&2
    exit 1
  elif [[ "$REQUIRE_FOUNDATIONS" == "0" ]]; then
    warn "$name unavailable — REQUIRE_FOUNDATIONS=0 waives the product spine for this run; install it from its channel later."
  else
    note_required_failure "$name"
  fi
}

exit_code=0
for target in "${TARGETS[@]}"; do
  FOUNDATION_LAST_WARNING=""
  case "$target" in
    loctree)  install_loctree  || foundation_channel_fail loctree ;;
    aicx)     install_aicx     || foundation_channel_fail aicx ;;
    vc-frame) install_vcframe  || foundation_channel_fail vc-frame ;;
    vc-terminal) install_vcterminal || foundation_channel_fail vc-terminal ;;
    agents)
      if ! install_agents; then
        if (( AGENTS_REQUIRED )); then
          note_required_failure agents
        else
          warn "agent CLIs incomplete — optional, install later: vibecrafted doctor"
        fi
      fi
      ;;
    prview)  install_prview  || foundation_channel_fail prview ;;
    screenscribe) install_screenscribe || foundation_channel_fail screenscribe ;;
    sandbox) install_sandbox || exit_code=1 ;;
    iterm2-plugin) install_iterm2_integration || exit_code=1 ;;
  esac
  echo
done

# Python ``vc-*`` launchers are owned exclusively by ``uv tool install`` in
# Makefile::install-tools-held. Copying the checkout's ``bin/vc-*`` files here
# used to follow ~/.local/bin symlinks and overwrite the uv console scripts in
# place, replacing their venv shebang with ``#!/usr/bin/env python3``.
if (( exit_code == 0 )) && (( !CHECK_ONLY )); then
  printf '\033[1mFoundation install complete.\033[0m\n'
  # Remind about PATH
  case ":$PATH:" in
    *":$LAUNCHER_PREFIX:"*) ;;
    *)
      printf '\n\033[33mAdd to your shell profile:\033[0m\n'
      # This value is literal source or output for a later shell, awk, or Xcode evaluator; expanding
      # its dollar expressions in the producing shell would change the emitted contract.
      # shellcheck disable=SC2016
      printf '  export PATH="%s:$PATH"\n\n' "$LAUNCHER_PREFIX"
      ;;
  esac
fi

emit_required_failure_names
exit $exit_code
