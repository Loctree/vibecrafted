# Vibecrafted runtime guest ZDOTDIR, .zshrc stage: the user's own .zshrc
# with ZDOTDIR pointing at it, then the runtime python door back in front.
# See .zshenv in this directory.
_vc_guest_zdotdir="${ZDOTDIR}"
_vc_user_zdotdir="${VIBECRAFTED_USER_ZDOTDIR:-$HOME}"
if [[ "$_vc_user_zdotdir" != "$_vc_guest_zdotdir" && -r "$_vc_user_zdotdir/.zshrc" ]]; then
  if [[ -n "${ZSH_COMPDUMP:-}" ]]; then
    command mkdir -p -- "${ZSH_COMPDUMP:h}" 2>/dev/null || export ZSH_COMPDUMP="${_vc_user_zdotdir}/.zcompdump"
  fi
  ZDOTDIR="$_vc_user_zdotdir"
  builtin source "$_vc_user_zdotdir/.zshrc"
  # Only retain the guest when the personal stage left its directory alone.
  # An explicit move (including unset) owns native zsh's later stage lookup.
  export VIBECRAFTED_USER_ZDOTDIR="${ZDOTDIR-$HOME}"
  if [[ ${ZDOTDIR+x} == x && "$ZDOTDIR" == "$_vc_user_zdotdir" ]]; then
    ZDOTDIR="$_vc_guest_zdotdir"
  fi
fi
[[ ! -r "${_vc_guest_zdotdir:h}/pin.zsh" ]] || builtin source "${_vc_guest_zdotdir:h}/pin.zsh"
# Interactive hooks (mise, pyenv, direnv) rewrite PATH before each prompt.
# Ours is added last, so it runs after them.
if [[ -o interactive ]] && (( $+functions[vc_runtime_pin_path] )); then
  autoload -Uz add-zsh-hook
  add-zsh-hook precmd vc_runtime_pin_path
fi
# Bare `compinit` ignores ZSH_COMPDUMP and defaults to ${ZDOTDIR:-$HOME}/.zcompdump,
# which would pollute the immutable signed guest ZDOTDIR when called after .zshrc.
if [[ -o interactive && ${ZDOTDIR+x} == x && "$ZDOTDIR" == "$_vc_guest_zdotdir" && "$_vc_guest_zdotdir" == */config/runtime-pin/zsh ]]; then
  _vc_compinit_dispatch() {
    emulate -L zsh
    local -a _vc_orig=("$@") _vc_pass
    local _vc_autodump=1 _vc_dumpfile=""
    # Mirror Zsh 5.9 compinit option parsing (-d optional dumpfile, -D disables dump).
    while (( $# > 0 )) && [[ $1 == -[dDiuCw] ]]; do
      case "$1" in
        -d)
          _vc_autodump=1
          shift
          if (( $# > 0 )) && [[ $1 != -[dfQC] ]]; then
            _vc_dumpfile="$1"
            shift
          fi
          ;;
        -D)
          _vc_autodump=0
          shift
          ;;
        *)
          _vc_pass+=("$1")
          shift
          ;;
      esac
    done
    _vc_pass+=("$@")
    if (( ! $+functions[_vc_orig_compinit] )); then
      unfunction compinit 2>/dev/null || true
      autoload -Uz compinit
      autoload +X -Uz compinit
      functions -c compinit _vc_orig_compinit
      compinit() { _vc_compinit_dispatch "$@"; }
    fi
    if (( _vc_autodump == 0 )) || [[ -n "$_vc_dumpfile" ]]; then
      _vc_orig_compinit "${_vc_orig[@]}"
    else
      local _vc_dump="${ZSH_COMPDUMP:-${XDG_CACHE_HOME:-$HOME/.cache}/zsh/zcompdump}"
      command mkdir -p -- "${_vc_dump:h}" 2>/dev/null || _vc_dump="${VIBECRAFTED_USER_ZDOTDIR:-$HOME}/.zcompdump"
      _vc_orig_compinit -d "$_vc_dump" "${_vc_pass[@]}"
    fi
  }
  if (( ! $+functions[_vc_orig_compinit] && $+functions[compinit] )) && [[ "$functions[compinit]" != *'builtin autoload'* && "$functions[compinit]" != *'_vc_compinit_dispatch'* ]]; then
    functions -c compinit _vc_orig_compinit
  fi
  compinit() { _vc_compinit_dispatch "$@"; }
fi
