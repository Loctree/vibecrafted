"""First-run user onboarding for GUI and standalone CLI.

Four sections, in this order: What it is, How it works, preferences, Quick
start. Finish writes the operator-owned ``config.toml``. The GUI installer,
the CLI TUI, and the local HTTP wizard share this writer. Help, JSON, CI,
scripts, and noninteractive sessions never host the wizard.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qs, urlparse

from .help_surface import FLEET_AGENTS
from .server_config import (
    DEFAULT_QUICK_CMD_PROFILE,
    VALID_QUICK_CMD_PROFILES,
    ServerConfig,
    ServerConfigError,
    _atomic_write,
    config_path,
    seed_server_config,
)
from .vc_frame_delivery import ensure_zshrc

SECTION_ORDER: tuple[str, ...] = (
    "what_it_is",
    "how_it_works",
    "preferences",
    "quick_start",
)
DEFAULT_FIRST_AGENT = "claude"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
NONINTERACTIVE_ENV = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "TF_BUILD",
    "VIBECRAFTED_NONINTERACTIVE",
)
USER_HTML_PATHS = frozenset(
    {
        "/user",
        "/user/",
        "/en/user",
        "/en/user/",
        "/pl/user",
        "/pl/user/",
    }
)
_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*(?:#.*)?$")
_CANCEL_WORDS = frozenset({"q", "quit", "cancel", "n", "no"})

COPY: dict[str, dict[str, str]] = {
    "en": {
        "title": "Vibecrafted first-run",
        "what_title": "What it is",
        "what_body": (
            "Vibecrafted is the release engine for software you build with AI "
            "agents. One command deck, one operator-owned config, and a "
            "verified runtime — not a pile of agent CLIs."
        ),
        "how_title": "How it works",
        "how_body": (
            "You name an agent and a skill. Vibecrafted orients that agent "
            "in the living tree, runs the work, and leaves a durable report. "
            "Preferences live in ~/.config/vibecrafted/config.toml. Fleet "
            "routing and telemetry stay outside this wizard."
        ),
        "prefs_title": "Your preferences",
        "prefs_body": (
            "These choices write the real config.toml. Unrelated tables you "
            "already have stay untouched."
        ),
        "quick_title": "Quick start",
        "quick_body": (
            "Finish applies the settings below, then the first action is to "
            "orient an agent in a real repository."
        ),
        "profile_label": "Quick-command profile",
        "profile_product": "product — the Vibecrafted command deck",
        "profile_personal": "personal — your own shell profile",
        "zshrc_label": "Install shell helpers into ~/.zshrc",
        "housekeeping_label": "Enable disk housekeeping (plans only; never auto-delete)",
        "agent_label": "First agent to orient",
        "continue": "Continue",
        "back": "Back",
        "finish": "Finish",
        "cancel": "Cancel",
        "apply_hint": "Finish writes config.toml and explains what changed.",
        "cancelled": "Cancelled. No settings were written.",
        "already": "User onboarding already completed.",
        "reenter": "Re-enter with: vibecrafted config onboard",
        "first_action": "First action after Finish",
        "prompt_continue": "Continue [Enter], or q to cancel: ",
        "prompt_apply": "Apply these settings? [Y/n]: ",
    },
    "pl": {
        "title": "Pierwsze uruchomienie Vibecrafted",
        "what_title": "Czym to jest",
        "what_body": (
            "Vibecrafted to silnik wydawania oprogramowania, które budujesz "
            "z agentami AI. Jedna talia poleceń, jedna konfiguracja operatora "
            "i zweryfikowany runtime."
        ),
        "how_title": "Jak to działa",
        "how_body": (
            "Podajesz agenta i skill. Vibecrafted orientuje agenta w żywym "
            "drzewie, prowadzi pracę i zostawia trwały raport. Preferencje "
            "trafiają do ~/.config/vibecrafted/config.toml. Routing floty i "
            "telemetria zostają poza tym kreatorem."
        ),
        "prefs_title": "Twoje preferencje",
        "prefs_body": (
            "Te wybory zapisują prawdziwy config.toml. Obce tabele, które "
            "już masz, zostają nietknięte."
        ),
        "quick_title": "Szybki start",
        "quick_body": (
            "Finish zapisuje ustawienia, a pierwsza akcja to orientacja "
            "agenta w prawdziwym repozytorium."
        ),
        "profile_label": "Profil szybkich poleceń",
        "profile_product": "product — talia poleceń Vibecrafted",
        "profile_personal": "personal — własny profil powłoki",
        "zshrc_label": "Dołącz pomocników powłoki do ~/.zshrc",
        "housekeeping_label": "Włącz housekeeping dysku (tylko plany; bez auto-usuwania)",
        "agent_label": "Pierwszy agent do orientacji",
        "continue": "Dalej",
        "back": "Wstecz",
        "finish": "Zakończ",
        "cancel": "Anuluj",
        "apply_hint": "Finish zapisuje config.toml i wyjaśnia wynik.",
        "cancelled": "Anulowano. Nic nie zapisano.",
        "already": "Onboarding użytkownika jest już zakończony.",
        "reenter": "Wejście ponowne: vibecrafted config onboard",
        "first_action": "Pierwsza akcja po Finish",
        "prompt_continue": "Dalej [Enter] albo q, aby anulować: ",
        "prompt_apply": "Zastosować te ustawienia? [T/n]: ",
    },
}


class UserOnboardingError(ValueError):
    """Raised when user-onboarding input or config.toml cannot be applied."""


@dataclass(frozen=True)
class UserPreferences:
    """Operator choices the wizard is allowed to write."""

    quick_cmd_profile: str = DEFAULT_QUICK_CMD_PROFILE
    ensure_zshrc: bool = True
    housekeeping_enabled: bool = False
    first_agent: str = DEFAULT_FIRST_AGENT


@dataclass(frozen=True)
class ApplyResult:
    """Truthful summary of what Finish actually wrote."""

    path: Path
    created_file: bool
    seeded_server: bool
    quick_cmd_profile: str
    housekeeping_enabled: bool
    ensure_zshrc: str
    first_agent: str
    first_action: str
    surface: str
    preserved_tables: tuple[str, ...]


def resolve_language(
    explicit: str | None = None, *, env: Mapping[str, str] | None = None
) -> str:
    """Pick en or pl from an explicit flag, a path, or LANG. No config key."""

    if explicit in COPY:
        return explicit
    lang = (env or os.environ).get("LANG", "")
    if lang.lower().startswith("pl"):
        return "pl"
    return "en"


def language_from_path(path: str) -> str:
    """pl when the installer URL is the Polish surface."""

    return "pl" if path.startswith("/pl/") else "en"


def first_action_command(agent: str) -> str:
    """Precise first command after Finish."""

    return f"vibecrafted init {agent}"


def config_onboard_usage() -> str:
    """Stderr usage for `vibecrafted config` with no recognized action."""

    return (
        "usage: vibecrafted config onboard [--http] [--force] [--no-open]\n"
        "       vibecrafted config ensure-zshrc [--dry-run]"
    )


def is_noninteractive_env(env: Mapping[str, str] | None = None) -> bool:
    """True when CI or an explicit noninteractive flag is set."""

    source = env if env is not None else os.environ
    return any(source.get(name) for name in NONINTERACTIVE_ENV)


def stdio_is_interactive(
    stdin: TextIO | None = None, stdout: TextIO | None = None
) -> bool:
    """True when both stdin and stdout are TTYs."""

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    try:
        return bool(in_stream.isatty() and out_stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def wizard_blocked_reason(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    require_tty: bool = True,
) -> str | None:
    """Why this process must not host the wizard, or None when it may."""

    args = list(argv or ())
    if "--json" in args or any(arg.startswith("--json=") for arg in args):
        return "user onboarding is interactive; --json does not host the wizard"
    if is_noninteractive_env(env):
        return "user onboarding is skipped in CI and noninteractive sessions"
    if require_tty and not stdio_is_interactive(stdin, stdout):
        return "user onboarding needs a TTY; re-run in a terminal or pass --http"
    return None


def onboarding_is_complete(
    path: Path | None = None, *, operator_home: Path | None = None
) -> bool:
    """True when `[onboarding].completed` is already true."""

    resolved = path or config_path(operator_home=operator_home)
    try:
        payload = _load_toml(resolved)
    except UserOnboardingError:
        return False
    except FileNotFoundError:
        return False
    section = payload.get("onboarding")
    return isinstance(section, dict) and section.get("completed") is True


def current_preferences(
    path: Path | None = None, *, operator_home: Path | None = None
) -> UserPreferences:
    """Defaults filled from an existing config when present."""

    resolved = path or config_path(operator_home=operator_home)
    try:
        payload = _load_toml(resolved)
    except FileNotFoundError:
        return UserPreferences()
    terminal = (
        payload.get("terminal") if isinstance(payload.get("terminal"), dict) else {}
    )
    housekeeping = (
        payload.get("housekeeping")
        if isinstance(payload.get("housekeeping"), dict)
        else {}
    )
    onboarding = (
        payload.get("onboarding") if isinstance(payload.get("onboarding"), dict) else {}
    )
    profile = terminal.get("quick_cmd_profile", DEFAULT_QUICK_CMD_PROFILE)
    agent = onboarding.get("first_agent", DEFAULT_FIRST_AGENT)
    if not isinstance(profile, str) or profile not in VALID_QUICK_CMD_PROFILES:
        profile = DEFAULT_QUICK_CMD_PROFILE
    if not isinstance(agent, str) or agent not in FLEET_AGENTS:
        agent = DEFAULT_FIRST_AGENT
    return UserPreferences(
        quick_cmd_profile=profile,
        ensure_zshrc=bool(onboarding.get("ensure_zshrc", True)),
        housekeeping_enabled=bool(housekeeping.get("enabled", False)),
        first_agent=agent,
    )


def validate_preferences(prefs: UserPreferences) -> UserPreferences:
    """Refuse unknown profiles or agents; never invent fleet pins."""

    if prefs.quick_cmd_profile not in VALID_QUICK_CMD_PROFILES:
        raise UserOnboardingError(
            "terminal.quick_cmd_profile must be product or personal, "
            f"got {prefs.quick_cmd_profile!r}"
        )
    if prefs.first_agent not in FLEET_AGENTS:
        raise UserOnboardingError(
            "first_agent must be a fleet agent "
            f"({', '.join(FLEET_AGENTS)}), got {prefs.first_agent!r}"
        )
    return prefs


def preferences_from_payload(payload: Mapping[str, Any]) -> UserPreferences:
    """Parse JSON or form fields into validated preferences."""

    profile = payload.get("quick_cmd_profile", DEFAULT_QUICK_CMD_PROFILE)
    agent = payload.get("first_agent", DEFAULT_FIRST_AGENT)
    return validate_preferences(
        UserPreferences(
            quick_cmd_profile=str(profile).strip(),
            ensure_zshrc=_as_bool(payload.get("ensure_zshrc"), default=False),
            housekeeping_enabled=_as_bool(
                payload.get("housekeeping_enabled"), default=False
            ),
            first_agent=str(agent).strip(),
        )
    )


def apply_preferences(
    prefs: UserPreferences,
    *,
    operator_home: Path | None = None,
    surface: str,
    path: Path | None = None,
) -> ApplyResult:
    """Write allowed tables into config.toml and optionally fence ~/.zshrc."""

    validated = validate_preferences(prefs)
    resolved = path or config_path(operator_home=operator_home)
    created_file = not resolved.is_file()
    existing_tables = tuple(_load_toml(resolved).keys()) if not created_file else ()
    try:
        visible = resolved.lstat()
    except FileNotFoundError:
        existing = b""
        mode = 0o600
        payload: dict[str, Any] = {}
    except OSError as exc:
        raise UserOnboardingError(
            f"cannot inspect config at {resolved}: {exc}"
        ) from exc
    else:
        if resolved.is_symlink() or not resolved.is_file():
            raise UserOnboardingError(
                f"config.toml is not a stable regular file: {resolved}"
            )
        try:
            existing = resolved.read_bytes()
        except OSError as exc:
            raise UserOnboardingError(
                f"cannot read config at {resolved}: {exc}"
            ) from exc
        mode = 0o600 if stat_mode(visible.st_mode) == 0 else stat_mode(visible.st_mode)
        payload = _decode_toml(existing, resolved)

    seeded_server = False
    if "server" not in payload:
        _, seeded_server = seed_server_config(
            ServerConfig(), resolved, operator_home=operator_home
        )
        existing = resolved.read_bytes()
        mode = stat_mode(resolved.stat().st_mode)
        payload = _decode_toml(existing, resolved)

    raw = existing.decode("utf-8") if existing else ""
    raw = _upsert_table(
        raw, "terminal", {"quick_cmd_profile": validated.quick_cmd_profile}
    )
    raw = _upsert_table(
        raw, "housekeeping", {"enabled": validated.housekeeping_enabled}
    )
    completed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
    raw = _upsert_table(
        raw,
        "onboarding",
        {
            "completed": True,
            "completed_at": completed_at,
            "surface": surface,
            "first_agent": validated.first_agent,
            "ensure_zshrc": validated.ensure_zshrc,
        },
    )
    _atomic_write(resolved, raw.encode("utf-8"), mode=mode)

    zshrc_action = "skipped"
    if validated.ensure_zshrc:
        home = operator_home if operator_home is not None else Path.home()
        zshrc_action = str(ensure_zshrc(home=home).get("action", "noop"))

    preserved = tuple(
        name
        for name in existing_tables
        if name not in {"terminal", "housekeeping", "onboarding", "server"}
    )
    return ApplyResult(
        path=resolved,
        created_file=created_file,
        seeded_server=seeded_server,
        quick_cmd_profile=validated.quick_cmd_profile,
        housekeeping_enabled=validated.housekeeping_enabled,
        ensure_zshrc=zshrc_action,
        first_agent=validated.first_agent,
        first_action=first_action_command(validated.first_agent),
        surface=surface,
        preserved_tables=preserved,
    )


def explain_result(result: ApplyResult, *, language: str = "en") -> str:
    """Human summary of what Finish wrote. This is the post-Finish contract."""

    copy = COPY[resolve_language(language)]
    seeded = (
        "seeded [server] because it was absent"
        if result.seeded_server
        else "left [server] untouched"
    )
    preserved = (
        f"preserved existing tables: {', '.join(result.preserved_tables)}"
        if result.preserved_tables
        else "no extra tables were present"
    )
    zsh = f"ensure-zshrc: {result.ensure_zshrc}"
    lines = [
        f"Wrote {result.path}",
        f"terminal.quick_cmd_profile = {result.quick_cmd_profile}",
        f"housekeeping.enabled = {str(result.housekeeping_enabled).lower()}",
        zsh,
        seeded,
        preserved,
        f"{copy['first_action']}: {result.first_action}",
        "Re-enter later with: vibecrafted config onboard",
    ]
    return "\n".join(lines)


def state_payload(
    *,
    operator_home: Path | None = None,
    language: str = "en",
    force: bool = False,
) -> dict[str, Any]:
    """JSON for GET /api/user-onboard."""

    prefs = current_preferences(operator_home=operator_home)
    complete = onboarding_is_complete(operator_home=operator_home)
    copy = COPY[resolve_language(language)]
    return {
        "schema": "vibecrafted.user-onboarding.v1",
        "language": resolve_language(language),
        "completed": complete,
        "force": force,
        "sections": list(SECTION_ORDER),
        "copy": copy,
        "preferences": {
            "quick_cmd_profile": prefs.quick_cmd_profile,
            "ensure_zshrc": prefs.ensure_zshrc,
            "housekeeping_enabled": prefs.housekeeping_enabled,
            "first_agent": prefs.first_agent,
        },
        "agents": list(FLEET_AGENTS),
        "profiles": sorted(VALID_QUICK_CMD_PROFILES),
        "first_action": first_action_command(prefs.first_agent),
        "config_path": str(config_path(operator_home=operator_home)),
    }


def build_html(
    *,
    language: str = "en",
    operator_home: Path | None = None,
    force: bool = False,
    finish_url: str | None = None,
) -> str:
    """Inline four-section wizard. Same writer as the TUI."""

    lang = resolve_language(language)
    copy = COPY[lang]
    boot = json.dumps(
        {
            **state_payload(operator_home=operator_home, language=lang, force=force),
            "finish_url": finish_url,
        }
    ).replace("</", "<\\/")
    agents = "\n".join(
        f'                    <option value="{agent}">{agent}</option>'
        for agent in FLEET_AGENTS
    )
    return f"""<!doctype html>
