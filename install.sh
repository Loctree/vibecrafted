#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF_USAGE'
Usage: install.sh [--gui] [--yes] [--resolve-preference <keep-current|use-incoming>] [--runtime <horse>] [--ref <branch>] [--archive-url <url> | --archive-file <path>] [--runtime-pack-url <url> | --runtime-pack-file <path>] [--tools-dir <dir>] [make-target]

Verify a local 𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. source snapshot, then run the transactional installer
from that private candidate. The installer publishes into $HOME/.local/share/vibecrafted/tools.

Use `--gui` when you want the browser-based guided installer.
Use `--yes` to skip the attended bootstrap confirmation prompt.
Use `--resolve-preference <keep-current|use-incoming>` (or `VIBECRAFTED_PREFERENCE_CHOICE`) to resolve conflicting preference files without prompting.
Use `--runtime <horse>` to install and activate a lab runtime: wezterm, vc-apprt, locterm, microsandbox, or none.
`--archive-url` and `--archive-file` require the closed
`source-provenance.json` carrier. Create local archives with
`scripts/distribution_manifest.py archive`: for a Git checkout, that writer
proves every included byte against the claimed commit before writing the carrier.
Run from an unpacked portable tarball (`bash vibecrafted-<version>/install.sh`),
the bootstrap installs that local copy under the same carrier preflight as
`--archive-file`, without a channel lookup; `--ref`, `--archive-url` or
`--archive-file` select another source explicitly.
Non-interactive runs without `--gui` bypass the browser and call the compact installer directly.
CLI installs show progress and a final result. Detailed diagnostics append to
${VIBECRAFTED_HOME:-$HOME/.vibecrafted}/install.log (private, credentials redacted).
Use VERBOSE=1 for additional diagnostics on the terminal.

Examples:
  curl -fsSL https://vibecrafted.io/install.sh | bash
  curl -fsSL https://vibecrafted.io/install.sh | bash -s -- --gui
  curl -fsSL https://vibecrafted.io/install.sh | bash -s -- --yes
  curl -fsSL https://vibecrafted.io/install.sh | bash -s -- --runtime wezterm
  curl -fsSL https://vibecrafted.io/install.sh | bash -s -- --ref develop
  bash install.sh doctor
  bash install.sh --runtime locterm
  bash install.sh --archive-file /tmp/vibecrafted.tar.gz vibecrafted
  bash vibecrafted-<version>/install.sh
EOF_USAGE
}

# Every refusal must name its cause. The CLI view emits it once on stderr and
# points to the private durable log; redirected stdout remains readable progress.
bootstrap_error_reported=0
bootstrap_handoff=0
bootstrap_python_usable=0
tmpdir=""
installer_output=0
installer_log=""
installer_log_ready=0
installer_stderr_reader=""
installer_phase="preparing the installation"
installer_failure=""
installer_conflict_files=""
installer_next_hint=""
installer_capture_mirror=""
installer_attempt=""
installer_output_dir=""
installer_capture_index=0
installer_stdout_fd=""
installer_stderr_fd=""
installer_log_fd=""
installer_phase_number=""
installer_phase_settled=0
installer_progress_pid=""
installer_progress_fd=""
installer_progress_sequence=0
installer_progress_owner_depth="${BASH_SUBSHELL:-0}"

# The public bootstrap runs before a trusted Python exists on cold macOS.
# Keep its diagnostic boundary self-contained; never put credentials in the
# durable log or echo an unfiltered child diagnostic onto the terminal.
installer_redact() {
  awk -v prefix="${installer_attempt:-}" -v display="${1:-log}" \
    -v console="/dev/fd/${installer_stdout_fd:-1}" \
    -v mirror="${installer_capture_mirror:-}" '
  function literal(s, needle, replacement, p, out) {
    if (needle == "") return s
    out = ""
    while ((p = index(s, needle)) > 0) {
      out = out substr(s, 1, p - 1) replacement
      s = substr(s, p + length(needle))
    }
    return out s
  }
  function values(s, p, n, tail, out, replacement, q) {
    out = ""
    while (match(tolower(s), /([a-z_][a-z0-9_-]*)?(token|secret|password|api[_-]?key|authorization|credential|private[_-]?key|access[_-]?key)[a-z0-9_-]*[\\"]*[ \t]*[:=][ \t]*/)) {
      p = RSTART + RLENGTH - 1
      tail = substr(s, p + 1)
      q = substr(tail, 1, 1)
      if (q == "\"" && match(tail, /^"([^"\\]|\\.)*"/)) n = RLENGTH
      else if (match(tolower(tail), /^(bearer|basic)[ \t]+[^[:space:],;}]+/)) n = RLENGTH
      else if (match(tail, /^[^[:space:],;}]+/)) n = RLENGTH
      else n = 0
      replacement = (q == "\"" || substr(s, p, 1) == ":") ? "\"[redacted]\"" : "[redacted]"
      out = out substr(s, 1, p) replacement
      s = substr(tail, n + 1)
      if (n == 0) return out s
    }
    return out s
  }
  function urls(s, out, before, scheme) {
    out = ""
    while (match(s, /[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^\/[:space:]@]+@/)) {
      before = substr(s, RSTART, RLENGTH)
      scheme = substr(before, 1, index(before, "://") + 2)
      out = out substr(s, 1, RSTART - 1) scheme "[redacted]@"
      s = substr(s, RSTART + RLENGTH)
    }
    return out s
  }
  function flags(s, out, p, tail, n) {
    out = ""
    while (match(tolower(s), /--(token|secret|password|api[_-]?key|authorization|credential)[ \t]+/)) {
      p = RSTART + RLENGTH - 1
      tail = substr(s, p + 1)
      if (substr(tail, 1, 1) == "\"" && match(tail, /^"([^"\\]|\\.)*"/)) n = RLENGTH
      else if (match(tail, /^[^[:space:]]+/)) n = RLENGTH
      else n = 0
      out = out substr(s, 1, p) "[redacted]"
      s = substr(tail, n + 1)
      if (n == 0) return out s
    }
    return out s
  }
  BEGIN {
    esc = sprintf("%c", 27)
    for (name in ENVIRON)
      if (tolower(name) ~ /(^|[_-])(token|secret|password|api[_-]?key|authorization|credential|private[_-]?key|access[_-]?key)([_-]|$)/ && ENVIRON[name] != "")
        secrets[++count] = ENVIRON[name]
  }
  {
    line = $0
    gsub(esc "\\[[0-?]*[ -/]*[@-~]", "", line)
    gsub(/[[:cntrl:]]/, "", line)
    for (i = 1; i <= count; i++) line = literal(line, secrets[i], "[redacted]")
    if (line ~ /-----BEGIN.*PRIVATE KEY-----/) private_key = 1
    if (private_key) {
      if (line ~ /-----END.*PRIVATE KEY-----/) private_key = 0
      line = "[redacted private key]"
    }
    line = urls(line)
    line = flags(values(line))
    if (display == "display") print line
    else {
      print "[" prefix "] " line
      if (mirror != "") print line >> mirror
      if (display == "verbose") print line > console
    }
    fflush()
  }'
}

installer_log_line() {
  [[ "$installer_log_ready" == "1" ]] || return 0
  if [[ -e "/dev/fd/$installer_log_fd" ]]; then
    printf '%s\n' "$*" | installer_redact >&"$installer_log_fd" || true
  else
    # Captured shell functions run with saved console/log descriptors closed,
    # just like external children. Their diagnostics use the capture stream.
    printf '%s\n' "$*"
  fi
}

installer_line() {
  local resume=0
  if [[ -n "$installer_progress_pid" && "${BASH_SUBSHELL:-0}" == "$installer_progress_owner_depth" ]]; then
    installer_progress_stop "·"
    resume=1
  fi
  printf '%s\n' "$*" | installer_redact display
  [[ ! -e "/dev/fd/$installer_log_fd" ]] || installer_log_line "$*"
  if [[ "$resume" == "1" ]]; then installer_progress_start || true; fi
}

# Both ends open before the presenter forks; only descriptors survive unlink.
# shellcheck disable=SC2094
installer_progress_start() {
  local pipe reader
  [[ "${BASH_SUBSHELL:-0}" == "$installer_progress_owner_depth" \
     && "$installer_output" == "1" && "${VERBOSE:-0}" != "1" \
     && -n "$installer_phase_number" && "$installer_phase_number" != "3" \
     && -t "$installer_stdout_fd" ]] || return 1
  command -v mkfifo >/dev/null 2>&1 || return 1
  installer_progress_sequence=$((installer_progress_sequence + 1))
  pipe="$installer_output_dir/progress-$installer_progress_sequence.pipe"
  installer_progress_fd="$(installer_free_fd)" || return 1
  if ! mkfifo "$pipe"; then installer_progress_fd=""; return 1; fi
  if ! eval "exec $installer_progress_fd<>\"\$pipe\""; then
    rm -f "$pipe"
    installer_progress_fd=""
    return 1
  fi
  # Open the reader while our RW descriptor is still held. Opening it only
  # after fork can block forever if an immediate stop closes the writer first.
  reader="$(installer_free_fd)" || reader=""
  if [[ -z "$reader" ]] || ! eval "exec $reader<\"\$pipe\""; then
    eval "exec $installer_progress_fd>&-"
    rm -f "$pipe"
    installer_progress_fd=""
    return 1
  fi
  (
    # The reader never retains its writer. Stop/EOF needs no filesystem write
    # or signal; the script stdin stays free for curl|bash and consent.
    eval "exec $installer_progress_fd>&- $reader<&-"
    frames=(⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏ ⠋)
    index=0
    while kill -0 "$$" 2>/dev/null; do
      message=waiting
      if IFS= read -r -t 1 message; then break; else read_status=$?; fi
      # Bash 3.2 returns1 on timeout without assigning; EOF clears the value.
      # Newer Bash returns>128 on timeout. Both stop promptly on EOF.
      [[ "$read_status" -gt 128 || "$message" == "waiting" ]] || break
      printf '\r  %s [%s/3] %s…' "${frames[index]}" "$installer_phase_number" "$installer_phase" >&"$installer_stdout_fd" || break
      index=$(((index + 1) % ${#frames[@]}))
    done
  ) <&"$reader" &
  installer_progress_pid="$!"
  eval "exec $reader<&-"
  rm -f "$pipe"
  printf '\r  ⠋ [%s/3] %s…' "$installer_phase_number" "$installer_phase" >&"$installer_stdout_fd" || true
}

installer_progress_stop() {
  [[ "${BASH_SUBSHELL:-0}" == "$installer_progress_owner_depth" \
     && -n "$installer_progress_pid" ]] || return 0
  printf '\n' >&"$installer_progress_fd" || true
  eval "exec $installer_progress_fd>&-"
  wait "$installer_progress_pid" || true
  installer_progress_pid=""
  installer_progress_fd=""
  printf '\r  %s [%s/3] %s  \n' "$1" "$installer_phase_number" "$installer_phase" >&"$installer_stdout_fd" || true
}

installer_phase_finish() {
  [[ -n "$installer_phase_number" && "$installer_phase_settled" == "0" ]] || return 0
  if [[ -n "$installer_progress_pid" ]]; then
    installer_progress_stop "$1"
  else
    installer_line "  $1 [$installer_phase_number/3] $installer_phase"
  fi
  installer_phase_settled=1
  installer_log_line "phase $installer_phase_number $1: $installer_phase"
}

installer_stage() {
  [[ "$installer_phase" != "$2" ]] || return 0
  installer_phase_finish "✓"
  installer_phase_number="$1"
  installer_phase_settled=0
  installer_phase="$2"
  if [[ "$1" == "3" ]]; then
    installer_phase_finish "✓"
  elif installer_progress_start; then
    installer_log_line "  [$1/3] $2…"
  else
    installer_line "  · [$1/3] $2…"
  fi
}

installer_free_fd() {
  local fd
  for ((fd=20; fd<256; fd++)); do
    if [[ ! -e "/dev/fd/$fd" ]]; then printf '%s\n' "$fd"; return 0; fi
  done
  return 1
}

installer_collect() {
  local reader="$1" size
  size="$(stat -Lc %s "/dev/fd/$reader" 2>/dev/null || stat -Lf %z "/dev/fd/$reader")" || return 1
  [[ "$size" != "0" ]] || return 0
  # A snapshot bound prevents a detached writer from extending this read forever.
  head -c "$size" <&"$reader" | installer_redact "${2:-log}" >&"$installer_log_fd"
}

installer_capture() {
  local status=0 mode="log" spool writer reader
  if [[ "$installer_output" != "1" ]]; then
    if [[ -n "$installer_capture_mirror" ]]; then
      "$@" >"$installer_capture_mirror" 2>&1 || status=$?
      return "$status"
    fi
    "$@"
    return $?
  fi
  [[ "${VERBOSE:-0}" != "1" ]] || mode="verbose"
  installer_capture_index=$((installer_capture_index + 1))
  spool="$installer_output_dir/command-$installer_capture_index"
  (umask 077; : >"$spool") || die "Cannot prepare private installer diagnostics"
  writer="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  # Only internally selected numeric descriptors enter eval; paths/argv remain
  # quoted variable expansions. Bash 3.2 has no exec {fd} allocation syntax.
  eval "exec $writer>>\"\$spool\""
  reader="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  eval "exec $reader<\"\$spool\""
  rm -f "$spool"
  # Permanent exec redirections in this child shell avoid Bash 3.2 saving
  # temporary function descriptors that descendants could inherit.
  (
    exec 1>&"$writer" 2>&1
    eval "exec $installer_stdout_fd>&- $installer_stderr_fd>&- $installer_log_fd>&- $installer_stderr_reader>&- $writer>&- $reader>&- ${installer_progress_fd:+$installer_progress_fd>&-}"
    "$@"
  ) || status=$?
  eval "exec $writer>&-"
  if ! installer_collect "$reader" "$mode"; then
    installer_failure="Cannot preserve installer diagnostics; completed steps may remain"
    [[ "$status" != "0" ]] || status=1
  fi
  eval "exec $reader<&-"
  return "$status"
}

installer_output_start() {
  local log_home="${VIBECRAFTED_HOME:-$HOME/.vibecrafted}" links tool
  # Interactive GUI/TUI and explicit diagnostic make targets retain their own
  # transport. The common public Mac/non-TTY install gets this presentation.
  [[ "$use_gui" != "1" ]] || return 0
  case "$target" in vibecrafted|install|install-auto|install-source) ;; *) return 0 ;; esac
  if [[ "$target" == "vibecrafted" ]] && is_interactive_session \
      && [[ "$PLATFORM_OS" != "macos" || "$channel_mode" != "1" ]]; then return 0; fi
  for tool in awk mkdir stat chmod mktemp head date rm; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      printf 'Installer details unavailable: missing %s; prerequisite checks will continue.\n' "$tool" >&2
      return 0
    fi
  done
  [[ ! -L "$log_home" ]] || die "Installer log directory is a symlink: $log_home"
  (umask 077; mkdir -p "$log_home") || die "Cannot create installer log directory: $log_home"
  [[ -d "$log_home" && -O "$log_home" ]] || die "Installer log directory is not owned by this user: $log_home"
  installer_log="$log_home/install.log"
  if [[ ! -e "$installer_log" && ! -L "$installer_log" ]]; then
    (umask 077; set -C; : > "$installer_log") || die "Cannot create private installer log: $installer_log"
  fi
  [[ -f "$installer_log" && ! -L "$installer_log" && -O "$installer_log" ]] \
    || die "Installer log is not an owned regular file: $installer_log"
  links="$(stat -c %h "$installer_log" 2>/dev/null || stat -f %l "$installer_log")"
  [[ "$links" == "1" ]] || die "Installer log has multiple hard links: $installer_log"
  chmod 600 "$installer_log" || die "Cannot make installer log private: $installer_log"
  installer_stdout_fd="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  eval "exec $installer_stdout_fd>&1"
  installer_stderr_fd="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  eval "exec $installer_stderr_fd>&2"
  installer_log_fd="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  eval "exec $installer_log_fd>>\"\$installer_log\""
  installer_output_dir="$(umask 077; mktemp -d "$log_home/.install-output.XXXXXX")" \
    || die "Cannot prepare private installer diagnostics"
  (umask 077; : >"$installer_output_dir/stderr") || die "Cannot prepare private installer diagnostics"
  installer_stderr_reader="$(installer_free_fd)" || die "Cannot allocate installer diagnostics"
  eval "exec $installer_stderr_reader<\"\$installer_output_dir/stderr\""
  installer_log_ready=1
  installer_output=1
  installer_attempt="install-$(date -u '+%Y%m%dT%H%M%SZ')-$$"
  export VIBECRAFTED_INSTALL_LOG_CAPTURED=1
  installer_log_line "begin · $(uname -s) $(uname -m)"
  # Capture bootstrap stderr too: App mounting happens before candidate handoff.
  exec 2>>"$installer_output_dir/stderr"
  rm -f "$installer_output_dir/stderr"
  installer_line "Vibecrafted installer"
  installer_line "  Platform: $(uname -s) $(uname -m)"
  installer_line "  Details: $installer_log"
  installer_stage 1 "Download and verify the release"
}

# Called by the EXIT trap through on_bootstrap_exit.
# shellcheck disable=SC2317,SC2329
installer_last_diagnostic() {
  # A refusal can occur before the interpreter is admitted. Diagnostic output
  # must never execute bytes rejected by the canonical bootstrap checks.
  [[ "$bootstrap_python_usable" == "1" ]] || return 0
  "$bootstrap_python" -I -S - "$installer_log" "$installer_attempt" <<'PY_INSTALL_DIAGNOSTIC'
import json
import re
import sys

prefix = "[" + sys.argv[2] + "] "
error_pattern = re.compile(
    r"error|fail|refus|missing|cannot|permission|mismatch|invalid|unsafe|integrity|unavailable|denied|corrupt|ambiguous",
    re.I,
)
exc_prefix = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|SystemExit):\s+"
)
last = ""
collecting = False
in_restore = False
with open(sys.argv[1], encoding="utf-8", errors="replace") as stream:
    for line in stream:
        if not line.startswith(prefix):
            continue
        raw = line[len(prefix):].rstrip("\r\n")
        text = raw.strip()
        if not text:
            collecting = False
            continue
        if text.startswith("app-restore · "):
            collecting = False
            in_restore = False
            continue
        if text.startswith("▸ Restoring previous Vibecrafted.app after "):
            collecting = False
            if last:
                in_restore = True
            continue
        if in_restore:
            continue
        if text.startswith("{"):
            collecting = False
            try:
                record = json.loads(text)
            except ValueError:
                continue
            if isinstance(record, dict) and str(record.get("schema", "")).startswith("vibecrafted."):
                if record.get("schema") == "vibecrafted.preference-conflict.v1":
                    message = record.get("message")
                    files = [
                        str(item.get("path", "")).strip()
                        for item in (record.get("files") or [])
                        if isinstance(item, dict) and item.get("path")
                    ]
                    if isinstance(message, str) and message:
                        last = message + (f" ({', '.join(files)})" if files else "")
                else:
                    reason = record.get("reason") or record.get("message")
                    if isinstance(reason, str) and reason:
                        last = reason
        elif collecting and raw[:1] in (" ", "\t"):
            if not re.match(r'^File "', text) and not re.fullmatch(r"[\^~]+", text):
                if len(last) < 600:
                    last = f"{last.rstrip(':').rstrip()} · {text}"
        elif error_pattern.search(text) and not re.match(r'^File "', text):
            last = exc_prefix.sub("", text)
            collecting = True
        else:
            collecting = False
