#!/usr/bin/env bash
# Select a host Python >= 3.11 that is safe to bake into a long-lived service.
#
# The Vibecrafted runtime python door (marker `# vibecrafted-runtime-python-door`,
# shipped as config/runtime-pin/bin/python3 and copied into vc-terminal/bin)
# only works when VIBECRAFTED_PYTHON is set. launchd and systemd do not set that
# variable. An installer that runs inside a Vibecrafted session must not write
# the door into a LaunchAgent or unit file: the door answers while the pin is
# present, then crash-loops forever once the service starts outside the runtime.
#
# Prefer absolute host interpreters that need no Vibecrafted environment. Refuse
# instead of installing a service that can only fail.
#
# Sourced by kimi-monitor/install.sh and agy-monitor/install.sh.

vibecrafted_is_runtime_python_door() {
    local candidate="${1:-}"
    local _shebang="" mark=""
    [[ -n "$candidate" && -f "$candidate" && -x "$candidate" ]] || return 1
    # Match the door's own self-check: second line is the marker.
    {
        IFS= read -r _shebang
        IFS= read -r mark
    } <"$candidate" 2>/dev/null || return 1
    [[ "$mark" == "# vibecrafted-runtime-python-door" ]]
}

vibecrafted_absolute_executable() {
    local candidate="${1:-}"
    local dir base
    [[ -n "$candidate" ]] || return 1
    if [[ "$candidate" != /* ]]; then
        candidate="$(command -v "$candidate" 2>/dev/null || true)"
    fi
    [[ -n "$candidate" && -x "$candidate" ]] || return 1
    dir="$(cd "$(dirname "$candidate")" 2>/dev/null && pwd -P)" || return 1
    base="$(basename "$candidate")"
    [[ -n "$dir" && -x "$dir/$base" ]] || return 1
    printf '%s\n' "$dir/$base"
}

vibecrafted_python_supports_tomllib() {
    local candidate="${1:-}"
    [[ -n "$candidate" && -x "$candidate" ]] || return 1
    # Never exec a door: even with a pin it would look healthy and then poison
    # the service definition.
    if vibecrafted_is_runtime_python_door "$candidate"; then
        return 1
    fi
    "$candidate" -c 'import sys, tomllib; assert sys.version_info >= (3, 11)' 2>/dev/null
}

# Print one absolute host python3 path, or return 1 with a message on stderr.
vibecrafted_select_host_python3() {
    local cand abs
    local -a candidates=()
    local -a seen=()

    _push_candidate() {
        local value="${1:-}"
        local item
        [[ -n "$value" ]] || return 0
        for item in "${seen[@]+"${seen[@]}"}"; do
            [[ "$item" == "$value" ]] && return 0
        done
        seen+=("$value")
        candidates+=("$value")
    }

    # Absolute host paths first so a door sitting first on PATH cannot win.
    _push_candidate "/opt/homebrew/bin/python3"
    _push_candidate "/usr/local/bin/python3"
    for ver in 3.14 3.13 3.12 3.11; do
        _push_candidate "/opt/homebrew/bin/python${ver}"
        _push_candidate "/usr/local/bin/python${ver}"
    done
    # PATH lookups last; still skip doors and shims that resolve to doors.
    for ver in 3.14 3.13 3.12 3.11; do
        _push_candidate "$(command -v "python${ver}" 2>/dev/null || true)"
    done
    _push_candidate "$(command -v python3 2>/dev/null || true)"
    _push_candidate "$(command -v python 2>/dev/null || true)"
    _push_candidate "/usr/bin/python3"

    for cand in "${candidates[@]}"; do
        abs="$(vibecrafted_absolute_executable "$cand" 2>/dev/null || true)"
        [[ -n "$abs" ]] || continue
        if vibecrafted_is_runtime_python_door "$abs"; then
            continue
        fi
        if vibecrafted_python_supports_tomllib "$abs"; then
            printf '%s\n' "$abs"
            return 0
        fi
    done

    printf '%s\n' \
        "No host Python >= 3.11 with tomllib is available for a long-lived service." \
        "The Vibecrafted runtime python door is not a host interpreter and must not be installed into launchd/systemd." \
        "Install Python 3.11+ (for example: brew install python3) and re-run this installer." >&2
    return 1
}