<html lang="{lang}">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{copy["title"]}</title>
    <style>
      :root {{
        --bg: #091016;
        --panel: rgba(14, 21, 29, 0.92);
        --border: rgba(197, 143, 101, 0.22);
        --copper: #d79a63;
        --stone: #d9d5c8;
        --text: #eef2f3;
        --muted: #96a8ae;
        --ok: #84d59a;
        --fail: #f48c7f;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        min-height: 100vh;
        background: linear-gradient(180deg, #0e151c 0%, #081016 100%);
        color: var(--text);
        font-family: "SF Mono", "JetBrains Mono", "IBM Plex Mono", monospace;
        padding: 24px;
      }}
      .shell {{ max-width: 760px; margin: 0 auto; }}
      .eyebrow {{ color: var(--copper); letter-spacing: 0.12em; font-size: 12px; }}
      h1, h2 {{ font-weight: 500; color: var(--stone); }}
      .slide {{ display: none; border: 1px solid var(--border); border-radius: 18px; padding: 24px; background: var(--panel); }}
      .slide.is-active {{ display: block; }}
      .lead {{ color: var(--muted); line-height: 1.55; }}
      label {{ display: block; margin: 14px 0; color: var(--stone); }}
      .row {{ display: flex; gap: 12px; margin-top: 24px; }}
      button, a.button {{
        font: inherit; border-radius: 999px; padding: 10px 18px; cursor: pointer;
        text-decoration: none; display: inline-block;
      }}
      .primary {{ background: var(--copper); color: #1a120c; border: 0; }}
      .secondary {{ background: transparent; color: var(--stone); border: 1px solid var(--border); }}
      .ok {{ color: var(--ok); white-space: pre-wrap; }}
      .fail {{ color: var(--fail); }}
      .progress {{ display: flex; gap: 8px; margin: 18px 0; padding: 0; list-style: none; }}
      .progress button {{ border: 1px solid var(--border); background: transparent; color: var(--muted); }}
      .progress button.is-active {{ color: var(--copper); border-color: var(--copper); }}
    </style>
  </head>
  <body>
    <main class="shell">
      <p class="eyebrow">⚒ Vibecrafted</p>
      <h1>{copy["title"]}</h1>
      <ol class="progress" id="progress"></ol>
      <article class="slide is-active" data-step="0">
        <h2>01 {copy["what_title"]}</h2>
        <p class="lead">{copy["what_body"]}</p>
      </article>
      <article class="slide" data-step="1">
        <h2>02 {copy["how_title"]}</h2>
        <p class="lead">{copy["how_body"]}</p>
      </article>
      <article class="slide" data-step="2">
        <h2>03 {copy["prefs_title"]}</h2>
        <p class="lead">{copy["prefs_body"]}</p>
        <form id="prefs">
          <label>{copy["profile_label"]}
            <select name="quick_cmd_profile" id="profile">
              <option value="product">{copy["profile_product"]}</option>
              <option value="personal">{copy["profile_personal"]}</option>
            </select>
          </label>
          <label><input type="checkbox" id="zshrc" checked> {copy["zshrc_label"]}</label>
          <label><input type="checkbox" id="housekeeping"> {copy["housekeeping_label"]}</label>
          <label>{copy["agent_label"]}
            <select id="agent">
{agents}
            </select>
          </label>
        </form>
      </article>
      <article class="slide" data-step="3">
        <h2>04 {copy["quick_title"]}</h2>
        <p class="lead">{copy["quick_body"]}</p>
        <p>{copy["apply_hint"]}</p>
        <p id="first-action"></p>
        <pre class="ok" id="result" hidden></pre>
        <p class="fail" id="error" hidden></p>
        <a class="button primary" id="continue-installer" href="/install" hidden>Continue to installer</a>
      </article>
      <div class="row">
        <button class="secondary" id="back" type="button">{copy["back"]}</button>
        <button class="secondary" id="cancel" type="button">{copy["cancel"]}</button>
        <button class="primary" id="next" type="button">{copy["continue"]}</button>
      </div>
    </main>
    <script>
      window.__BOOT__ = {boot};
      const boot = window.__BOOT__;
      const slides = Array.from(document.querySelectorAll('.slide'));
      const progress = document.getElementById('progress');
      const titles = {json.dumps([COPY[lang]["what_title"], COPY[lang]["how_title"], COPY[lang]["prefs_title"], COPY[lang]["quick_title"]])};
      titles.forEach((title, index) => {{
        const item = document.createElement('li');
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = String(index + 1).padStart(2, '0') + ' ' + title;
        button.addEventListener('click', () => setStep(index));
        item.appendChild(button);
        progress.appendChild(item);
      }});
      let step = 0;
      const profile = document.getElementById('profile');
      const zshrc = document.getElementById('zshrc');
      const housekeeping = document.getElementById('housekeeping');
      const agent = document.getElementById('agent');
      profile.value = boot.preferences.quick_cmd_profile;
      zshrc.checked = Boolean(boot.preferences.ensure_zshrc);
      housekeeping.checked = Boolean(boot.preferences.housekeeping_enabled);
      agent.value = boot.preferences.first_agent;
      function firstAction() {{
        return 'vibecrafted init ' + agent.value;
      }}
      function setStep(next) {{
        step = Math.max(0, Math.min(next, 3));
        slides.forEach((slide) => slide.classList.toggle('is-active', Number(slide.dataset.step) === step));
        Array.from(progress.querySelectorAll('button')).forEach((button, index) => {{
          button.classList.toggle('is-active', index === step);
        }});
        document.getElementById('back').disabled = step === 0;
        document.getElementById('next').textContent = step === 3 ? {json.dumps(copy["finish"])} : {json.dumps(copy["continue"])};
        document.getElementById('first-action').textContent = {json.dumps(copy["first_action"])} + ': ' + firstAction();
      }}
      document.getElementById('back').addEventListener('click', () => setStep(step - 1));
      document.getElementById('next').addEventListener('click', async () => {{
        if (step < 3) {{ setStep(step + 1); return; }}
        const error = document.getElementById('error');
        const result = document.getElementById('result');
        error.hidden = true;
        try {{
          const response = await fetch('/api/user-onboard', {{
            method: 'POST',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{
              quick_cmd_profile: profile.value,
              ensure_zshrc: zshrc.checked,
              housekeeping_enabled: housekeeping.checked,
              first_agent: agent.value,
            }}),
          }});
          const payload = await response.json();
          if (!response.ok) {{
            error.hidden = false;
            error.textContent = payload.error || 'apply failed';
            return;
          }}
          result.hidden = false;
          result.textContent = payload.explanation;
          if (boot.finish_url) {{
            const continuation = document.getElementById('continue-installer');
            continuation.href = boot.finish_url;
            continuation.hidden = false;
          }}
        }} catch (exc) {{
          error.hidden = false;
          error.textContent = String(exc);
        }}
      }});
      document.getElementById('cancel').addEventListener('click', async () => {{
        await fetch('/api/user-onboard/cancel', {{ method: 'POST' }});
        document.getElementById('result').hidden = false;
        document.getElementById('result').textContent = {json.dumps(copy["cancelled"])};
      }});
      setStep(0);
    </script>
  </body>
</html>
"""


def run_tui(
    *,
    operator_home: Path | None = None,
    force: bool = False,
    language: str | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Interactive four-section TUI. Writes config.toml only on Finish."""

    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    lang = resolve_language(language)
    copy = COPY[lang]
    blocked = wizard_blocked_reason(stdin=in_stream, stdout=out_stream)
    if blocked:
        print(blocked, file=out_stream)
        return 2
    if onboarding_is_complete(operator_home=operator_home) and not force:
        print(copy["already"], file=out_stream)
        print(copy["reenter"], file=out_stream)
        prefs = current_preferences(operator_home=operator_home)
        print(
            f"{copy['first_action']}: {first_action_command(prefs.first_agent)}",
            file=out_stream,
        )
        return 0
    prefs = current_preferences(operator_home=operator_home)
    try:
        print(f"⚒ {copy['title']}", file=out_stream)
        print(file=out_stream)
        print(f"01 {copy['what_title']}", file=out_stream)
        print(copy["what_body"], file=out_stream)
        if _tui_cancel_or_eof(copy["prompt_continue"], in_stream, out_stream):
            print(copy["cancelled"], file=out_stream)
            return 0
        print(file=out_stream)
        print(f"02 {copy['how_title']}", file=out_stream)
        print(copy["how_body"], file=out_stream)
        if _tui_cancel_or_eof(copy["prompt_continue"], in_stream, out_stream):
            print(copy["cancelled"], file=out_stream)
            return 0
        print(file=out_stream)
        print(f"03 {copy['prefs_title']}", file=out_stream)
        print(copy["prefs_body"], file=out_stream)
        profile = _prompt_choice(
            f"{copy['profile_label']} [product/personal] ({prefs.quick_cmd_profile}): ",
            valid=VALID_QUICK_CMD_PROFILES,
            default=prefs.quick_cmd_profile,
            stdin=in_stream,
            stdout=out_stream,
        )
        if profile is None:
            print(copy["cancelled"], file=out_stream)
            return 0
        zshrc = _prompt_bool(
            f"{copy['zshrc_label']} [{'Y/n' if prefs.ensure_zshrc else 'y/N'}]: ",
            default=prefs.ensure_zshrc,
            stdin=in_stream,
            stdout=out_stream,
        )
        if zshrc is None:
            print(copy["cancelled"], file=out_stream)
            return 0
        housekeeping = _prompt_bool(
            f"{copy['housekeeping_label']} [{'Y/n' if prefs.housekeeping_enabled else 'y/N'}]: ",
            default=prefs.housekeeping_enabled,
            stdin=in_stream,
            stdout=out_stream,
        )
        if housekeeping is None:
            print(copy["cancelled"], file=out_stream)
            return 0
        agent = _prompt_choice(
            f"{copy['agent_label']} [{'|'.join(FLEET_AGENTS)}] ({prefs.first_agent}): ",
            valid=set(FLEET_AGENTS),
            default=prefs.first_agent,
            stdin=in_stream,
            stdout=out_stream,
        )
        if agent is None:
            print(copy["cancelled"], file=out_stream)
            return 0
        chosen = UserPreferences(
            quick_cmd_profile=profile,
            ensure_zshrc=zshrc,
            housekeeping_enabled=housekeeping,
            first_agent=agent,
        )
        print(file=out_stream)
        print(f"04 {copy['quick_title']}", file=out_stream)
        print(copy["quick_body"], file=out_stream)
        print(f"{copy['first_action']}: {first_action_command(chosen.first_agent)}")
        apply = _prompt_bool(
            copy["prompt_apply"],
            default=True,
            stdin=in_stream,
            stdout=out_stream,
        )
        if not apply:
            print(copy["cancelled"], file=out_stream)
            return 0
        result = apply_preferences(
            chosen, operator_home=operator_home, surface="cli-tui"
        )
        print(explain_result(result, language=lang), file=out_stream)
        return 0
    except (EOFError, KeyboardInterrupt):
        print(file=out_stream)
        print(copy["cancelled"], file=out_stream)
        return 0
    except (UserOnboardingError, ServerConfigError) as exc:
        print(f"error: {exc}", file=out_stream)
        return 1


def serve_http(
    *,
    operator_home: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    language: str | None = None,
    force: bool = False,
    open_browser: bool = True,
    serve_forever: bool = True,
) -> tuple[UserOnboardHTTPServer, str]:
    """Local loopback wizard. Same writer as the TUI."""

    bind = _loopback_host(host)
    lang = resolve_language(language)
    server = UserOnboardHTTPServer(
        (bind, port),
        operator_home=operator_home,
        language=lang,
        force=force,
    )
    bound_host, bound_port = server.server_address[:2]
    bound_host = (
        bound_host.decode() if isinstance(bound_host, bytes) else str(bound_host)
    )
    url = f"http://{bound_host}:{bound_port}/"
    if open_browser:
        _open_browser(url)
    if serve_forever:
        try:
            print(f"Vibecrafted user onboarding ready at {url}")
            print("Press Ctrl-C to stop the local server.")
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping user onboarding.")
        finally:
            server.server_close()
    return server, url


def dispatch_config_onboard(args: Any) -> int:
    """CLI owner for `vibecrafted config onboard`."""

    argv = sys.argv[1:]
    if getattr(args, "json", False):
        print(
            "error: user onboarding is interactive; --json does not host the wizard",
            file=sys.stderr,
        )
        return 2
    force = True
    language = resolve_language()
    if getattr(args, "http", False):
        blocked = wizard_blocked_reason(argv, require_tty=False)
        if blocked and is_noninteractive_env():
            print(f"error: {blocked}", file=sys.stderr)
            return 2
        try:
            serve_http(
                operator_home=None,
                host=str(getattr(args, "host", "127.0.0.1")),
                port=int(getattr(args, "port", 0) or 0),
                language=language,
                force=force,
                open_browser=not bool(getattr(args, "no_open", False)),
            )
        except UserOnboardingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    return run_tui(operator_home=None, force=force, language=language)


def maybe_first_interactive_config() -> int | None:
    """Start the TUI on bare `vibecrafted config` when onboarding is incomplete."""

    if is_noninteractive_env() or not stdio_is_interactive():
        return None
    if onboarding_is_complete(operator_home=None):
        return None
    return run_tui(operator_home=None)


class UserOnboardHTTPServer(ThreadingHTTPServer):
    """Loopback HTTP wizard carrying operator home and language."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        operator_home: Path | None,
        language: str,
        force: bool,
    ) -> None:
        super().__init__(server_address, UserOnboardRequestHandler)
        self.operator_home = operator_home
        self.language = language
        self.force = force
        self.cancelled = False
        self.last_result: ApplyResult | None = None


class UserOnboardRequestHandler(BaseHTTPRequestHandler):
    """GET the four-section page; POST Finish to the shared writer."""

    server: UserOnboardHTTPServer

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/user-onboard":
            self._send_json(
                state_payload(
                    operator_home=self.server.operator_home,
                    language=self.server.language,
                    force=self.server.force,
                )
            )
            return
        if path in {
            "/",
            "/user",
            "/user/",
            "/en/user",
            "/en/user/",
            "/pl/user",
            "/pl/user/",
        }:
            language = "pl" if path.startswith("/pl/") else self.server.language
            html = build_html(
                language=language,
                operator_home=self.server.operator_home,
                force=self.server.force,
            )
            self._send_html(html)
            return
        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/user-onboard/cancel":
            self.server.cancelled = True
            self._send_json({"ok": True, "cancelled": True, "written": False})
            return
        if parsed.path != "/api/user-onboard":
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return
        if (
            onboarding_is_complete(operator_home=self.server.operator_home)
            and not self.server.force
        ):
            self._send_json(
                {
                    "error": "user onboarding already completed; pass --force to re-enter",
                    "completed": True,
                },
                status=HTTPStatus.CONFLICT,
            )
            return
        try:
            payload = self._read_payload()
            prefs = preferences_from_payload(payload)
            result = apply_preferences(
                prefs,
                operator_home=self.server.operator_home,
                surface="cli-http",
            )
        except (
            UserOnboardingError,
            ServerConfigError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return
        self.server.last_result = result
        self._send_json(
            {
                "ok": True,
                "cancelled": False,
                "path": str(result.path),
                "first_action": result.first_action,
                "explanation": explain_result(result, language=self.server.language),
                "seeded_server": result.seeded_server,
                "ensure_zshrc": result.ensure_zshrc,
                "preserved_tables": list(result.preserved_tables),
            }
        )

    def log_message(self, format: str, *args: object) -> None:
        return

    def _read_payload(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        content_type = self.headers.get("Content-Type", "")
        if "application/json" in content_type:
            loaded = json.loads(raw.decode("utf-8"))
            if not isinstance(loaded, dict):
                raise UserOnboardingError("JSON body must be an object")
            return loaded
        parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        return {key: values[-1] if values else "" for key, values in parsed.items()}

    def _send_html(self, payload: str, *, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(
        self, payload: dict[str, Any], *, status: HTTPStatus = HTTPStatus.OK
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def handle_installer_get(path: str, *, operator_home: Path | None = None) -> str | None:
    """HTML for installer_gui `/user` routes, or None when the path is not ours."""

    if path not in USER_HTML_PATHS:
        return None
    return build_html(
        language=language_from_path(path), operator_home=operator_home, force=True
    )


def apply_http_payload(
    payload: Mapping[str, Any],
    *,
    operator_home: Path | None = None,
    surface: str = "gui",
) -> dict[str, Any]:
    """Shared Finish path for installer_gui POST /api/user-onboard."""

    result = apply_preferences(
        preferences_from_payload(payload),
        operator_home=operator_home,
        surface=surface,
    )
    return {
        "ok": True,
        "cancelled": False,
        "path": str(result.path),
        "first_action": result.first_action,
        "explanation": explain_result(result),
        "seeded_server": result.seeded_server,
        "ensure_zshrc": result.ensure_zshrc,
        "preserved_tables": list(result.preserved_tables),
    }


def start_http_thread(
    *,
    operator_home: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    language: str = "en",
    force: bool = True,
) -> tuple[UserOnboardHTTPServer, str, threading.Thread]:
    """Background server for tests and installer probes."""

    server, url = serve_http(
        operator_home=operator_home,
        host=host,
        port=port,
        language=language,
        force=force,
        open_browser=False,
        serve_forever=False,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, url, thread


def _tui_cancel_or_eof(message: str, stdin: TextIO, stdout: TextIO) -> bool:
    """True when the operator cancelled or the TTY closed."""

    answer = _prompt(message, stdin, stdout)
    if answer == "":
        raise EOFError
    return _cancelled(answer)


def _loopback_host(host: str) -> str:
    if host not in LOOPBACK_HOSTS:
        raise UserOnboardingError(
            "user onboarding HTTP binds loopback only (127.0.0.1, ::1, localhost)"
        )
    return host


def _open_browser(url: str) -> None:
    import shutil
    import subprocess
    import webbrowser

    if sys.platform == "darwin" and shutil.which("open"):
        subprocess.Popen(
            ["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return
    webbrowser.open(url)


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise UserOnboardingError(f"cannot read config at {path}: {exc}") from exc
    return _decode_toml(raw, path)


def _decode_toml(raw: bytes, path: Path) -> dict[str, Any]:
    import tomllib

    try:
        payload = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise UserOnboardingError(f"invalid TOML in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise UserOnboardingError(f"config.toml must be a table: {path}")
    return payload


def stat_mode(mode: int) -> int:
    import stat as stat_mod

    return stat_mod.S_IMODE(mode)


def _format_toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    raise UserOnboardingError(f"unsupported config value: {value!r}")


def _upsert_table(raw: str, table: str, updates: Mapping[str, object]) -> str:
    """Replace or append keys in one top-level table; leave every other table."""

    lines = raw.splitlines()
    start: int | None = None
    end: int | None = None
    for idx, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if not match:
            continue
        name = match.group(1).strip()
        if name == table and start is None:
            start = idx
        elif start is not None and end is None:
            end = idx
            break
    rendered = [
        f"{key} = {_format_toml_value(value)}" for key, value in updates.items()
    ]
    if start is None:
        parts = list(lines)
        if parts and parts[-1].strip():
            parts.append("")
        parts.append(f"[{table}]")
        parts.extend(rendered)
        return "\n".join(parts).rstrip() + "\n"
    if end is None:
        end = len(lines)
    body = lines[start + 1 : end]
    remaining = dict(updates)
    rewritten: list[str] = []
    for line in body:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            rewritten.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remaining:
            indent = line[: len(line) - len(line.lstrip())]
            rewritten.append(
                f"{indent}{key} = {_format_toml_value(remaining.pop(key))}"
            )
        else:
            rewritten.append(line)
    for key, value in remaining.items():
        rewritten.insert(0, f"{key} = {_format_toml_value(value)}")
    merged = lines[: start + 1] + rewritten + lines[end:]
    return "\n".join(merged).rstrip() + "\n"


def _as_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        word = value.strip().lower()
        if word in {"1", "true", "yes", "on", "y", "t"}:
            return True
        if word in {"0", "false", "no", "off", "n", ""}:
            return False
    raise UserOnboardingError(f"expected a boolean, got {value!r}")


def _prompt(message: str, stdin: TextIO, stdout: TextIO) -> str:
    stdout.write(message)
    stdout.flush()
    return stdin.readline()


def _cancelled(answer: str) -> bool:
    return answer.strip().lower() in _CANCEL_WORDS


def _prompt_choice(
    message: str,
    *,
    valid: set[str] | frozenset[str],
    default: str,
    stdin: TextIO,
    stdout: TextIO,
) -> str | None:
    while True:
        answer = _prompt(message, stdin, stdout)
        if answer == "":
            raise EOFError
        text = answer.strip().lower()
        if text in _CANCEL_WORDS and text not in valid:
            return None
        if text == "":
            return default
        if text in valid:
            return text
        stdout.write(f"choose one of: {', '.join(sorted(valid))}\n")
        stdout.flush()


def _prompt_bool(
    message: str,
    *,
    default: bool,
    stdin: TextIO,
    stdout: TextIO,
) -> bool | None:
    while True:
        answer = _prompt(message, stdin, stdout)
        if answer == "":
            raise EOFError
        text = answer.strip().lower()
        if text in {"q", "quit", "cancel"}:
            return None
        if text == "":
            return default
        if text in {"y", "yes", "t", "true"}:
            return True
        if text in {"n", "no", "false"}:
            return False
        stdout.write("please answer y or n (q cancels)\n")
        stdout.flush()
