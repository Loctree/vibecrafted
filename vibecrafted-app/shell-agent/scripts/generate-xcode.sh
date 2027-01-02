#!/usr/bin/env bash
# Generate Vibecrafted.xcodeproj via XcodeGen.
# Links GhosttyKit.xcframework (from sibling vc_ donor or
# VC_GHOSTTY_KIT_XCFRAMEWORK) ONLY when explicitly opted in via
# VC_ENABLE_GHOSTTY_KIT=1 or VC_REQUIRE_GHOSTTY_KIT=1 (and not disabled via
# VC_DISABLE_GHOSTTY_KIT=1), keeping default and stable builds 100% standalone.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SHELL_AGENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
APP_DIR="${SHELL_AGENT_DIR}/app"

resolve_ghostty_kit() {
  if [[ -n "${VC_GHOSTTY_KIT_XCFRAMEWORK:-}" ]]; then
    if [[ -d "${VC_GHOSTTY_KIT_XCFRAMEWORK}" ]]; then
      printf '%s\n' "$(cd "${VC_GHOSTTY_KIT_XCFRAMEWORK}" && pwd)"
      return 0
    fi
    echo "ERROR: VC_GHOSTTY_KIT_XCFRAMEWORK does not exist: ${VC_GHOSTTY_KIT_XCFRAMEWORK}" >&2
    return 1
  fi

  local direct_sibling="${SHELL_AGENT_DIR}/../../../vc_/macos/GhosttyKit.xcframework"
  if [[ -d "${direct_sibling}" ]]; then
    printf '%s\n' "$(cd "${direct_sibling}" && pwd)"
    return 0
  fi

  local git_common_dir=""
  git_common_dir="$(git -C "${SHELL_AGENT_DIR}" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
  if [[ -n "${git_common_dir}" ]]; then
    local common_sibling="${git_common_dir}/../../vc_/macos/GhosttyKit.xcframework"
    if [[ -d "${common_sibling}" ]]; then
      printf '%s\n' "$(cd "${common_sibling}" && pwd)"
      return 0
    fi
  fi

  return 1
}

if [[ "${VC_DISABLE_GHOSTTY_KIT:-0}" == "1" && "${VC_REQUIRE_GHOSTTY_KIT:-0}" == "1" ]]; then
  echo "ERROR: Conflicting flags: VC_DISABLE_GHOSTTY_KIT=1 and VC_REQUIRE_GHOSTTY_KIT=1." >&2
  exit 1
fi

GHOSTTY_OPT_IN=0
if [[ "${VC_ENABLE_GHOSTTY_KIT:-0}" == "1" || "${VC_REQUIRE_GHOSTTY_KIT:-0}" == "1" ]]; then
  GHOSTTY_OPT_IN=1
fi

GHOSTTY_KIT=""
if [[ "${VC_DISABLE_GHOSTTY_KIT:-0}" != "1" && "${GHOSTTY_OPT_IN}" == "1" ]]; then
  GHOSTTY_KIT="$(resolve_ghostty_kit || true)"
fi

if [[ -z "${GHOSTTY_KIT}" ]]; then
  if [[ "${VC_REQUIRE_GHOSTTY_KIT:-0}" == "1" ]]; then
    echo "ERROR: Nightly requires GhosttyKit.xcframework. Set VC_GHOSTTY_KIT_XCFRAMEWORK." >&2
    exit 1
  fi
  if [[ "${1:-}" == "--resources" ]]; then
    echo "XcodeGen: skipping Ghostty resources (GhosttyKit disabled or opt-in not enabled)"
    exit 0
  fi
  if [[ "${VC_DISABLE_GHOSTTY_KIT:-0}" == "1" ]]; then
    echo "XcodeGen: generating Vibecrafted.xcodeproj (web-fallback mode; GhosttyKit disabled)"
  elif [[ "${GHOSTTY_OPT_IN}" == "0" ]]; then
    echo "XcodeGen: generating Vibecrafted.xcodeproj (web-fallback mode; GhosttyKit opt-in not enabled)"
  else
    echo "XcodeGen: generating Vibecrafted.xcodeproj (web-fallback mode; GhosttyKit.xcframework not present)"
  fi
  (cd "${APP_DIR}" && xcodegen generate)
  exit 0