if last:
    print(last[:600])
PY_INSTALL_DIAGNOSTIC
}

report_error() {
  installer_failure="$*"
  if [[ "$installer_output" == "1" ]]; then
    installer_log_line "$*"
    bootstrap_error_reported=1
    return 0
  fi
  printf '%s\n' "$@" >&2
  bootstrap_error_reported=1
}

die() {
  report_error "Error: $*"
  exit 1
}

# Last-resort net: any exit that is neither a success, a named refusal nor the
# candidate installer's own verdict still says that the bootstrap stopped.
# This cleanup function is registered through a signal/EXIT trap; static call reachability cannot
# see its runtime invocation, which releases the installer-owned resources.
# shellcheck disable=SC2317,SC2329
on_bootstrap_exit() {
  local status=$?
  local detail="" cause=""
  if [[ "$installer_output" != "1" && -n "$tmpdir" ]]; then
    rm -rf -- "$tmpdir" || true
  fi
  if [[ "$installer_output" == "1" ]]; then
    exec 2>&"$installer_stderr_fd"
    if ! installer_collect "$installer_stderr_reader"; then
      installer_failure="Cannot preserve installer diagnostics; completed steps may remain"
      [[ "$status" != "0" ]] || status=1
    fi
    eval "exec $installer_stderr_reader<&-"
    if [[ "$status" != "0" ]]; then
      installer_phase_finish "✗"
    elif [[ "$bootstrap_handoff" != "1" ]]; then
      installer_progress_stop "·"
    fi
    if [[ "$status" == "0" && "$bootstrap_handoff" == "1" ]]; then
      installer_stage 3 "Complete"
      installer_line "  ✓ Installed Vibecrafted ${_installed_version:-release}"
      installer_line "    Start: vibecrafted"
    elif [[ "$status" != "0" ]]; then
      detail="$installer_failure"
      cause="$(installer_last_diagnostic)" || cause=""
      if [[ -z "$detail" ]]; then detail="$cause"; cause=""; fi
      [[ "$cause" != "$detail" ]] || cause=""
      {
        printf '\n✗ Installation stopped at: %s (exit %s).\n' "$installer_phase" "$status"
        [[ -z "$detail" ]] || printf '  %s\n' "$detail"
        if [[ -n "$installer_conflict_files" ]]; then
          printf '  Conflicting files:\n'
          while IFS= read -r _conflict_line; do
            [[ -z "$_conflict_line" ]] || printf '    - %s\n' "$_conflict_line"
          done <<< "$installer_conflict_files"
        fi
        [[ -z "$cause" ]] || printf '  Cause: %s\n' "$cause"
        if [[ -n "$installer_next_hint" ]]; then
          printf '  Next: %s\n' "$installer_next_hint"
        elif [[ "$status" == "130" || "$status" == "143" ]]; then
          printf '  Next: rerun the installer when ready; completed steps may remain.\n'
        elif [[ "$detail" == *"refusing to replace a newer active runtime"* || "$cause" == *"refusing to replace a newer active runtime"* ]]; then
          if [[ "${app_tx_ran:-0}" == "1" && "${app_tx_restore_state:-}" == "restored_with_warning" ]]; then
            printf '  Next: your active runtime was left unchanged and the previous %s was restored, although a post-restore bookkeeping step failed (exit %s). Install a newer Vibecrafted release or wait for this channel to publish a newer version.\n' "${PAIRED_APP_ROOT:-Vibecrafted.app}" "${app_tx_restore_exit:-unknown}"
          elif [[ "${app_tx_ran:-0}" == "1" && ( "${app_tx_restore_state:-}" == "restored" || "${app_tx_restored:-0}" == "1" ) ]]; then
            printf '  Next: your active runtime was left unchanged and the previous Vibecrafted.app was restored. Install a newer Vibecrafted release or wait for this channel to publish a newer version.\n'
          elif [[ "${app_tx_ran:-0}" == "1" && "${app_tx_restore_state:-}" == "partial" ]]; then
            printf '  Next: your active runtime was left unchanged, but automatic restore of %s was interrupted mid-way (exit %s). Check the details log and install a newer Vibecrafted release to realign the App and runtime.\n' "${PAIRED_APP_ROOT:-Vibecrafted.app}" "${app_tx_restore_exit:-unknown}"
          elif [[ "${app_tx_ran:-0}" == "1" ]]; then
            printf '  Next: your active runtime was left unchanged, but %s was already updated and could not be automatically restored. Install a newer Vibecrafted release to realign the App and runtime.\n' "${PAIRED_APP_ROOT:-Vibecrafted.app}"
          else
            printf '  Next: nothing was changed because your active runtime is already newer than this release. Install a newer Vibecrafted release or wait for this channel to publish a newer version.\n'
          fi
        else
          printf '  Next: correct the reported issue, then retry the same installer.\n'
        fi
        printf '  Details: %s\n' "$installer_log"
      } | installer_redact display >&"$installer_stderr_fd"
      installer_log_line "stopped · phase=$installer_phase · exit=$status"
    fi
    # Cold macOS uses Python from the authenticated staged App. Keep it alive
    # through diagnostic extraction, then release the private candidate.
    if [[ -n "$tmpdir" ]]; then
      rm -rf -- "$tmpdir" 2>&1 | installer_redact >&"$installer_log_fd" || true
    fi
    installer_log_line "end · exit=$status"
    rm -rf -- "$installer_output_dir" || true
    eval "exec $installer_stdout_fd>&- $installer_stderr_fd>&- $installer_log_fd>&-"
    trap - EXIT
    exit "$status"
  fi
  if [[ "$status" != "0" && "$bootstrap_error_reported" == "0" \
        && "$bootstrap_handoff" == "0" ]]; then
    if [[ "$status" == "130" ]]; then
      report_error "Interrupted; completed steps may remain. Rerun the installer when ready."
    else
      report_error "Error: the bootstrap stopped unexpectedly (exit $status) before naming the failure; rerun with VERBOSE=1 and report the last lines above."
    fi
  fi
}
trap on_bootstrap_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

info() {
  if [[ "$installer_output" == "1" ]]; then
    if [[ "${VERBOSE:-0}" == "1" ]]; then installer_line "$*"
    else
      case "$*" in
        *'[warn]'*) installer_line "  ! $*" ;;
        *) installer_log_line "$*" ;;
      esac
    fi
    return 0
  fi
  printf '%s\n' "$*"
}

# Default CLI output is bounded progress. Detail lines go to the private log;
# VERBOSE=1 also shows them on the terminal after credential redaction.
vinfo() {
  if [[ "$installer_output" == "1" ]]; then
    if [[ "${VERBOSE:-0}" == "1" ]]; then installer_line "$*"
    else installer_log_line "$*"; fi
    return 0
  fi
  if [[ "${VERBOSE:-0}" == "1" ]]; then
    printf '%s\n' "$*"
  fi
}

# -----------------------------------------------------------------------------
# Platform detection (Plan 03 — cross-platform install)
#
# detect_platform sets PLATFORM_OS to one of: macos, linux, wsl, unsupported.
# detect_linux_distro sets LINUX_DISTRO_ID (e.g. debian, ubuntu, arch, fedora)
# and LINUX_PKG_MGR (apt, dnf, pacman, "") based on /etc/os-release. Both are
# safe to call multiple times. On macOS, the linux helpers are no-ops.
#
# The detection layer is informational only — it does NOT change the staged
# install layout. macOS path (`$HOME/.vibecrafted`) and Linux/WSL path are
# the same; only the pre-flight hints (which package manager to suggest)
# differ. WSL is treated as Linux for runtime; the WSL banner only changes
# the user-facing message.
# -----------------------------------------------------------------------------

PLATFORM_OS=""
LINUX_DISTRO_ID=""
LINUX_PKG_MGR=""

detect_platform() {
  case "$(uname -s)" in
    Darwin*)
      PLATFORM_OS="macos"
      ;;
    Linux*)
      # WSL: kernel release contains 'microsoft' or '/proc/version' mentions it.
      if grep -qiE 'microsoft|wsl' /proc/sys/kernel/osrelease 2>/dev/null \
         || grep -qiE 'microsoft|wsl' /proc/version 2>/dev/null; then
        PLATFORM_OS="wsl"
      else
        PLATFORM_OS="linux"
      fi
      ;;
    MINGW*|MSYS*|CYGWIN*)
      PLATFORM_OS="unsupported"
      ;;
    *)
      PLATFORM_OS="unsupported"
      ;;
  esac
}

detect_linux_distro() {
  LINUX_DISTRO_ID=""
  LINUX_PKG_MGR=""
  [[ "$PLATFORM_OS" == "linux" || "$PLATFORM_OS" == "wsl" ]] || return 0
  if [[ -r /etc/os-release ]]; then
    LINUX_DISTRO_ID="$(. /etc/os-release && printf '%s' "${ID:-}")"
  fi
  case "$LINUX_DISTRO_ID" in
    debian|ubuntu|linuxmint|pop|raspbian)
      LINUX_PKG_MGR="apt"
      ;;
    fedora|rhel|centos|rocky|almalinux)
      LINUX_PKG_MGR="dnf"
      ;;
    arch|manjaro|endeavouros)
      LINUX_PKG_MGR="pacman"
      ;;
    *)
      LINUX_PKG_MGR=""
      ;;
  esac
}

# Map CLI tool names to distro package names where they diverge (Debian's
# `make` lives in build-essential, not a standalone `make` on minimal images).
preflight_pkg_names() {
  local tool pkg joined=""
  for tool in "$@"; do
    pkg="$tool"
    case "$LINUX_PKG_MGR:$tool" in
      apt:make) pkg=build-essential ;;
    esac
    # Each package once, space-separated: no array (macOS bash 3.2 calls an
    # empty one unbound under set -u) and no IFS change.
    case " $joined " in
      *" $pkg "*) ;;
      *) joined="${joined:+$joined }$pkg" ;;
    esac
  done
  printf '%s' "$joined"
}

# preflight_pkg_hint emits a copy-pasteable install command for the named
# missing tools, scoped to the detected Linux package manager. macOS path
# uses brew. On unknown distros, emit a generic message. Idempotent and
# silent under non-Linux/macOS hosts.
preflight_pkg_hint() {
  local packages
  packages="$(preflight_pkg_names "$@")"
  case "$PLATFORM_OS" in
    macos)
      printf '  hint: brew install %s\n' "$packages" >&2
      ;;
    linux|wsl)
      case "$LINUX_PKG_MGR" in
        apt)
          printf '  hint: sudo apt-get update && sudo apt-get install -y %s\n' "$packages" >&2
          ;;
        dnf)
          printf '  hint: sudo dnf install -y %s\n' "$packages" >&2
          ;;
        pacman)
          printf '  hint: sudo pacman -S --noconfirm %s\n' "$packages" >&2
          ;;
        *)
          printf '  hint: install %s via your distro package manager\n' "$packages" >&2
          ;;
      esac
      ;;
    *)
      printf '  hint: install %s for your platform\n' "$packages" >&2
      ;;
  esac
}

# Name the operator's options when the channel manifest omits a Runtime Pack for
# this host. The production channel never compiles a pack on the machine.
runtime_pack_unavailable_message() {
  local platform="$1"
  cat <<EOF
Error: No prebuilt Runtime Pack available for $platform on channel $ref.
  The production channel does not build a Runtime Pack on your machine.
  Options:
    1) Wait for $platform to be published in https://vibecrafted.io/channel/${ref}.json
    2) Install from a verified portable source tarball instead (needs make on this host):
         bash install.sh --archive-file /path/to/vibecrafted-…-portable.tar.gz
EOF
}

platform_banner() {
  case "$PLATFORM_OS" in
    macos)
      info "Platform: macOS ($(uname -m))"
      ;;
    linux)
      if [[ -n "$LINUX_DISTRO_ID" ]]; then
        info "Platform: Linux / $LINUX_DISTRO_ID ($(uname -m))"
      else
        info "Platform: Linux / generic ($(uname -m))"
      fi
      ;;
    wsl)
      if [[ -n "$LINUX_DISTRO_ID" ]]; then
        info "Platform: WSL / $LINUX_DISTRO_ID ($(uname -m))"
      else
        info "Platform: WSL / generic ($(uname -m))"
      fi
      ;;
    *)
      info "Platform: $(uname -s) (unsupported — best-effort only)"
      ;;
  esac
}

extract_tarball() {
  local archive="$1"
  local destination="$2"
  # The archive preflight admits only canonical 0755 directories, 0644/0755
  # files, and 0777 symlinks. Preserve those verified modes explicitly: a
  # hardened operator umask (for example 077) must not make our own extracted
  # tree fail the post-extraction identity check.
  local tar_args=(-xzf "$archive" -C "$destination" -p)

  # Release archives can carry macOS LIBARCHIVE/PAX xattrs. GNU tar prints a
  # wall of harmless "unknown keyword" warnings on Linux unless we quiet them.
  if tar --warning=no-unknown-keyword -tf "$archive" >/dev/null 2>&1; then
    tar --warning=no-unknown-keyword "${tar_args[@]}"
  else
    COPYFILE_DISABLE=1 tar "${tar_args[@]}"
  fi
}

# The archive's Python is candidate input, not a verifier.  Keep the integrity
# implementation in this bootstrap and run it before importing or executing a
# single archive-supplied byte.  The receipt returned by `archive` stays in shell
# memory while the candidate helper runs, so that helper cannot rewrite its
# expected digest before the final `tree` check.
bootstrap_integrity_preflight() {
  local operation="$1"
  shift
  "$bootstrap_python" -I -S - "$operation" "$@" <<'PY_BOOTSTRAP_INTEGRITY'
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import stat
import struct
import sys
import tarfile
from pathlib import Path, PurePosixPath


SOURCE_PROVENANCE_FILE = "source-provenance.json"
SOURCE_PROVENANCE_SCHEMA = "vibecrafted.source-provenance.v2"
TREE_SCHEMA = "vibecrafted.distribution-tree.v1"
TREE_ALGORITHM = "sha256"
TREE_DOMAIN = b"vibecrafted.distribution-tree.v1\0"
OWNER_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
TREE_SHA_RE = re.compile(r"[0-9a-f]{64}")
ROOT_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")

REQUIRED_FILES = frozenset(
    {
        "VERSION",
        "LICENSE",
        "README.md",
        "Makefile",
        "install.sh",
        "install.ps1",
        "install.toml",
        "scripts/distribution_manifest.py",
        "scripts/build-linux-arm64-runtime-pack.sh",
        "scripts/build-linux-runtime-pack.sh",
        "scripts/build-windows-x64-runtime-pack.ps1",
        "scripts/install-runtime-pack.ps1",
        "scripts/package-runtime-pack.ps1",
        "scripts/installer_brand.py",
        "scripts/install-foundations.sh",
        "scripts/lib/runtime-roots.sh",
        "scripts/lib/app-main-identity.py",
        "scripts/vetcoders_install.py",
        "scripts/vibecrafted",
        "scripts/verify-vibecrafted-product.sh",
        "vibecrafted-core/pyproject.toml",
        "vibecrafted-core/vibecrafted_core/VERSION",
        "vibecrafted-core/vibecrafted_core/deck/vibecrafted",
        "vibecrafted-core/vibecrafted_core/product_contract.py",
        "vibecrafted-core/vibecrafted_core/walkaround_runner.py",
        "vibecrafted-core/vibecrafted_core/schemas/unified_product.schema.v1.json",
        "vibecrafted-core/vibecrafted_core/trust/release-policy.v1.json",
        "vibecrafted-core/vibecrafted_core/trust/vibecrafted-signing-v1.pub",
        "vibecrafted-mcp/pyproject.toml",
        "plugins/iterm2/pyproject.toml",
        "vibecrafted-app/Cargo.toml",
        "vibecrafted-app/Cargo.lock",
        "vibecrafted-server/Cargo.toml",
        "vibecrafted-server/Cargo.lock",
        "vibecrafted-vm/RuntimePack.Containerfile",
        "vibecrafted-vm/runtime-entry.sh",
        "vibecrafted-vm/runtime-provider-lock.json",
    }
)
REQUIRED_DIRECTORIES = frozenset(
    {
        "bin",
        "config",
        "docs",
        "plugins",
        "scripts/installer",
        "templates",
        "tools",
        "vibecrafted-app",
        "vibecrafted-core/vibecrafted_core/runtime",
        "vibecrafted-core/vibecrafted_core/skills",
        "vibecrafted-mcp",
        "vibecrafted-server",
        "vibecrafted-vm",
        "workflows",
    }
)
REQUIRED_SURFACE_FILES = frozenset(
    {
        "bin/vc-workflow",
        "config/README.md",
        "docs/INSTALL.md",
        "plugins/iterm2/README.md",
        "scripts/installer/pyproject.toml",
        "templates/hooks/install.sh",
        "tools/README.md",
        "vibecrafted-app/Cargo.toml",
        "vibecrafted-core/vibecrafted_core/runtime/README.md",
        "vibecrafted-core/vibecrafted_core/skills/LIVING_TREE_RULE.md",
        "vibecrafted-mcp/pyproject.toml",
        "vibecrafted-server/Cargo.toml",
        "vibecrafted-vm/Containerfile",
        "workflows/MARBLES.md",
    }
)
ALLOWED_TOP_LEVEL = frozenset(
    {
        "VERSION",
        "LICENSE",
        "README.md",
        "CHANGELOG.md",
        "SECURITY.md",
        "Makefile",
        "install.sh",
        "install.ps1",
        "install.toml",
        "runtime-manifest.json",
        SOURCE_PROVENANCE_FILE,
        "pyproject.toml",
        "plugin.json",
        "bin",
        "config",
        "docs",
        "plugins",
        "runtime",
        "scripts",
        "templates",
        "tools",
        "vibecrafted-app",
        "vibecrafted-core",
        "vibecrafted-mcp",
        "vibecrafted-server",
        "vibecrafted-vm",
        "workflows",
    }
)
FORBIDDEN_COMPONENTS = frozenset(
    {
        ".DS_Store",
        ".backup",
        ".build",
        ".cache",
        ".circleci",
        ".coverage",
        ".devcontainer",
        ".dockerignore",
        ".env",
        ".git",
        ".github",
        ".gitignore",
        ".gitlab",
        ".junie",
        ".legacy-state-agency",
        ".loctignore",
        ".loctree",
        ".mypy_cache",
        ".netrc",
        ".next",
        ".prettierignore",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "AGENTS.md",
        "Cargo.lock",
        "CONTRIBUTING.md",
        "DerivedData",
        "Pipfile.lock",
        "__pycache__",
        "__tests__",
        "build",
        "coverage.xml",
        "credentials.json",
        "dist",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "node_modules",
        "package-lock.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "reports",
        "secrets.json",
        "target",
        "test",
        "tests",
        "uv.lock",
        "yarn.lock",
    }
)
FORBIDDEN_SUFFIXES = (".pyc", ".pyo", ".swp", "~", ".pem", ".p12", ".pfx")
REQUIRED_LOCKFILES = frozenset(
    {"vibecrafted-app/Cargo.lock", "vibecrafted-server/Cargo.lock"}
)


class PreflightError(ValueError):
    pass


def fail(message: str) -> None:
    raise PreflightError(message)


def utf8(value: str, *, label: str) -> bytes:
    try:
        return value.encode("utf-8", "strict")
    except UnicodeError as exc:
        fail(f"{label} is not canonical UTF-8: {exc}")


def is_secret_env(component: str) -> bool:
    return component == ".env" or (
        component.startswith(".env.") and not component.endswith(".example")
    )


def validate_payload_path(relative: str) -> bytes:
    raw = utf8(relative, label="payload path")
    path = PurePosixPath(relative)
    if (
        not relative
        or relative.startswith("/")
        or relative.endswith("/")
        or path.as_posix() != relative
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        fail(f"unsafe or noncanonical payload path: {relative!r}")
    if path.parts[0] not in ALLOWED_TOP_LEVEL:
        fail(f"unexpected top-level path: {relative}")
    if relative not in REQUIRED_LOCKFILES and any(
        part in FORBIDDEN_COMPONENTS or is_secret_env(part) for part in path.parts
    ):
        fail(f"forbidden path: {relative}")
    if relative not in REQUIRED_LOCKFILES and path.name.endswith(FORBIDDEN_SUFFIXES):
        fail(f"forbidden path: {relative}")
    return raw


def validate_symlink_target(relative: str, target: str) -> bytes:
    raw = utf8(target, label=f"symlink target for {relative}")
    target_path = PurePosixPath(target)
    if (
        not target
        or target.startswith("/")
        or target_path.as_posix() != target
    ):
        fail(f"unsafe or noncanonical symlink: {relative} -> {target!r}")
    resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), target))
    if resolved == ".." or resolved.startswith("../") or resolved.startswith("/"):
        fail(f"symlink escapes payload: {relative} -> {target}")
    validate_payload_path(resolved)
    return raw


def validate_required_structure(kinds: dict[str, str]) -> None:
    missing_files = sorted(
        relative
        for relative in REQUIRED_FILES | REQUIRED_SURFACE_FILES
        if kinds.get(relative) != "file"
    )
    missing_directories = sorted(
        relative
        for relative in REQUIRED_DIRECTORIES
        if kinds.get(relative) != "directory"
    )
    errors = [
        *(f"missing required file: {relative}" for relative in missing_files),
        *(
            f"missing required directory: {relative}"
            for relative in missing_directories
        ),
    ]
    if errors:
        fail("; ".join(errors))