fi

echo "XcodeGen: linking native Metal GhosttyKit.xcframework from ${GHOSTTY_KIT}"
# The archive embeds Metal shaders. Its terminfo and shell integration
# live alongside the donor build and must retain their relative layout.
if [[ "${1:-}" == "--resources" ]]; then
  share="$GHOSTTY_KIT/../../zig-out/share"
  themes="${APP_DIR}/Vibecrafted/CommandDeck/Themes"
  missing=""
  if [[ ! -d "$share/ghostty/shell-integration" ]]; then
    missing="$share/ghostty/shell-integration"
  elif [[ ! -f "$share/terminfo/78/xterm-ghostty" ]]; then
    missing="$share/terminfo/78/xterm-ghostty"
  fi
  if [[ -n "$missing" ]]; then
    if [[ "${VC_REQUIRE_GHOSTTY_KIT:-0}" == "1" ]]; then
      echo "ERROR: Nightly missing required Ghostty resource: $missing" >&2
      exit 1
    fi
    echo "Ghostty resources unavailable, skipping optional copy"
    exit 0
  fi
  if [[ ! -d "$themes" ]]; then
    echo "ERROR: Nightly missing required Ghostty theme directory: $themes" >&2
    exit 1
  fi
  ditto "$share/terminfo" "$2/terminfo"
  ditto "$share/ghostty/shell-integration" "$2/ghostty/shell-integration"
  ditto "$themes" "$2/ghostty/themes"
  find "$2/terminfo" "$2/ghostty/shell-integration" "$2/ghostty/themes" -name .DS_Store -type f -delete
  exit 0
fi
mkdir -p "${SHELL_AGENT_DIR}/build"
SPEC_DIR="$(mktemp -d "${SHELL_AGENT_DIR}/build/xcodegen.XXXXXX")"
TMP_SPEC="${SPEC_DIR}/project.yml"
trap 'rm -f "${TMP_SPEC}"; rmdir "${SPEC_DIR}"' EXIT

python3 - "${APP_DIR}/project.yml" "${GHOSTTY_KIT}" "${TMP_SPEC}" <<'PY'
import json
import sys
from pathlib import Path

base_path, ghostty_kit, out_path = sys.argv[1], sys.argv[2], sys.argv[3]
text = Path(base_path).read_text(encoding="utf-8")

ldflags_anchor = '          - "UserNotifications"\n'
ldflags_addition = (
    '          - "UserNotifications"\n'
    '          - "-lc++"\n'
    '          - "-framework"\n'
    '          - "Metal"\n'
    '          - "-framework"\n'
    '          - "QuartzCore"\n'
    '          - "-framework"\n'
    '          - "CoreText"\n'
    '          - "-framework"\n'
    '          - "CoreVideo"\n'
    '          - "-framework"\n'
    '          - "IOSurface"\n'
    '          - "-framework"\n'
    '          - "UniformTypeIdentifiers"\n'
)
assert ldflags_anchor in text, "OTHER_LDFLAGS anchor missing in project.yml"
text = text.replace(ldflags_anchor, ldflags_addition, 1)

deps_anchor = (
    "      - framework: ../../target/release/libvibecrafted_shell_ffi.dylib\n"
    "        embed: true\n"
    "        link: true\n"
)
deps_addition = (
    deps_anchor
    + f"      - framework: {json.dumps(ghostty_kit)}\n"
    + "        embed: false\n"
    + "        link: true\n"
)
assert deps_anchor in text, "dependencies anchor missing in project.yml"
text = text.replace(deps_anchor, deps_addition, 1)

Path(out_path).write_text(text, encoding="utf-8")
PY

xcodegen generate --spec "${TMP_SPEC}" --project-root "${APP_DIR}" --project "${APP_DIR}"