def validate_carrier(raw: bytes) -> dict[str, object]:
    if len(raw) > 64 * 1024:
        fail(f"{SOURCE_PROVENANCE_FILE} is unreasonably large")
    try:
        payload = json.loads(raw.decode("utf-8", "strict"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        fail(f"invalid {SOURCE_PROVENANCE_FILE}: {exc}")
    if not isinstance(payload, dict) or set(payload) != {
        "schema",
        "owner_repo",
        "source_revision",
        "payload",
    }:
        fail(f"{SOURCE_PROVENANCE_FILE} does not satisfy the closed v2 schema")
    nested = payload.get("payload")
    if not isinstance(nested, dict) or set(nested) != {
        "schema",
        "algorithm",
        "tree_sha256",
        "entry_count",
    }:
        fail(f"{SOURCE_PROVENANCE_FILE} does not satisfy the closed v2 schema")
    owner = payload.get("owner_repo")
    revision = payload.get("source_revision")
    tree_sha = nested.get("tree_sha256")
    entry_count = nested.get("entry_count")
    if (
        payload.get("schema") != SOURCE_PROVENANCE_SCHEMA
        or not isinstance(owner, str)
        or OWNER_REPO_RE.fullmatch(owner) is None
        or not isinstance(revision, str)
        or GIT_SHA_RE.fullmatch(revision) is None
        or nested.get("schema") != TREE_SCHEMA
        or nested.get("algorithm") != TREE_ALGORITHM
        or not isinstance(tree_sha, str)
        or TREE_SHA_RE.fullmatch(tree_sha) is None
        or isinstance(entry_count, bool)
        or not isinstance(entry_count, int)
        or entry_count < 1
    ):
        fail(f"{SOURCE_PROVENANCE_FILE} does not satisfy the closed v2 schema")
    canonical = (
        json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
    ).encode("ascii")
    if raw != canonical:
        fail(f"{SOURCE_PROVENANCE_FILE} is not canonical JSON")
    return payload


def update_tree_digest(
    entries: list[tuple[bytes, bytes, int, bytes]],
) -> tuple[str, int]:
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    digest.update(TREE_DOMAIN)
    digest.update(struct.pack(">Q", len(entries)))
    for raw_path, kind, mode, payload in entries:
        digest.update(kind)
        digest.update(struct.pack(">Q", len(raw_path)))
        digest.update(raw_path)
        digest.update(struct.pack(">I", mode))
        digest.update(struct.pack(">Q", len(payload)))
        digest.update(payload)
    return digest.hexdigest(), len(entries)


def assert_expected(
    raw_carrier: bytes,
    carrier: dict[str, object],
    entries: list[tuple[bytes, bytes, int, bytes]],
    expected: tuple[str, str, str, str, int] | None,
) -> tuple[str, int]:
    actual_tree, actual_count = update_tree_digest(entries)
    nested = carrier["payload"]
    assert isinstance(nested, dict)
    if actual_count != nested["entry_count"] or actual_tree != nested["tree_sha256"]:
        fail(
            "distribution tree digest mismatch: "
            f"expected {nested['tree_sha256']}/{nested['entry_count']}, "
            f"got {actual_tree}/{actual_count}"
        )
    if expected is not None:
        expected_carrier_sha, owner, revision, tree_sha, entry_count = expected
        actual_carrier_sha = hashlib.sha256(raw_carrier).hexdigest()
        if actual_carrier_sha != expected_carrier_sha:
            fail(f"{SOURCE_PROVENANCE_FILE} changed after archive preflight")
        if (
            carrier["owner_repo"] != owner
            or carrier["source_revision"] != revision
            or actual_tree != tree_sha
            or actual_count != entry_count
        ):
            fail("source-provenance v2 receipt changed after archive preflight")
    return actual_tree, actual_count


def archive_entries(archive_path: Path) -> tuple[str, bytes, dict[str, object], list[tuple[bytes, bytes, int, bytes]]]:
    records: dict[str, tuple[bytes, bytes, int, bytes]] = {}
    member_types: dict[str, str] = {}
    roots: set[str] = set()
    root_members = 0
    carrier_raw: bytes | None = None
    carrier: dict[str, object] | None = None
    try:
        with tarfile.open(archive_path, mode="r:*") as archive:
            for member in archive.getmembers():
                name = member.name
                utf8(name, label="archive member name")
                pure = PurePosixPath(name)
                if (
                    not name
                    or name.startswith("/")
                    or name.endswith("/")
                    or pure.as_posix() != name
                    or any(part in {"", ".", ".."} for part in pure.parts)
                ):
                    fail(f"unsafe or noncanonical archive member: {name!r}")
                root_name = pure.parts[0]
                if ROOT_NAME_RE.fullmatch(root_name) is None:
                    fail(f"unsafe or noncanonical archive root: {root_name!r}")
                roots.add(root_name)
                if len(pure.parts) == 1:
                    root_members += 1
                    if not member.isdir() or member.mode != 0o755:
                        fail("archive root must be one canonical 0755 directory")
                    continue
                relative = PurePosixPath(*pure.parts[1:]).as_posix()
                raw_path = validate_payload_path(relative)
                if relative in records or relative in member_types:
                    fail(f"duplicate archive member: {relative}")
                if member.islnk():
                    fail(f"hardlink archive member is forbidden: {relative}")
                if relative == SOURCE_PROVENANCE_FILE:
                    if not member.isreg() or member.mode != 0o644:
                        fail(f"{SOURCE_PROVENANCE_FILE} must be one canonical 0644 file")
                    source = archive.extractfile(member)
                    if source is None:
                        fail(f"cannot read {SOURCE_PROVENANCE_FILE}")
                    carrier_raw = source.read(64 * 1024 + 1)
                    if len(carrier_raw) != member.size:
                        fail(f"cannot read the complete {SOURCE_PROVENANCE_FILE}")
                    carrier = validate_carrier(carrier_raw)
                    member_types[relative] = "file"
                    continue
                if member.isdir():
                    if member.mode != 0o755 or member.size != 0:
                        fail(f"noncanonical directory member: {relative}")
                    records[relative] = (raw_path, b"d", 0o755, b"")
                    member_types[relative] = "directory"
                elif member.isreg():
                    if member.mode not in {0o644, 0o755}:
                        fail(f"noncanonical file mode: {relative}")
                    source = archive.extractfile(member)
                    if source is None:
                        fail(f"cannot read archive member: {relative}")
                    file_digest = hashlib.sha256()
                    consumed = 0
                    while consumed < member.size:
                        chunk = source.read(min(1024 * 1024, member.size - consumed))
                        if not chunk:
                            break
                        consumed += len(chunk)
                        file_digest.update(chunk)
                    if consumed != member.size or source.read(1):
                        fail(f"archive member size changed while reading: {relative}")
                    payload = struct.pack(">Q", member.size) + file_digest.digest()
                    records[relative] = (raw_path, b"f", member.mode, payload)
                    member_types[relative] = "file"
                elif member.issym():
                    if member.mode != 0o777 or member.size != 0:
                        fail(f"noncanonical symlink member: {relative}")
                    target = validate_symlink_target(relative, member.linkname)
                    records[relative] = (raw_path, b"l", 0o777, target)
                    member_types[relative] = "symlink"
                else:
                    fail(f"special archive member is forbidden: {relative}")
    except (OSError, tarfile.TarError) as exc:
        fail(f"cannot inspect archive: {exc}")

    if len(roots) != 1 or root_members != 1:
        fail("archive must contain exactly one explicit top-level root directory")
    if carrier_raw is None or carrier is None:
        fail(f"missing required {SOURCE_PROVENANCE_SCHEMA} carrier")
    validate_required_structure(member_types)
    for relative, kind in member_types.items():
        if relative == SOURCE_PROVENANCE_FILE:
            continue
        parent = PurePosixPath(relative).parent
        while parent != PurePosixPath("."):
            parent_name = parent.as_posix()
            if member_types.get(parent_name) != "directory":
                fail(f"archive member has a missing or non-directory parent: {relative}")
            parent = parent.parent
        parts = PurePosixPath(relative).parts
        for index in range(1, len(parts)):
            ancestor = PurePosixPath(*parts[:index]).as_posix()
            if member_types.get(ancestor) == "symlink":
                fail(f"archive member descends through symlink: {relative}")
    return roots.pop(), carrier_raw, carrier, list(records.values())


def stable_regular_file(path: Path) -> tuple[bytes, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        fail(f"cannot open regular file without following links: {path}: {exc}")
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            fail(f"hardlinked or non-regular file is forbidden: {path}")
        digest = hashlib.sha256()
        consumed = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            consumed += len(chunk)
            digest.update(chunk)
        after = os.fstat(descriptor)
        try:
            path_after = path.lstat()
        except OSError:
            fail(f"file path changed during integrity preflight: {path}")
        identity = lambda value: (
            value.st_dev,
            value.st_ino,
            value.st_mode,
            value.st_nlink,
            value.st_size,
            value.st_mtime_ns,
        )
        if (
            consumed != before.st_size
            or identity(before) != identity(after)
            or identity(after) != identity(path_after)
        ):
            fail(f"file changed during integrity preflight: {path}")
        return digest.digest(), after
    finally:
        os.close(descriptor)


def filesystem_entries(root: Path) -> tuple[bytes, dict[str, object], list[tuple[bytes, bytes, int, bytes]]]:
    try:
        root_meta = root.lstat()
    except OSError as exc:
        fail(f"cannot inspect extracted tree: {exc}")
    if not stat.S_ISDIR(root_meta.st_mode) or stat.S_IMODE(root_meta.st_mode) != 0o755:
        fail("extracted tree root must be one canonical 0755 directory")

    paths: list[tuple[str, Path]] = []

    def visit(directory: Path, prefix: PurePosixPath) -> None:
        try:
            children = list(os.scandir(directory))
        except OSError as exc:
            fail(f"cannot scan extracted tree: {directory}: {exc}")
        children.sort(key=lambda entry: utf8(entry.name, label="filesystem path"))
        for child in children:
            if child.name == ".DS_Store" and child.is_file(follow_symlinks=False):
                continue
            relative = PurePosixPath(prefix, child.name).as_posix()
            validate_payload_path(relative)
            path = Path(child.path)
            paths.append((relative, path))
            if child.is_dir(follow_symlinks=False):
                visit(path, PurePosixPath(relative))

    visit(root, PurePosixPath("."))
    carrier_paths = [path for relative, path in paths if relative == SOURCE_PROVENANCE_FILE]
    if len(carrier_paths) != 1:
        fail(f"expected exactly one {SOURCE_PROVENANCE_FILE}")
    carrier_digest, carrier_meta = stable_regular_file(carrier_paths[0])
    if stat.S_IMODE(carrier_meta.st_mode) != 0o644:
        fail(f"{SOURCE_PROVENANCE_FILE} must be one canonical 0644 file")
    carrier_raw = carrier_paths[0].read_bytes()
    if hashlib.sha256(carrier_raw).digest() != carrier_digest:
        fail(f"{SOURCE_PROVENANCE_FILE} changed during integrity preflight")
    carrier = validate_carrier(carrier_raw)

    records: list[tuple[bytes, bytes, int, bytes]] = []
    kinds: dict[str, str] = {SOURCE_PROVENANCE_FILE: "file"}
    for relative, path in paths:
        if relative == SOURCE_PROVENANCE_FILE:
            continue
        raw_path = validate_payload_path(relative)
        metadata = path.lstat()
        mode = stat.S_IMODE(metadata.st_mode)
        if stat.S_ISLNK(metadata.st_mode):
            before = metadata
            target = os.readlink(path)
            after = path.lstat()
            if (
                before.st_dev,
                before.st_ino,
                before.st_mode,
                before.st_size,
                before.st_mtime_ns,
            ) != (
                after.st_dev,
                after.st_ino,
                after.st_mode,
                after.st_size,
                after.st_mtime_ns,
            ):
                fail(f"symlink changed during integrity preflight: {relative}")
            payload = validate_symlink_target(relative, target)
            records.append((raw_path, b"l", 0o777, payload))
            kinds[relative] = "symlink"
        elif stat.S_ISDIR(metadata.st_mode):
            if mode != 0o755:
                fail(f"noncanonical directory mode: {relative}")
            records.append((raw_path, b"d", 0o755, b""))
            kinds[relative] = "directory"
        elif stat.S_ISREG(metadata.st_mode):
            if mode not in {0o644, 0o755}:
                fail(f"noncanonical file mode: {relative}")
            file_digest, stable_meta = stable_regular_file(path)
            payload = struct.pack(">Q", stable_meta.st_size) + file_digest
            records.append((raw_path, b"f", mode, payload))
            kinds[relative] = "file"
        else:
            fail(f"special extracted path is forbidden: {relative}")
    validate_required_structure(kinds)
    return carrier_raw, carrier, records


def parse_expected(values: list[str]) -> tuple[str, str, str, str, int]:
    if len(values) != 5:
        fail("bootstrap receipt is incomplete")
    carrier_sha, owner, revision, tree_sha, raw_count = values
    if TREE_SHA_RE.fullmatch(carrier_sha) is None:
        fail("bootstrap carrier digest is invalid")
    if OWNER_REPO_RE.fullmatch(owner) is None or GIT_SHA_RE.fullmatch(revision) is None:
        fail("bootstrap source identity is invalid")
    if TREE_SHA_RE.fullmatch(tree_sha) is None or not raw_count.isascii() or not raw_count.isdigit():
        fail("bootstrap tree receipt is invalid")
    return carrier_sha, owner, revision, tree_sha, int(raw_count)


try:
    operation = sys.argv[1]
    if operation == "archive":
        if len(sys.argv) != 3:
            fail("archive preflight requires exactly one path")
        root_name, raw_carrier, carrier, records = archive_entries(Path(sys.argv[2]))
        actual_tree, actual_count = assert_expected(
            raw_carrier, carrier, records, expected=None
        )
        print(
            "\t".join(
                (
                    root_name,
                    hashlib.sha256(raw_carrier).hexdigest(),
                    str(carrier["owner_repo"]),
                    str(carrier["source_revision"]),
                    actual_tree,
                    str(actual_count),
                )
            )
        )
    elif operation == "tree":
        if len(sys.argv) != 8:
            fail("tree preflight requires one root and one complete receipt")
        raw_carrier, carrier, records = filesystem_entries(Path(sys.argv[2]))
        assert_expected(
            raw_carrier,
            carrier,
            records,
            expected=parse_expected(sys.argv[3:]),
        )
    else:
        fail(f"unknown bootstrap integrity operation: {operation}")
except (OSError, PreflightError) as exc:
    print(f"bootstrap integrity preflight: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY_BOOTSTRAP_INTEGRITY
}

snapshot_local_archive() {
  local source="$1"
  local destination="$2"
  "$bootstrap_python" -I -S - "$source" "$destination" <<'PY_BOOTSTRAP_SNAPSHOT'
import os
import stat
import sys

source, destination = sys.argv[1:]
flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
try:
    source_fd = os.open(source, flags)
    try:
        before = os.fstat(source_fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("source is not a regular file")
        destination_fd = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            consumed = 0
            while True:
                chunk = os.read(source_fd, 1024 * 1024)
                if not chunk:
                    break
                consumed += len(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(destination_fd, view)
                    view = view[written:]
            os.fsync(destination_fd)
        finally:
            os.close(destination_fd)
        after = os.fstat(source_fd)
        try:
            path_after = os.lstat(source)
        except OSError as exc:
            raise OSError("source path changed while making the private snapshot") from exc
        identity = lambda value: (
            value.st_dev,
            value.st_ino,
            value.st_mode,
            value.st_size,
            value.st_mtime_ns,
        )
        if (
            consumed != before.st_size
            or identity(before) != identity(after)
            or identity(after) != identity(path_after)
        ):
            raise OSError("source changed while making the private snapshot")
    finally:
        os.close(source_fd)
except OSError as exc:
    print(f"bootstrap archive snapshot: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY_BOOTSTRAP_SNAPSHOT
}


has_attended_tty() {
  if { exec 9<>/dev/tty; } 2>/dev/null; then
    exec 9>&- 9<&- || true
    return 0
  fi
  return 1
}

# >>> scripts/lib/runtime-roots.sh (verbatim copy — install.sh is the curl|bash bootstrap; parity test pins it)
is_interactive_session() {
  [[ -t 0 && -t 1 ]]
}

default_vibecrafted_home() {
  if [[ -n "${VIBECRAFTED_HOME:-}" ]]; then
    printf '%s\n' "$VIBECRAFTED_HOME"
    return
  fi
  printf '%s\n' "$HOME/.vibecrafted"
}

default_vibecrafted_runtime_home() {
  if [[ -n "${VIBECRAFTED_RUNTIME_HOME:-}" ]]; then
    printf '%s\n' "$VIBECRAFTED_RUNTIME_HOME"
    return
  fi
  if [[ -n "${XDG_DATA_HOME:-}" ]]; then
    printf '%s\n' "$XDG_DATA_HOME/vibecrafted"
    return
  fi
  printf '%s\n' "$HOME/.local/share/vibecrafted"
}

default_vibecrafted_tools_home() {
  if [[ -n "${VIBECRAFTED_TOOLS_HOME:-}" ]]; then
    printf '%s\n' "$VIBECRAFTED_TOOLS_HOME"
    return
  fi
  printf '%s/tools\n' "$(default_vibecrafted_runtime_home)"
}

default_vibecrafted_launcher_bin() {
  if [[ -n "${VIBECRAFTED_LAUNCHER_BIN:-}" ]]; then
    printf '%s\n' "$VIBECRAFTED_LAUNCHER_BIN"
    return
  fi
  printf '%s\n' "$HOME/.local/bin"
}

canonical_vibecrafted_home() {
  printf '%s\n' "$HOME/.vibecrafted"
}

canonical_vibecrafted_runtime_home() {
  printf '%s\n' "$HOME/.local/share/vibecrafted"
}

canonical_vibecrafted_launcher_bin() {
  printf '%s\n' "$HOME/.local/bin"
}

pause_runtime_contract_failure() {
  printf '  → fix: vibecrafted doctor --fix-legacy-bootstrap --fix-launchers\n' >&2
  if [[ "${VIBECRAFTED_INSTALL_NONINTERACTIVE:-0}" == "1" ]] || ! is_interactive_session; then
    return
  fi
  printf 'Press Enter to continue, or Ctrl-C to abort: ' >&2
  read -r _ || true
}

enforce_runtime_root_contract() {
  local expected_store expected_runtime expected_launcher
  local resolved_store resolved_runtime resolved_launcher
  local failed=0

  expected_store="$(canonical_vibecrafted_home)"
  expected_runtime="$(canonical_vibecrafted_runtime_home)"
  expected_launcher="$(canonical_vibecrafted_launcher_bin)"

  resolved_store="$(default_vibecrafted_home)"
  resolved_runtime="$(default_vibecrafted_runtime_home)"
  resolved_launcher="$(default_vibecrafted_launcher_bin)"

  if [[ "$resolved_store" != "$expected_store" ]]; then
    printf '✗ store root drift: %s ≠ %s\n' "$resolved_store" "$expected_store" >&2
    failed=1
  fi

  if [[ "$resolved_runtime" != "$expected_runtime" ]]; then
    printf '✗ runtime root drift: %s ≠ %s\n' "$resolved_runtime" "$expected_runtime" >&2
    failed=1
  fi

  if [[ "$resolved_launcher" != "$expected_launcher" ]]; then
    printf '✗ launcher root drift: %s ≠ %s\n' "$resolved_launcher" "$expected_launcher" >&2
    failed=1
  fi

  if [[ "$failed" == "1" ]]; then
    pause_runtime_contract_failure
    return 1
  fi

  return 0
}
# <<< scripts/lib/runtime-roots.sh

bootstrap_next_step() {
  if [[ "$target" == "vibecrafted" && "$use_gui" == "1" ]]; then
    printf '%s\n' "launch the guided installer UI"
    return
  fi

  if [[ "$target" == "vibecrafted" ]] && { ! is_interactive_session || [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" ]]; }; then
    printf '%s\n' "run the compact installer"
    return
  fi

  if [[ "$target" == "vibecrafted" ]]; then
    printf '%s\n' "run the terminal-native installer wizard"
    return
  fi

  printf "run make target '%s'\n" "$target"
}

prompt_attended_consent() {
  local source_description next_step response

  [[ "$auto_yes" == "1" ]] && return 0
  has_attended_tty || return 0
  installer_progress_stop "·"

  if [[ -n "$archive_file" ]]; then
    source_description="unpack"
  elif [[ -n "$local_carrier_dir" ]]; then
    source_description="local copy"
  else
    source_description="download"
  fi
  next_step="$(bootstrap_next_step)"

  {
    printf '\n'
    printf '⚒ 𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. → %s\n' "$current_link"
    printf '  %s · verify · transact · %s\n' "$source_description" "$next_step"
  } > /dev/tty

  while true; do
    printf 'Proceed? [y/N] ' > /dev/tty
    if ! IFS= read -r response < /dev/tty; then
      printf '\nCancelled.\n' > /dev/tty
      bootstrap_error_reported=1
      exit 1
    fi
    case "$response" in
      [yY]|[yY][eE][sS])
        printf '\n' > /dev/tty
        installer_progress_start || true
        return 0
        ;;
      ""|[nN]|[nN][oO])
        printf '\nCancelled.\n' > /dev/tty
        exit 0
        ;;
      *)
        printf 'Please answer yes or no.\n' > /dev/tty
        ;;
    esac
  done
}

vibecrafted_home="$(default_vibecrafted_home)"
export VIBECRAFTED_HOME="$vibecrafted_home"
vibecrafted_runtime_home="$(default_vibecrafted_runtime_home)"
export VIBECRAFTED_RUNTIME_HOME="$vibecrafted_runtime_home"
default_tools_dir="$(default_vibecrafted_tools_home)"
default_ref="${VIBECRAFTED_REF:-main}"

ref="$default_ref"
ref_explicit=0
# Captured at top level: inside a function, bash 5 reports the bash binary as
# BASH_SOURCE[0] for a script read from stdin (`curl | bash`); here it is empty.
bootstrap_script_path="${BASH_SOURCE[0]:-}"
local_carrier_dir=""
archive_url=""
archive_file=""
runtime_pack_url=""
runtime_pack_file=""
runtime_pack_explicit=0
tools_dir="$default_tools_dir"
target="vibecrafted"
use_gui=0
auto_yes=0
resolve_preference="${VIBECRAFTED_PREFERENCE_CHOICE:-}"
runtime="none"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --gui)
      use_gui=1
      ;;
    --yes|-y)
      auto_yes=1
      ;;
    --resolve-preference)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --resolve-preference"
      resolve_preference="$1"
      ;;
    --runtime)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --runtime"
      runtime="$1"
      ;;
    --ref)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --ref"
      ref="$1"
      ref_explicit=1
      ;;
    --archive-url)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --archive-url"
      archive_url="$1"
      ;;
    --archive-file)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --archive-file"
      archive_file="$1"
      ;;
    --runtime-pack-url)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --runtime-pack-url"
      runtime_pack_url="$1"
      runtime_pack_explicit=1
      ;;
    --runtime-pack-file)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --runtime-pack-file"
      runtime_pack_file="$1"
      runtime_pack_explicit=1
      ;;
    --tools-dir)
      shift
      [[ $# -gt 0 ]] || die "Missing value for --tools-dir"
      tools_dir="$1"
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      target="$1"
      ;;
  esac
  shift
done

case "$target" in
  vibecrafted)
    target="vibecrafted"
    ;;
esac

if [[ -n "$archive_url" && -n "$archive_file" ]]; then
  die "Use either --archive-url or --archive-file, not both"
fi
if [[ -n "$runtime_pack_url" && -n "$runtime_pack_file" ]]; then
  die "Use either --runtime-pack-url or --runtime-pack-file, not both"
fi

if [[ "$use_gui" == "1" && "$target" != "vibecrafted" ]]; then
  die "--gui can only be used with the default vibecrafted install target"
fi
if [[ -n "$resolve_preference" ]]; then
  case "$resolve_preference" in
    keep-current|use-incoming) ;;
    *) die "Unsupported --resolve-preference value '$resolve_preference' (expected keep-current or use-incoming)" ;;
  esac
fi

case "$runtime" in
  none|wezterm|vc-apprt|locterm|microsandbox)
    ;;
  vc_apprt|vc-)
    runtime="vc-apprt"
    ;;
  *)
    die "Unknown runtime horse: $runtime (expected wezterm, vc-apprt, locterm, microsandbox, none)"
    ;;
esac

enforce_runtime_root_contract \
  || die "Runtime roots drift from the canonical layout (details above)"

# A portable tarball unpacks into a directory whose install.sh sits next to the
# closed source-provenance.json carrier. `bash vibecrafted-<version>/install.sh`
# installs exactly that copy — held to the same preflight as --archive-file —
# instead of asking the remote channel for a different release. An explicit
# --ref/--archive-url/--archive-file still selects that source; `curl | bash`
# has no script path; an installed generation under the tools dir is not a
# portable carrier (`vibecrafted update` re-runs it with --ref).
detect_local_carrier() {
  local script_dir tools_physical
  [[ -z "$archive_url" && -z "$archive_file" && "$ref_explicit" == "0" ]] || return 0
  [[ -n "$bootstrap_script_path" && -f "$bootstrap_script_path" ]] || return 0
  script_dir="$(cd "$(dirname "$bootstrap_script_path")" 2>/dev/null && pwd -P)" || return 0
  [[ -f "$script_dir/source-provenance.json" && ! -L "$script_dir/source-provenance.json" ]] \
    || return 0
  tools_physical="$(cd "$tools_dir" 2>/dev/null && pwd -P)" || tools_physical=""
  if [[ -n "$tools_physical" && "$script_dir/" == "$tools_physical/"* ]]; then
    return 0
  fi
  local_carrier_dir="$script_dir"
}
detect_local_carrier

channel_mode=0
if [[ -z "$archive_url" && -z "$archive_file" && -z "$local_carrier_dir" ]]; then
  channel_mode=1
fi
detect_platform
detect_linux_distro

if [[ "$PLATFORM_OS" == "unsupported" ]]; then
  info ""
  info "𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. ships macOS, Linux and WSL2 paths."
  info "There is no native Windows build; on Windows the installer runs"
  info "inside WSL2. Install WSL2 once, then bootstrap inside it:"
  info "    wsl --install"
  info "    wsl bash -c 'curl -fsSL https://vibecrafted.io/install.sh | bash'"
  info "Full per-platform matrix: docs/INSTALL.md"
  die "Unsupported platform: $(uname -s). Re-run inside WSL2."
fi

case "$runtime:$PLATFORM_OS" in
  none:*|wezterm:macos|wezterm:linux|wezterm:wsl|vc-apprt:macos|vc-apprt:linux|locterm:macos|microsandbox:macos|microsandbox:linux)
    ;;
  locterm:*)
    die "locterm is macOS-only, try --runtime wezterm or --runtime microsandbox"
    ;;
  vc-apprt:*)
    die "vc-apprt supports macOS and Linux only, try --runtime wezterm"
    ;;
  microsandbox:*)
    die "microsandbox requires macOS HVF or Linux KVM, try --runtime wezterm"
    ;;
  *)
    die "Unsupported platform '$PLATFORM_OS' for runtime '$runtime'"
    ;;
esac

# Pre-flight tool check — ALL missing tools are reported at once with ONE
# copy-pasteable install hint for the detected platform. A stranger on a
# fresh machine must never pay one full rerun per missing tool (observed:
# make → rerun → python3 → rerun → git discovered mid-install at phase 4).
preflight_require_all() {
  local missing=()
  local tool
  for tool in "$@"; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
  done
  [[ ${#missing[@]} -eq 0 ]] && return 0
  report_error "Error: missing required tools: ${missing[*]}" \
    "$(preflight_pkg_hint "${missing[@]}" 2>&1)"
  exit 1
}

# The preflight runs before the first network byte and before the channel
# manifest is parsed: without python3 that parse used to come back empty and
# the operator was told the channel was incomplete instead of what was missing.
# The public Runtime Pack path needs only extraction, signature verification
# and bootstrap Python; the channel always binds a Runtime Pack. A local
# source-only carrier (--archive-file, portable copy) still needs make, but the
# production channel never gains a compiler toolchain fallback.
# A supplied pack installs through install_selected_runtime_pack (below), which
# never runs make. Only routes that still hand off to the candidate Makefile
# need it: no supplied pack (source carrier), the attended TUI (its manifest
# installation phase is `make install`), or an explicit non-install target.
# Name that requirement before the first network byte, not after the download.
pack_install_target() {
  case "$1" in
    install|install-auto|install-source) return 0 ;;
    *) return 1 ;;
  esac
}
route_needs_make=0
if [[ "$channel_mode" == "0" && -z "$runtime_pack_file" && -z "$runtime_pack_url" ]]; then
  route_needs_make=1
elif [[ "$target" == "vibecrafted" ]]; then
  if [[ "$use_gui" != "1" && ! ( "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" ) ]] && is_interactive_session; then
    route_needs_make=1
  fi
elif ! pack_install_target "$target"; then
  route_needs_make=1
fi
# Generation-local native entrypoints use file to reject scripts/foreign formats.
# Bare Debian does not provide it; refuse before download instead of installing
# a vc-frame wrapper that later misreports its present engine as missing.
preflight_tools=(tar openssl file)
if [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" ]]; then
  # Stock macOS supplies these tools; /usr/bin/python3 may only be a CLT shim.
  # Never invoke that shim, xcrun, Swift or xcode-select on the public lane.
  preflight_tools+=(plutil hdiutil codesign spctl)
else
  preflight_tools+=(python3)
fi
if [[ "$route_needs_make" == "1" ]]; then
  preflight_tools+=(make)
fi
if [[ -n "$archive_url" || -n "$runtime_pack_url" || "$channel_mode" == "1" ]]; then
  preflight_tools+=(curl)
fi
preflight_require_all "${preflight_tools[@]}"
installer_output_start
platform_banner
bootstrap_python=""
staged_channel_app=""
channel_manifest=""
channel_dmg_url=""
channel_dmg_sha256=""
channel_dmg_file=""
channel_release_manifest_url=""
PAIRED_APP_ROOT="${INSTALL_APP_DESTINATION:-/Applications/Vibecrafted.app}"
bootstrap_consent_obtained=0
current_link="$tools_dir/vibecrafted-current"

# Only system code runs until the pinned Developer ID and notarization admit
# the App. The DMG URL is untrusted transport metadata, never a trust root.
verify_channel_app() {
  local app="$1"
  [[ -d "$app" && ! -L "$app" ]] || return 1
  codesign --verify --strict --deep -R '=anchor apple generic and identifier "io.vetcoders.vibecrafted" and certificate leaf[subject.OU] = "MW223P3NPX"' "$app" \
    || return 1
  spctl --assess --type execute "$app" >/dev/null 2>&1
}

macos_app_cdhash() {
  codesign --display --verbose=4 "$1" 2>&1 | awk -F= '/^CDHash=/ && !seen++ {print $2}'
}

macos_app_manifest_sha() {
  local manifest="$1/Contents/Resources/product-manifest.json"
  [[ -f "$manifest" && ! -L "$manifest" ]] || return 1
  sha256_of_file "$manifest"
}

macos_app_bundled_pack() (
  local pack_dir="$1/Contents/Resources/runtime-pack"
  [[ -d "$pack_dir" && ! -L "$pack_dir" ]] || return 1
  shopt -s nullglob
  local packs=("$pack_dir"/Vibecrafted_RuntimePack_*.tar.gz)
  [[ ${#packs[@]} -eq 1 && -f "${packs[0]}" && ! -L "${packs[0]}" ]] || return 1
  printf '%s\n' "${packs[0]}"
)

macos_installed_app_matches_channel() {
  local installed="$1" staged="$2"
  [[ -d "$installed" && ! -L "$installed" ]] || return 1
  verify_channel_app "$installed" >/dev/null 2>&1 || return 1

  local installed_cdhash staged_cdhash
  installed_cdhash="$(macos_app_cdhash "$installed" || true)"
  staged_cdhash="$(macos_app_cdhash "$staged" || true)"
  [[ -n "$installed_cdhash" && -n "$staged_cdhash" && "$installed_cdhash" == "$staged_cdhash" ]] || return 1

  local installed_manifest="" staged_manifest=""
  installed_manifest="$(macos_app_manifest_sha "$installed" || true)"
  staged_manifest="$(macos_app_manifest_sha "$staged" || true)"
  [[ "$installed_manifest" == "$staged_manifest" ]] || return 1

  local installed_pack="" staged_pack=""
  installed_pack="$(macos_app_bundled_pack "$installed" || true)"
  staged_pack="$(macos_app_bundled_pack "$staged" || true)"
  if [[ -n "$installed_pack" || -n "$staged_pack" ]]; then
    [[ -n "$installed_pack" && -n "$staged_pack" ]] || return 1
    [[ "${installed_pack##*/}" == "${staged_pack##*/}" ]] || return 1
    [[ "$(sha256_of_file "$installed_pack")" == "$(sha256_of_file "$staged_pack")" ]] || return 1
  fi
  return 0
}

# Capability is selected before the single mount attempt. A mount refusal must
# propagate; retrying it through another tool would hide the real failure.
readonly_dmg_attach() {
  local help=""
  if command -v diskutil >/dev/null 2>&1 \
      && help="$(diskutil image attach --help 2>&1)" \
      && [[ "$help" == *--readOnly* && "$help" == *--nobrowse* && "$help" == *--mountPoint* ]]; then
    diskutil image attach --readOnly --nobrowse --mountPoint "$2" "$1"
  else
    hdiutil attach -readonly -nobrowse -mountpoint "$2" "$1"
  fi
}

# macOS plutil (e.g. macOS 15) writes "Could not extract value..." to stdout on
# missing keys while exiting non-zero. Only emit output when plutil exits 0.
plutil_extract_string() {
  local key="$1" file="$2" val=""
  if val="$(plutil -extract "$key" raw -expect string -o - "$file" 2>/dev/null)"; then
    printf '%s\n' "$val"
    return 0
  fi
  return 1
}

stage_channel_app() {
  [[ -n "$staged_channel_app" ]] && return 0
  [[ "$channel_dmg_url" == https://* ]] \
    || die "macOS channel must bind an HTTPS dmg_url for the authenticated bootstrap interpreter"
  local dmg="$tmpdir/channel.dmg" mount="$tmpdir/mount" observed_dmg_sha=""
  curl -fsSL "$channel_dmg_url" -o "$dmg" \
    || die "Could not download the Vibecrafted App DMG $channel_dmg_url"
  if [[ -n "$channel_dmg_sha256" ]]; then
    [[ "$channel_dmg_sha256" =~ ^[[:xdigit:]]{64}$ ]] \
      || die "Channel manifest dmg_sha256 must be a 64-character hex SHA256 digest"
    observed_dmg_sha="$(openssl dgst -sha256 "$dmg" 2>/dev/null | awk '{print $NF}')" || observed_dmg_sha=""
    [[ -n "$observed_dmg_sha" && "$observed_dmg_sha" == "$channel_dmg_sha256" ]] \
      || die "SHA256 mismatch for Vibecrafted App DMG $channel_dmg_url: expected $channel_dmg_sha256, got ${observed_dmg_sha:-unknown}"
  fi
  mkdir -p "$mount"
  readonly_dmg_attach "$dmg" "$mount" >/dev/null \
    || die "Could not mount the downloaded DMG"
  if ! verify_channel_app "$mount/Vibecrafted.app"; then
    hdiutil detach "$mount" >/dev/null 2>&1 || true
    die "DMG App failed pinned signed/notarized identity; no carrier code was executed"
  fi
  if ! cp -R "$mount/Vibecrafted.app" "$tmpdir/Vibecrafted.app"; then
    hdiutil detach "$mount" >/dev/null 2>&1 || true
    die "Could not stage the authenticated App"
  fi
  hdiutil detach "$mount" >/dev/null 2>&1 || die "Could not detach the downloaded DMG"
  verify_channel_app "$tmpdir/Vibecrafted.app" \
    || die "Staged App failed pinned signed/notarized identity"
  channel_dmg_file="$dmg"
  staged_channel_app="$tmpdir/Vibecrafted.app"
}

if [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" ]]; then
  tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/vibecrafted-bootstrap.XXXXXX")" \
    || die "Could not create a private bootstrap workspace"
  tmpdir="$(cd "$tmpdir" && pwd -P)"
  channel_url="https://vibecrafted.io/channel/${ref}.json"
  channel_manifest="$(curl -fsSL "$channel_url")" \
    || die "Could not fetch the channel manifest $channel_url"
  printf '%s' "$channel_manifest" >"$tmpdir/channel.json"
  case "$(uname -m)" in
    arm64|aarch64) early_arch=arm64 ;;
    x86_64|amd64) early_arch=x64 ;;
    *) die "No prebuilt Runtime Pack available for architecture $(uname -m)" ;;
  esac
  early_platform="darwin-$early_arch"
  early_pack="$(plutil_extract_string "platforms.$early_platform.runtime_pack_url" "$tmpdir/channel.json" || true)"
  if [[ -z "$early_pack" && -z "$runtime_pack_file" && -z "$runtime_pack_url" ]]; then
    early_pack="$(plutil_extract_string runtime_pack_url "$tmpdir/channel.json" || true)"
    case "${early_pack%%\?*}" in
      */Vibecrafted_RuntimePack_*"-$early_platform.tar.gz") ;;
      *) report_error "$(runtime_pack_unavailable_message "$early_platform")"; exit 1 ;;
    esac
  fi
  channel_dmg_url="$(plutil_extract_string dmg_url "$tmpdir/channel.json")" \
    || die "Channel manifest must bind dmg_url for macOS cold installation"
  channel_dmg_sha256="$(plutil_extract_string "platforms.$early_platform.dmg_sha256" "$tmpdir/channel.json" || true)"
  if [[ -z "$channel_dmg_sha256" ]]; then
    channel_dmg_sha256="$(plutil_extract_string dmg_sha256 "$tmpdir/channel.json" || true)"
  fi
  if [[ -n "$channel_dmg_sha256" ]]; then
    [[ "$channel_dmg_sha256" =~ ^[[:xdigit:]]{64}$ ]] \
      || die "Channel manifest dmg_sha256 must be a 64-character hex SHA256 digest"
    channel_dmg_sha256="$(printf '%s' "$channel_dmg_sha256" | tr '[:upper:]' '[:lower:]')"
  fi
  channel_release_manifest_url="$(plutil_extract_string release_manifest_url "$tmpdir/channel.json" || true)"
  prompt_attended_consent
  bootstrap_consent_obtained=1
  stage_channel_app
  # bin/python3 is the generated shell door. Admit and execute its native owner
  # directly: vc-python binds CPython to its physical, authenticated generation
  # and disables bytecode writes. Inspect the exact executable we will run.
  bootstrap_python="$staged_channel_app/Contents/Resources/runtime/bin/vc-python"
  [[ -f "$bootstrap_python" && -x "$bootstrap_python" && ! -L "$bootstrap_python" ]] \
    || die "Authenticated App interpreter is missing or unsafe"
  bootstrap_python_type="$(file -Lb "$bootstrap_python")" || die "Cannot inspect the authenticated App interpreter"
  case "$early_arch:$bootstrap_python_type" in
    arm64:*Mach-O*arm64*|x64:*Mach-O*x86_64*) ;;
    *) die "Authenticated App interpreter is incompatible with host $early_platform" ;;
  esac
else
  bootstrap_python="$(command -v python3)"
  # A present Apple shim is not a usable interpreter. Skip without executing it
  # (and without provoking software-install UI); explicit source lanes still
  # require a working, separately installed Python.
  if [[ "$PLATFORM_OS" == "macos" && "$bootstrap_python" -ef /usr/bin/python3 ]]; then
    bootstrap_python=""
    # xcode-select -p only reads the selected directory; unlike invoking the
    # shim it never requests installation. Source-only/offline lanes may use
    # the real interpreter from an already installed developer toolchain.
    developer_dir="$(/usr/bin/xcode-select -p 2>/dev/null)" || developer_dir=""
    if [[ -n "$developer_dir" && -x "$developer_dir/usr/bin/python3" ]]; then
      bootstrap_python="$developer_dir/usr/bin/python3"
    fi
  fi
fi
[[ -n "$bootstrap_python" && -f "$bootstrap_python" && -x "$bootstrap_python" ]] \
  || die "A usable Python 3 interpreter is required for this install route"
if ! "$bootstrap_python" -I -S - <<'PY_BOOTSTRAP_USABLE'
import ctypes, hashlib, json, sys, tarfile
assert sys.version_info >= (3, 9)
PY_BOOTSTRAP_USABLE
then
  die "The selected bootstrap Python is unusable (Python 3.9 or newer required)"
fi
bootstrap_python_usable=1

if [[ "$channel_mode" == "1" ]]; then

  # Resolve latest version from the channel manifest instead of hard-pinning.
  # Each failure names itself: unreachable channel, unreadable document, or an
  # incomplete release tuple are three different truths for the operator.
  channel_url="https://vibecrafted.io/channel/${ref}.json"
  if [[ -z "$channel_manifest" ]] && ! channel_manifest="$(curl -fsSL "$channel_url")"; then
    die "Could not fetch the channel manifest $channel_url (network, proxy, or unknown --ref '$ref')"
  fi
  case "$(uname -m)" in
    arm64|aarch64) channel_arch=arm64 ;;
    x86_64|amd64) channel_arch=x64 ;;
    *) die "No prebuilt Runtime Pack available for architecture $(uname -m)" ;;
  esac
  case "$PLATFORM_OS" in
    macos) channel_platform="darwin-$channel_arch" ;;
    linux|wsl) channel_platform="linux-$channel_arch" ;;
    *) die "No prebuilt Runtime Pack available for $PLATFORM_OS-$channel_arch" ;;
  esac
  channel_fields=""
  if ! channel_fields="$(printf '%s' "$channel_manifest" | "$bootstrap_python" -I -S -c '
import json, sys
from urllib.parse import urlsplit
p = json.load(sys.stdin)
if not isinstance(p, dict):
    raise SystemExit(3)
archive = p.get("archive_url", "")
legacy = p.get("runtime_pack_url", "")
platforms = p.get("platforms", {})
if not isinstance(platforms, dict):
    raise SystemExit(3)
entry = platforms.get(sys.argv[1], {})
if not isinstance(entry, dict):
    raise SystemExit(3)
pack = entry.get("runtime_pack_url", "")
if not all(isinstance(v, str) and (not v or v.isprintable()) for v in (archive, legacy, pack)):
    raise SystemExit(3)
# Legacy channels have no platform field. Only the canonical carrier filename
# identifies their target; an opaque URL is not evidence of compatibility.
if not pack and legacy:
    basename = urlsplit(legacy).path.rsplit("/", 1)[-1]
    if basename.startswith("Vibecrafted_RuntimePack_") and basename.endswith("-" + sys.argv[1] + ".tar.gz"):
        pack = legacy
print(archive)
print(pack)
' "$channel_platform" 2>/dev/null)"; then
    die "Channel manifest $channel_url is malformed; refusing to guess a release"
  fi
  resolved_url="${channel_fields%%$'\n'*}"
  resolved_pack_url=""
  if [[ "$channel_fields" == *$'\n'* ]]; then
    resolved_pack_url="${channel_fields#*$'\n'}"
  fi
  [[ -n "$resolved_url" ]] || die "Channel manifest must bind archive_url and runtime_pack_url; refusing the untrusted raw GitHub fallback and incomplete release tuple (W4 release authentication blocker)"
  if [[ -z "$runtime_pack_file" && -z "$runtime_pack_url" ]]; then
    [[ -n "$resolved_pack_url" ]] || {
      report_error "$(runtime_pack_unavailable_message "$channel_platform")"
      exit 1
    }
    runtime_pack_url="$resolved_pack_url"
  fi
  archive_url="$resolved_url"
  vinfo "Resolved from channel ($ref): $archive_url"

  # macOS pairing: the channel also binds the notarized App DMG. Extract it
  # here, next to the other channel fields, so the App-pairing step can fall
  # back to a DMG install when the installed App does not match the pack.
  if [[ "$PLATFORM_OS" == "macos" ]]; then
    channel_dmg_url="$(printf '%s' "$channel_manifest" | "$bootstrap_python" -I -S -c "
import json, sys
p = json.load(sys.stdin)
v = p.get('dmg_url', '')
print(v if isinstance(v, str) and v.isprintable() else '')
" 2>/dev/null || true)"
  fi
 fi

export VIBECRAFTED_TOOLS_HOME="$tools_dir"
if [[ -n "$archive_file" ]]; then
  [[ -f "$archive_file" ]] || die "Archive file not found: $archive_file"
fi
if [[ -n "$runtime_pack_file" ]]; then
  [[ -f "$runtime_pack_file" ]] || die "Runtime Pack file not found: $runtime_pack_file"
  [[ -f "$runtime_pack_file.sha256" ]] || die "Runtime Pack checksum not found: $runtime_pack_file.sha256"
  [[ -f "$runtime_pack_file.sig" ]] || die "Runtime Pack signature not found: $runtime_pack_file.sig"
fi

current_link="$tools_dir/vibecrafted-current"

if [[ "$bootstrap_consent_obtained" != "1" ]]; then
  prompt_attended_consent
fi

mkdir -p "$tools_dir"

# on_bootstrap_exit removes the private workspace on every exit path.
if [[ -z "$tmpdir" ]]; then
  tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/vibecrafted-bootstrap.XXXXXX")" \
    || die "Could not create a private bootstrap workspace under ${TMPDIR:-/tmp}"
fi
tmpdir="$(cd "$tmpdir" && pwd -P)"

selected_runtime_pack="$runtime_pack_file"
if [[ -n "$runtime_pack_url" ]]; then
  selected_runtime_pack="$tmpdir/$(basename "$runtime_pack_url")"
  curl -fsSL "$runtime_pack_url" -o "$selected_runtime_pack" \
    || die "Could not download the Runtime Pack $runtime_pack_url"
  curl -fsSL "$runtime_pack_url.sha256" -o "$selected_runtime_pack.sha256" \
    || die "Could not download the Runtime Pack checksum $runtime_pack_url.sha256"
  curl -fsSL "$runtime_pack_url.sig" -o "$selected_runtime_pack.sig" \
    || die "Could not download the Runtime Pack signature $runtime_pack_url.sig"
fi
if [[ -z "$selected_runtime_pack" && -z "$archive_file" && -z "$local_carrier_dir" ]]; then
  die "No Runtime Pack is bound to this public source candidate"
fi

# The authenticated source carrier may contain an older pack wrapper. Refuse
# foreign native bytes here as well, before handing control to that wrapper.
# This is a rejection-only probe: signature and closed inventory remain the
# pack owner's responsibility and are never established by this inspection.
if [[ -n "$selected_runtime_pack" ]]; then
  case "$(uname -m)" in
    arm64|aarch64) probe_arch=arm64 ;;
    x86_64|amd64) probe_arch=x64 ;;
    *) die "Unsupported Runtime Pack host architecture: $(uname -m)" ;;
  esac
  case "$PLATFORM_OS" in
    macos) probe_platform="darwin-$probe_arch" ;;
    linux|wsl) probe_platform="linux-$probe_arch" ;;
    *) die "Unsupported Runtime Pack host: $PLATFORM_OS" ;;
  esac
  probe_python="$tmpdir/runtime-python-probe"
  if ! "$bootstrap_python" -I -S - "$selected_runtime_pack" "$probe_platform" "$probe_arch" "$probe_python" <<'PY_PACK_HOST'
import json, shutil, sys, tarfile
pack, platform, arch, destination = sys.argv[1:]
try:
    with tarfile.open(pack, "r:gz") as archive:
        members = archive.getmembers()
        manifests = [m for m in members if m.name.endswith("/runtime-pack-provenance.json") and m.name.count("/") == 1]
        if len(manifests) != 1 or not manifests[0].isfile() or manifests[0].size > 16_000_000:
            raise ValueError("missing or ambiguous Runtime Pack provenance")
        manifest = json.load(archive.extractfile(manifests[0]))
        if manifest.get("platform") != platform or manifest.get("architecture") != arch:
            raise ValueError("Runtime Pack provenance does not match host")
        root = manifests[0].name.split("/", 1)[0]
        interpreters = [m for m in members if m.name == root + "/bin/python3"]
        if len(interpreters) != 1 or not interpreters[0].isfile() or not 0 < interpreters[0].size <= 512_000_000:
            raise ValueError("missing or ambiguous Runtime Pack Python")
        with archive.extractfile(interpreters[0]) as source, open(destination, "wb") as output:
            shutil.copyfileobj(source, output)
except (OSError, ValueError, TypeError, AttributeError, tarfile.TarError) as exc:
    print("Runtime Pack host inspection failed: " + str(exc), file=sys.stderr)
    raise SystemExit(1)
PY_PACK_HOST
  then
    die "Runtime Pack is unavailable or incompatible with host $probe_platform"
  fi
  probe_type="$(file -Lb "$probe_python")" || die "Cannot inspect Runtime Pack Python"
  case "$probe_platform:$probe_type" in
    darwin-arm64:*Mach-O*arm64*|darwin-x64:*Mach-O*x86_64*|linux-arm64:*ELF*ARM\ aarch64*|linux-x64:*ELF*x86-64*|*:*script*) ;;
    *) die "Runtime Pack Python is incompatible with host $probe_platform: $probe_type" ;;
  esac
  rm -f "$probe_python"
fi

# Candidate commands must return through this shell so the EXIT trap can remove
# the private verified payload. Publication is owned by install-bundle-tools
# under the installer lease; the bootstrap itself never writes `current`.
run_candidate_command() {
  local status=0
  # From here the candidate installer owns its verdict and its error text.
  bootstrap_handoff=1
  if [[ "$installer_output" == "1" ]]; then
    installer_stage 2 "Install Vibecrafted and command-line tools"
  fi
  installer_capture "$@" || status=$?
  exit "$status"
}

# Invoked through installer_capture "$@", which shellcheck cannot follow:
# newer releases flag the function (SC2329), older ones its body (SC2317).
# shellcheck disable=SC2317,SC2329
run_in_candidate_root() {
  (cd "$candidate_root" && "$@")
}

parse_preference_conflict() {
  local capture_file="$1"
  [[ "$bootstrap_python_usable" == "1" && -f "$capture_file" ]] || return 1
  "$bootstrap_python" -I -S - "$capture_file" <<'PY_PREF_CONFLICT'
import json
import sys

def clean(value):
    return " ".join(str(value or "").replace("\t", " ").splitlines()).strip()

envelope = None
with open(sys.argv[1], encoding="utf-8", errors="replace") as stream:
    for line in stream:
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            record = json.loads(text)
        except ValueError:
            continue
        if (
            isinstance(record, dict)
            and record.get("schema") == "vibecrafted.preference-conflict.v1"
            and isinstance(record.get("files"), list)
            and record["files"]
        ):
            envelope = record

if envelope is None:
    raise SystemExit(1)

valid_files = []
for item in envelope["files"]:
    if not isinstance(item, dict):
        continue
    path = clean(item.get("path"))
    current_sha = clean(item.get("current_sha256"))
    incoming_sha = clean(item.get("incoming_sha256"))
    reason = clean(item.get("reason"))
    if path and current_sha and incoming_sha:
        valid_files.append((path, current_sha, incoming_sha, reason))

if not valid_files:
    raise SystemExit(1)

message = clean(envelope.get("message")) or "Configuration files conflict with incoming defaults."
print(f"MESSAGE\t{message}")
for path, current_sha, incoming_sha, reason in valid_files:
    print(f"FILE\t{path}\t{current_sha}\t{incoming_sha}\t{reason}")
PY_PREF_CONFLICT
}

prompted_preference_choice=""

prompt_preference_conflict_choice() {
  local message="$1"
  local conflict_files="$2"
  local response="" line=""
  prompted_preference_choice=""
  if [[ "$installer_output" == "1" ]]; then
    installer_progress_stop "·"
  fi
  {
    printf '\nConfiguration conflict:\n'
    printf '  %s\n' "$message"
    printf '  Conflicting files:\n'
    while IFS= read -r line; do
      [[ -z "$line" ]] || printf '    - %s\n' "$line"
    done <<< "$conflict_files"
  } > /dev/tty

  while true; do
    printf 'Resolve preference conflicts? [k]eep current / [u]se incoming / [a]bort: ' > /dev/tty
    if ! IFS= read -r response < /dev/tty; then
      printf '\n' > /dev/tty
      return 1
    fi
    case "$response" in
      k|K|keep|keep-current)
        printf '\n' > /dev/tty
        if [[ "$installer_output" == "1" ]]; then
          installer_progress_start || true
        fi
        prompted_preference_choice="keep-current"
        return 0
        ;;
      u|U|use|use-incoming)
        printf '\n' > /dev/tty
        if [[ "$installer_output" == "1" ]]; then
          installer_progress_start || true
        fi
        prompted_preference_choice="use-incoming"
        return 0
        ;;
      ""|a|A|abort|q|Q)
        printf '\n' > /dev/tty
        return 1
        ;;
      *)
        printf 'Please enter k (keep current), u (use incoming), or a (abort).\n' > /dev/tty
        ;;
    esac
  done
}

# Verify the channel DMG and its bundled Runtime Pack against SHA256SUMS and
# the signed release-output.json manifest (when present) before Phase 2 mutates
# /Applications/Vibecrafted.app or active Runtime Pack state.
verify_channel_dmg_manifest_sha() {
  [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" && -n "$staged_channel_app" ]] || return 0
  local dmg_name="" expected_dmg_sha="" actual_dmg_sha="" pub_file=""
  local release_json="" release_sig="" manifest_fields="" manifest_dmg_sha="" manifest_pack_sha=""
  local bundled_pack=""

  if [[ -n "$channel_dmg_file" && -f "$channel_dmg_file" ]]; then
    actual_dmg_sha="$(sha256_of_file "$channel_dmg_file")" \
      || die "Could not compute SHA256 of the downloaded Vibecrafted App DMG"
    dmg_name="${channel_dmg_url##*/}"
    dmg_name="${dmg_name%%[?#]*}"
    if [[ -n "$channel_dmg_sha256" && "$actual_dmg_sha" != "$channel_dmg_sha256" ]]; then
      die "SHA256 mismatch for $dmg_name: expected $channel_dmg_sha256, got $actual_dmg_sha"
    fi
    if [[ -f "$tmpdir/SHA256SUMS" && -n "$dmg_name" ]]; then
      expected_dmg_sha="$(expected_sha_from_sums "$tmpdir/SHA256SUMS" "$dmg_name")" || expected_dmg_sha=""
      if [[ -n "$expected_dmg_sha" && "$actual_dmg_sha" != "$expected_dmg_sha" ]]; then
        die "SHA256 mismatch for $dmg_name against SHA256SUMS: expected $expected_dmg_sha, got $actual_dmg_sha"
      fi
    fi
    if [[ -n "$channel_release_manifest_url" ]]; then
      [[ "$channel_release_manifest_url" == https://* ]] \
        || die "Channel release_manifest_url must use HTTPS"
      pub_file="$staged_channel_app/Contents/Resources/runtime-pack/vibecrafted-signing-v1.pub"
      [[ -f "$pub_file" && ! -L "$pub_file" ]] || die "Authenticated App is missing the publisher trust key"
      release_json="$tmpdir/release-output.json"
      release_sig="$tmpdir/release-output.json.sig"
      curl -fsSL "$channel_release_manifest_url" -o "$release_json" \
        || die "Could not download release manifest $channel_release_manifest_url"
      curl -fsSL "${channel_release_manifest_url}.sig" -o "$release_sig" \
        || die "Missing release manifest signature ${channel_release_manifest_url}.sig"
      openssl dgst -sha256 -verify "$pub_file" -signature "$release_sig" "$release_json" >/dev/null 2>&1 \
        || die "Release manifest signature verification FAILED"
      manifest_fields="$("$bootstrap_python" -I -S - "$release_json" <<'PY_RELEASE_MANIFEST'
import json
import sys

doc = json.load(open(sys.argv[1], encoding="utf-8"))
dmg = doc.get("dmg") if isinstance(doc, dict) else None
pack = doc.get("runtime_pack") if isinstance(doc, dict) else None
print((dmg or {}).get("sha256", "") if isinstance(dmg, dict) else "")
print((pack or {}).get("sha256", "") if isinstance(pack, dict) else "")
PY_RELEASE_MANIFEST
)" || die "Malformed release manifest $channel_release_manifest_url"
      manifest_dmg_sha="${manifest_fields%%$'\n'*}"
      manifest_pack_sha=""
      if [[ "$manifest_fields" == *$'\n'* ]]; then
        manifest_pack_sha="${manifest_fields#*$'\n'}"
      fi
      if [[ -n "$manifest_dmg_sha" && "$actual_dmg_sha" != "$manifest_dmg_sha" ]]; then
        die "DMG SHA256 mismatch against signed release manifest: expected $manifest_dmg_sha, got $actual_dmg_sha"
      fi
      if [[ "$runtime_pack_explicit" == "0" && -n "$manifest_pack_sha" && -n "$selected_runtime_pack" ]]; then
        [[ "$(sha256_of_file "$selected_runtime_pack")" == "$manifest_pack_sha" ]] \
          || die "Runtime Pack SHA256 mismatch against signed release manifest"
      fi
    fi
    rm -f "$channel_dmg_file"
    channel_dmg_file=""
  fi

  if [[ "$runtime_pack_explicit" == "0" && -n "$selected_runtime_pack" ]]; then
    bundled_pack="$(macos_app_bundled_pack "$staged_channel_app" || true)"
    if [[ -n "$bundled_pack" ]]; then
      [[ "$(sha256_of_file "$bundled_pack")" == "$(sha256_of_file "$selected_runtime_pack")" ]] \
        || die "Channel App/Runtime Pack mismatch; prior App and runtime preserved"
    fi
  fi
}

# Atomically install or upgrade /Applications/Vibecrafted.app using the sole
# UI-bundle mutation owner (scripts/vc-app-update.sh) when the installed App is
# missing or differs from the verified channel DMG App.
app_tx_ran=0
app_tx_restored=0
app_tx_restore_state=""
app_tx_restore_exit=""
app_tx_id=""
app_tx_dir=""
app_tx_prior=""
app_main_was_running=0

macos_ensure_channel_app() {
  app_tx_ran=0
  app_tx_restored=0
  app_tx_restore_state=""
  app_tx_restore_exit=""
  app_tx_id=""
  app_tx_dir=""
  app_tx_prior=""
  app_main_was_running=0
  [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" && -n "$staged_channel_app" ]] || return 0

  if macos_installed_app_matches_channel "$PAIRED_APP_ROOT" "$staged_channel_app"; then
    vinfo "▸ $PAIRED_APP_ROOT already matches the channel release"
    return 0
  fi

  [[ ! -L "$PAIRED_APP_ROOT" ]] || die "Refusing symlink App destination: $PAIRED_APP_ROOT"
  local helper="$candidate_root/scripts/vc-app-update.sh"
  [[ -f "$helper" ]] || die "App mutation helper missing: $helper"

  local helper_args=()
  if [[ -d "$PAIRED_APP_ROOT" ]]; then
    local identity_probe="$candidate_root/scripts/lib/app-main-identity.py"
    [[ -f "$identity_probe" ]] || die "App Main identity helper missing: $identity_probe"
    local quit_identity=""
    quit_identity="$("$bootstrap_python" -I -S "$identity_probe" "$PAIRED_APP_ROOT" --quit)" \
      || die "Could not establish exact App Main ownership; prior App preserved"
    if [[ -n "$quit_identity" ]]; then
      local quit_pid quit_start
      quit_pid="${quit_identity%%$'\n'*}"
      quit_start="${quit_identity#*$'\n'}"
      if [[ "$quit_pid" =~ ^[1-9][0-9]*$ && "$quit_start" != "$quit_identity" && -n "$quit_start" ]]; then
        info "▸ Gracefully quitting the running App Main (pid $quit_pid) — frame sessions survive"
        helper_args+=(--wait-pid "$quit_pid" --wait-start "$quit_start" --wait-timeout 60)
        app_main_was_running=1
      else
        die "Malformed Main ownership receipt; prior App preserved"
      fi
    fi
  fi

  local state_dir="${VIBECRAFTED_HOME:-$HOME/.vibecrafted}/vibecrafted-product-update"
  if [[ -x /usr/bin/uuidgen ]]; then
    app_tx_id="install-app-$(/usr/bin/uuidgen | tr '[:upper:]' '[:lower:]')"
  else
    app_tx_id="install-app-$("$bootstrap_python" -I -S -c 'import uuid; print(uuid.uuid4())')"
  fi
  app_tx_dir="$state_dir/transactions/$app_tx_id"
  mkdir -p "$app_tx_dir"
  local app_parent="${PAIRED_APP_ROOT%/*}"
  [[ -n "$app_parent" ]] || app_parent="/"
  app_tx_prior="$app_parent/.vc-update-capture-${app_tx_id}/prior.app"

  info "▸ Installing signed Vibecrafted.app → $PAIRED_APP_ROOT"
  installer_capture env VIBECRAFTED_UPDATE_PYTHON="$bootstrap_python" \
    bash "$helper" \
    --source "$staged_channel_app" \
    --destination "$PAIRED_APP_ROOT" \
    --receipt "$app_tx_dir/receipt.json" \
    --admission "$app_tx_dir/admission.json" \
    --journal "$app_tx_dir/journal.json" \
    --transaction "$app_tx_id" \
    --mode replace \
    ${helper_args[@]+"${helper_args[@]}"} \
    || return $?
  app_tx_ran=1
}

macos_restore_outcome_from_state() {
  [[ "${bootstrap_python_usable:-0}" == "1" ]] || { printf 'failed\n'; return 0; }
  "$bootstrap_python" -I -S - \
    "$app_tx_dir/restore-receipt.json" \
    "$app_tx_dir/journal.json" \
    "$app_tx_id" \
    "$PAIRED_APP_ROOT" <<'PY_RESTORE_STATE' || printf 'failed\n'
import json
import os
import sys

receipt_path, journal_path, tx_id, expected_dest = sys.argv[1:5]
expected_real = os.path.realpath(expected_dest) if expected_dest else ""

def load_doc(path):
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None

def matches_tx(doc, schema):
    if doc.get("schema") != schema or doc.get("transaction") != tx_id:
        return False
    mode = doc.get("mode") or doc.get("operation")
    if mode != "restore":
        return False
    dest = doc.get("destination")
    if expected_real and (
        not isinstance(dest, str) or not dest or os.path.realpath(dest) != expected_real
    ):
        return False
    return True

receipt = load_doc(receipt_path)
if (
    receipt is not None
    and matches_tx(receipt, "io.vetcoders.vibecrafted.app-replacement.v1")
    and receipt.get("phase") == "receipt_written"
    and receipt.get("replaced") is True
):
    print("restored")
    raise SystemExit(0)

journal = load_doc(journal_path)
if journal is not None and matches_tx(
    journal, "io.vetcoders.vibecrafted.app-update-journal.v1"
):
    phase = journal.get("phase")
    if phase in {"adopted", "receipt_written", "relaunching", "relaunched"}:
        print("restored")
        raise SystemExit(0)
    if phase in {"displacing", "displaced", "preparing", "prepared", "adopting"}:
        print("partial")
        raise SystemExit(0)

print("failed")
PY_RESTORE_STATE
}

macos_restore_prior_channel_app() {
  local restore_status=0 observed_state=""
  app_tx_restored=0
  app_tx_restore_state=""
  app_tx_restore_exit=""
  [[ "$app_tx_ran" == "1" ]] || return 0
  if [[ -z "$app_tx_prior" || ! -d "$app_tx_prior" ]]; then
    app_tx_restore_state="failed"
    installer_log_line "app-restore · status=unavailable · reason=prior-app-missing"
    return 0
  fi
  local helper="$candidate_root/scripts/vc-app-update.sh"
  if [[ ! -f "$helper" ]]; then
    app_tx_restore_state="failed"
    installer_log_line "app-restore · status=unavailable · reason=helper-missing"
    return 0
  fi
  info "▸ Restoring previous Vibecrafted.app after failed runtime/foundation update"
  installer_capture env VIBECRAFTED_UPDATE_PYTHON="$bootstrap_python" \
    bash "$helper" \
    --source "$app_tx_prior" \
    --destination "$PAIRED_APP_ROOT" \
    --receipt "$app_tx_dir/restore-receipt.json" \
    --journal "$app_tx_dir/journal.json" \
    --transaction "$app_tx_id" \
    --mode restore || restore_status=$?
  app_tx_restore_exit="$restore_status"
  if [[ "$restore_status" == "0" ]]; then
    app_tx_restored=1
    app_tx_restore_state="restored"
    installer_log_line "app-restore · status=restored"
  else
    observed_state="$(macos_restore_outcome_from_state)" || observed_state="failed"
    case "$observed_state" in
      restored)
        app_tx_restored=1
        app_tx_restore_state="restored_with_warning"
        installer_log_line "app-restore · status=restored-with-warning · exit=$restore_status"
        ;;
      partial)
        app_tx_restore_state="partial"
        installer_log_line "app-restore · status=partial · exit=$restore_status"
        ;;
      *)
        app_tx_restore_state="failed"
        installer_log_line "app-restore · status=failed · exit=$restore_status"
        ;;
    esac
  fi
}

macos_settle_channel_app() {
  [[ "$app_tx_ran" == "1" ]] || return 0
  local helper="$candidate_root/scripts/vc-app-update.sh"
  if [[ -f "$PAIRED_APP_ROOT/Contents/Resources/product-manifest.json" && -f "$helper" ]]; then
    local settle_status=0
    installer_capture env VIBECRAFTED_UPDATE_PYTHON="$bootstrap_python" \
      bash "$helper" \
      --mode settle \
      --source "$staged_channel_app" \
      --destination "$PAIRED_APP_ROOT" \
      --receipt "$app_tx_dir/receipt.json" \
      --admission "$app_tx_dir/admission.json" \
      --journal "$app_tx_dir/journal.json" \
      --transaction "$app_tx_id" || settle_status=$?
    if [[ "$settle_status" != "0" && "$settle_status" != "21" ]]; then
      return "$settle_status"
    fi
  fi
  if [[ "$app_main_was_running" == "1" ]]; then
    installer_capture open -n "$PAIRED_APP_ROOT" || true
  fi
}

# The verified candidate's carrier installer is the single orchestration owner:
# it provisions external products, installs/upgrades /Applications/Vibecrafted.app
# on macOS channel installs, and publishes the matching Runtime Pack.
install_selected_runtime_pack() {
  local foundations=(loctree aicx prview screenscribe vc-frame)
  local attempt=0 max_attempts=16 status=0
  local active_choice="$resolve_preference"
  local last_conflict_key="" conflict_key=""
  local attempt_capture="" parsed="" kind="" col1="" col2="" col3="" col4=""
  local conflict_message="" conflict_files_text=""
  local first_path="" first_current_sha="" first_incoming_sha=""
  local pack_args=() app_root_args=()

  if [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" && -n "$staged_channel_app" ]]; then
    macos_ensure_channel_app || return $?
    app_root_args=(--app-root "$PAIRED_APP_ROOT")
  fi

  while true; do
    attempt=$((attempt + 1))
    attempt_capture="$tmpdir/runtime-pack-attempt-${attempt}.log"
    (umask 077; : >"$attempt_capture") || die "Cannot prepare preference diagnostics"
    status=0
    installer_capture_mirror="$attempt_capture"
    installer_capture run_in_candidate_root \
      env VIBECRAFTED_RUNTIME_PACK="$selected_runtime_pack" \
      bash scripts/install-runtime-pack.sh \
      --expected-source-revision "$expected_revision" \
      ${app_root_args[@]+"${app_root_args[@]}"} \
      ${pack_args[@]+"${pack_args[@]}"} || status=$?
    installer_capture_mirror=""

    if [[ "$status" == "0" ]]; then
      if [[ "$installer_output" != "1" && -s "$attempt_capture" ]]; then
        cat "$attempt_capture"
      fi
      break
    fi

    if [[ "$status" != "2" ]] || ! parsed="$(parse_preference_conflict "$attempt_capture")"; then
      if [[ "$installer_output" != "1" && -s "$attempt_capture" ]]; then
        cat "$attempt_capture" >&2
      fi
      macos_restore_prior_channel_app
      return "$status"
    fi

    conflict_message=""
    conflict_files_text=""
    first_path=""
    first_current_sha=""
    first_incoming_sha=""
    while IFS=$'\t' read -r kind col1 col2 col3 col4; do
      if [[ "$kind" == "MESSAGE" ]]; then
        conflict_message="$col1"
      elif [[ "$kind" == "FILE" ]]; then
        if [[ -z "$first_path" ]]; then
          first_path="$col1"
          first_current_sha="$col2"
          first_incoming_sha="$col3"
        fi
        if [[ -n "$col4" ]]; then
          conflict_files_text="${conflict_files_text}${conflict_files_text:+$'\n'}${col1} (${col4})"
        else
          conflict_files_text="${conflict_files_text}${conflict_files_text:+$'\n'}${col1}"
        fi
      fi
    done <<< "$parsed"

    if [[ -z "$active_choice" && "$auto_yes" != "1" && "${VIBECRAFTED_NONINTERACTIVE:-0}" != "1" && -z "${CI:-}" ]] && has_attended_tty; then
      if prompt_preference_conflict_choice "$conflict_message" "$conflict_files_text"; then
        active_choice="$prompted_preference_choice"
      fi
    fi

    if [[ -z "$active_choice" ]]; then
      installer_failure="$conflict_message"
      installer_conflict_files="$conflict_files_text"
      installer_next_hint="rerun with --resolve-preference keep-current (or use-incoming), e.g.: curl -fsSL https://vibecrafted.io/install.sh | bash -s -- --resolve-preference keep-current"
      if [[ "$installer_output" != "1" ]]; then
        {
          printf '\nConfiguration conflict:\n'
          printf '  %s\n' "$conflict_message"
          printf '  Conflicting files:\n'
          while IFS= read -r col1; do
            [[ -z "$col1" ]] || printf '    - %s\n' "$col1"
          done <<< "$conflict_files_text"
          printf '  Next: %s\n' "$installer_next_hint"
        } >&2
      fi
      macos_restore_prior_channel_app
      return 2
    fi

    conflict_key="${first_path}|${first_current_sha}|${first_incoming_sha}"
    if [[ "$conflict_key" == "$last_conflict_key" || "$attempt" -ge "$max_attempts" ]]; then
      installer_failure="Preference conflict did not clear with --resolve-preference ${active_choice}: ${conflict_message}"
      installer_conflict_files="$conflict_files_text"
      installer_next_hint="inspect the conflicting files and retry with --resolve-preference keep-current or --resolve-preference use-incoming."
      if [[ "$installer_output" != "1" ]]; then
        printf 'Error: %s\n' "$installer_failure" >&2
      fi
      macos_restore_prior_channel_app
      return 2
    fi
    last_conflict_key="$conflict_key"
    pack_args=(
      --resolve-preference "$active_choice"
      --preference-path "$first_path"
      --preference-current-sha256 "$first_current_sha"
      --preference-incoming-sha256 "$first_incoming_sha"
    )
  done

  if [[ "$PLATFORM_OS" == "macos" ]]; then foundations+=(vc-terminal); fi
  installer_capture run_in_candidate_root \
    env -u VIBECRAFTED_SOURCE VIBECRAFTED_PYTHON="$bootstrap_python" \
    bash scripts/install-foundations.sh "${foundations[@]}" || {
    status=$?
    macos_restore_prior_channel_app
    return "$status"
  }
  macos_settle_channel_app || return $?
}

run_selected_runtime_pack() {
  local status=0
  bootstrap_handoff=1
  if [[ "$installer_output" == "1" ]]; then
    installer_stage 2 "Install Vibecrafted and command-line tools"
  fi
  install_selected_runtime_pack || status=$?
  exit "$status"
}

extract_root="$tmpdir/extract"
mkdir -p "$extract_root"

# SHA256SUMS names published release assets. Look the archive up by the exact
# name its URL published (sha256sum's `*name` binary marker tolerated), never by
# the private temp file it was downloaded into. Mirrors _expected_sha_from_sums
# in scripts/vibecrafted; this bootstrap runs before any repo file exists.
expected_sha_from_sums() {
  local sums_file="$1" target_name="$2"
  awk -v target="$target_name" '
    NF >= 2 {
      name = $2
      sub(/^\*/, "", name)
      if (name == target) {
        print $1
        exit
      }
    }
  ' "$sums_file"
}

# Hash with the bootstrap-owned interpreter: `shasum` (perl) is absent from
# minimal Linux images and `sha256sum` from stock macOS.
sha256_of_file() {
  "$bootstrap_python" -I -S - "$1" <<'PY_BOOTSTRAP_SHA256'
import hashlib
import sys

digest = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY_BOOTSTRAP_SHA256
}

verify_signature() {
  local file="$1" file_url="$2"
  local base_url="${file_url%/*}"
  local release_name="${file_url##*/}"
  local sig_file="${file}.sig"
  local pub_file="$tmpdir/vibecrafted-signing.pub"
  local sums_file="$tmpdir/SHA256SUMS"
  local expected="" actual=""

  release_name="${release_name%%[?#]*}"
  [[ -n "$release_name" ]] \
    || die "Archive URL $file_url does not name a release asset; cannot match it against SHA256SUMS"

  if [[ -n "$staged_channel_app" ]]; then
    pub_file="$staged_channel_app/Contents/Resources/runtime-pack/vibecrafted-signing-v1.pub"
    [[ -f "$pub_file" && ! -L "$pub_file" ]] || die "Authenticated App is missing the publisher trust key"
    curl -fsSL "${base_url}/${release_name}.sig" -o "$sig_file" \
      || die "Missing authenticated source signature for $release_name"
    openssl dgst -sha256 -verify "$pub_file" -signature "$sig_file" "$file" >/dev/null 2>&1 \
      || die "Source signature verification FAILED for $release_name"
  elif ! curl -fsSL "${base_url}/vibecrafted-signing.pub" -o "$pub_file" 2>/dev/null; then
    info "  [warn] Could not fetch signing key — skipping signature verification"
    return 0
  fi
  if ! curl -fsSL "${base_url}/SHA256SUMS" -o "$sums_file" 2>/dev/null; then
    info "  [warn] Could not fetch SHA256SUMS — skipping checksum verification"
    return 0
  fi

  expected="$(expected_sha_from_sums "$sums_file" "$release_name")" || expected=""
  [[ -n "$expected" ]] \
    || die "SHA256SUMS at ${base_url}/SHA256SUMS does not list $release_name; refusing an archive the published checksums do not cover"
  actual="$(sha256_of_file "$file")" \
    || die "Could not compute the SHA256 of the downloaded $release_name"
  [[ "$actual" == "$expected" ]] \
    || die "SHA256 mismatch for $release_name: expected $expected, got $actual"
  vinfo "  SHA256 ✓"

  if curl -fsSL "${base_url}/${release_name}.sig" -o "$sig_file" 2>/dev/null; then
    if openssl dgst -sha256 -verify "$pub_file" -signature "$sig_file" "$file" >/dev/null 2>&1; then
      vinfo "  Signature ✓  (Developer ID, team MW223P3NPX)"
    else
      die "Signature verification FAILED for $release_name"
    fi
  else
    info "  [warn] No .sig file found — skipping signature verification"
  fi
}

# A portable copy unpacked by the operator carries whatever modes their umask
# left (a hardened 077/027 narrows the canonical 0755/0644) and may collect
# host metadata. Re-seal it
# into a private archive with the packer's canonical modes (0755 directories,
# 0755/0644 files by executable bit, 0777 symlinks), drop .DS_Store (host
# metadata is not payload), and hand that archive to the very preflight
# --archive-file gets: the carrier digest still decides every byte.
pack_local_carrier() {
  local source="$1"
  local destination="$2"
  "$bootstrap_python" -I -S - "$source" "$destination" <<'PY_BOOTSTRAP_LOCAL_CARRIER'
import os
import sys
import tarfile

source, destination = sys.argv[1:]


def canonical(info):
    if os.path.basename(info.name) == ".DS_Store":
        return None
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    if info.isdir():
        info.mode = 0o755
    elif info.issym():
        info.mode = 0o777
    elif info.isreg():
        info.mode = 0o755 if info.mode & 0o111 else 0o644
    return info


try:
    descriptor = os.open(
        destination,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    with os.fdopen(descriptor, "wb") as handle:
        with tarfile.open(fileobj=handle, mode="w:gz", compresslevel=1) as archive:
            archive.add(
                source, arcname="vibecrafted-local", recursive=True, filter=canonical
            )
except (OSError, tarfile.TarError) as exc:
    print(f"bootstrap local carrier: {exc}", file=sys.stderr)
    raise SystemExit(1)
PY_BOOTSTRAP_LOCAL_CARRIER
}

local_archive="$tmpdir/vibecrafted-input.tar.gz"
archive_refusal="Archive failed the bootstrap-owned source-provenance v2 preflight"
if [[ -n "$archive_file" ]]; then
  info "Unpacking the local snapshot…"
  vinfo "  archive: $archive_file"
  snapshot_local_archive "$archive_file" "$local_archive" \
    || die "Could not make a stable private copy of the local archive"
elif [[ -n "$local_carrier_dir" ]]; then
  info "Installing the local portable copy next to install.sh (no channel lookup)…"
  vinfo "  carrier: $local_carrier_dir/source-provenance.json"
  pack_local_carrier "$local_carrier_dir" "$local_archive" \
    || die "Could not read the local portable copy at $local_carrier_dir"
  archive_refusal="The local portable copy at $local_carrier_dir failed the bootstrap-owned source-provenance v2 preflight; re-extract the portable tarball into a fresh directory, or pass it explicitly: bash install.sh --archive-file <Vibecrafted_…-portable.tar.gz>"
else
  info "Fetching vibecrafted ($ref)…"
  vinfo "  source: $archive_url"
  curl -fsSL "$archive_url" -o "$local_archive" \
    || die "Could not download the release archive $archive_url"

  verify_signature "$local_archive" "$archive_url"
fi

bootstrap_receipt="$(bootstrap_integrity_preflight archive "$local_archive")" \
  || die "$archive_refusal"
IFS=$'\t' read -r archive_root_name expected_carrier_sha expected_owner \
  expected_revision expected_tree_sha expected_entry_count <<< "$bootstrap_receipt"
[[ -n "$archive_root_name" && -n "$expected_carrier_sha" \
   && -n "$expected_owner" && -n "$expected_revision" \
   && -n "$expected_tree_sha" && -n "$expected_entry_count" ]] \
  || die "Archive returned an incomplete bootstrap integrity receipt"

extract_tarball "$local_archive" "$extract_root" \
  || die "Could not extract the verified archive into the private bootstrap workspace"
source_dir="$extract_root/$archive_root_name"
[[ -d "$source_dir" && ! -L "$source_dir" ]] \
  || die "Could not find the sole extracted source directory"
bootstrap_integrity_preflight tree "$source_dir" \
  "$expected_carrier_sha" "$expected_owner" "$expected_revision" \
  "$expected_tree_sha" "$expected_entry_count" \
  || die "Extracted source failed the bootstrap-owned integrity recheck"

candidate_root="$tmpdir/candidate"
manifest_helper="$source_dir/scripts/distribution_manifest.py"
[[ -f "$manifest_helper" ]] || die "Distribution manifest missing: $manifest_helper"

stage_args=(
  stage
  --source "$source_dir"
  --destination "$candidate_root"
  --mirror
  --require-source-provenance
  --transient-bootstrap
)
"$bootstrap_python" -I -S "$manifest_helper" "${stage_args[@]}" >/dev/null \
  || die "The verified source's distribution manifest refused to stage the candidate (details above)"
bootstrap_integrity_preflight tree "$candidate_root" \
  "$expected_carrier_sha" "$expected_owner" "$expected_revision" \
  "$expected_tree_sha" "$expected_entry_count" \
  || die "Staged candidate failed the bootstrap-owned integrity recheck"

# Read canonical VERSION file from the verified candidate for the post-install banner.
# The repo ships VERSION at the root; fall back to 'unknown' if absent (e.g. custom tarballs).
_installed_version=""
if [[ -f "$candidate_root/VERSION" ]]; then
  _installed_version="$(tr -d '[:space:]' < "$candidate_root/VERSION" 2>/dev/null || true)"
fi
[[ -n "$_installed_version" ]] || _installed_version="unknown"

# Section truth line: the payload is verified, but publication has not happened
# yet. The installer owns that transition under its cross-process lease.
info "✓ Verified vibecrafted $_installed_version candidate; transactional install is next"

# macOS channel bootstrap: verify DMG SHA256 against manifest/SHA256SUMS and
# verify App/Runtime Pack pairing before Phase 2 touches /Applications or active
# Runtime Pack generations.
if [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" && -n "$selected_runtime_pack" && "$use_gui" != "1" ]]; then
  verify_channel_dmg_manifest_sha
  if [[ "$installer_output" == "1" ]]; then
    installer_stage 2 "Install Vibecrafted and command-line tools"
  fi
fi


post_install_banner() {
  # The default view already told the candidate truth in one line; the full
  # banner is detail and lives behind VERBOSE=1.
  [[ "${VERBOSE:-0}" == "1" ]] || return 0
  printf '\n'
  info "---------------------------------------------------------------"
  info " Candidate: vibecrafted $_installed_version"
  info " Channel:   tarball"
  info ""
  info " Update:  vibecrafted update"
  info " Health:  vibecrafted doctor"
  info "---------------------------------------------------------------"
}

if [[ "$target" == "vibecrafted" && "$use_gui" == "1" ]]; then
  gui_installer="$candidate_root/scripts/installer_gui.py"
  [[ -f "$gui_installer" ]] || die "Guided installer not found: $gui_installer"
  post_install_banner
  info "▸ Launching the guided installer (browser UI)…"
  vinfo "  python3 $gui_installer --source $candidate_root"
  export VIBECRAFTED_RUNTIME="$runtime"
  # Hand the verified pack to the GUI's install plan (it otherwise source-installs).
  gui_pack_args=()
  if [[ -n "$selected_runtime_pack" ]]; then
    gui_pack_args=(
      --runtime-pack "$selected_runtime_pack"
      --expected-source-revision "$expected_revision"
    )
  fi
  run_candidate_command "$bootstrap_python" "$gui_installer" --source "$candidate_root" \
    ${gui_pack_args[@]+"${gui_pack_args[@]}"}
fi

if [[ "$target" == "vibecrafted" ]] && { ! is_interactive_session || [[ "$PLATFORM_OS" == "macos" && "$channel_mode" == "1" ]]; }; then
  # macOS channel installs and non-TTY public installs use the same automation lane as local source
  # installs. Hand the private verified candidate to the manifest-owned
  # installer; it publishes under the installer lease.
  for _p in "$HOME/.local/bin" "${tools_dir}/node/bin"; do
    case ":${PATH}:" in
      *":${_p}:"*) ;;
      *) [[ -d "$_p" ]] && export PATH="${_p}:${PATH}" ;;
    esac
  done

  export VIBECRAFTED_RUNTIME="$runtime"
  if [[ -n "$selected_runtime_pack" ]]; then
    run_selected_runtime_pack
  fi
  run_candidate_command make --no-print-directory -C "$candidate_root" install-auto \
    RUNTIME="$runtime"
fi

# Interactive terminal session: default target is the built-in
# vetcoders-installer sequential runner, executed out of the candidate's
# own scripts/installer/ sub-package via `uv run --project`. The browser
# GUI is opt-in via `--gui` (handled above). Other make targets still fall
# through to the Makefile.
if [[ "$target" == "vibecrafted" ]]; then
  manifest="$candidate_root/install.toml"
  installer_dir="$candidate_root/scripts/installer"
  [[ -f "$manifest" ]] || die "Install manifest not found: $manifest"
  [[ -d "$installer_dir" ]] || die "Built-in installer package not found: $installer_dir"

  # Make sure user-local binaries (cargo, .local) are visible to the installer's
  # subprocesses — otherwise tools installed outside PATH won't be detected.
  for _p in "$HOME/.local/bin" "${tools_dir}/node/bin"; do
    case ":${PATH}:" in
      *":${_p}:"*) ;;
      *) [[ -d "$_p" ]] && export PATH="${_p}:${PATH}" ;;
    esac
  done

  if ! command -v uv >/dev/null 2>&1; then
    info "Bootstrapping uv (one-time setup)..."
    curl -LsSf https://astral.sh/uv/install.sh | sh \
      || die "Failed to bootstrap uv"
    [[ -f "$HOME/.local/bin/env" ]] && source "$HOME/.local/bin/env"
    export PATH="$HOME/.local/bin:$PATH"
  fi

  post_install_banner
  info "▸ Opening the 𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. installer…"
  vinfo "  uv run --project $installer_dir vetcoders-installer $manifest"
  export VIBECRAFTED_RUNTIME="$runtime"
  # The manifest's installation phase is a bare `make install`; it inherits
  # this environment, so the verified pack the bootstrap selected is the pack
  # that phase installs (make imports these as variables), never a source build.
  if [[ -n "$selected_runtime_pack" ]]; then
    export RUNTIME_PACK="$selected_runtime_pack"
    export RUNTIME_PACK_EXPECTED_SOURCE_REVISION="$expected_revision"
  fi
  run_candidate_command uv run --project "$installer_dir" --quiet vetcoders-installer "$manifest"
fi

post_install_banner
if [[ -n "$selected_runtime_pack" ]] && pack_install_target "$target"; then
  info "▸ Installing the verified Runtime Pack…"
  run_selected_runtime_pack
fi
info "▸ Running make ${target}…"
# An explicit make target still installs the Runtime Pack this bootstrap
# verified: hand it over, with the source revision it was proven against.
# Without this, `--runtime-pack-file … install` silently dropped the pack.
make_pack_args=()
if [[ -n "$selected_runtime_pack" ]]; then
  make_pack_args=(
    "RUNTIME_PACK=$selected_runtime_pack"
    "RUNTIME_PACK_EXPECTED_SOURCE_REVISION=$expected_revision"
  )
fi
vinfo "  make --no-print-directory -C $candidate_root $target ${make_pack_args[*]+${make_pack_args[*]}}"

run_candidate_command make --no-print-directory -C "$candidate_root" "$target" \
  ${make_pack_args[@]+"${make_pack_args[@]}"}
