"""Package-API doctor: wraps the installer doctor and adds runtime health checks."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from .package_resources import (
    deck_path,
    release_contract_paths,
    runtime_path,
    skills_path,
)
from .vc_frame_delivery import (
    OPERATOR_SCRIPT_NAMES,
    tools_current_path,
    vc_frame_user_config_dir,
)

_INSTALLER_MODULE: Any | None = None


@dataclass(frozen=True)
class _Finding:
    """Duck-typed finding compatible with the installer's DoctorFinding."""

    level: str
    component: str
    message: str


def _vc_frame_windows_launcher_findings(path: Path) -> list[_Finding]:
    """Accept the Runtime Pack ``.cmd`` product entry that points at libexec."""
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError as exc:
        return [_Finding("warn", "vc-frame:path", f"cannot read {path}: {exc}")]
    lowered = head.lower()
    if (
        "vc-frame.exe" not in lowered
        and "libexec\\vc-frame" not in lowered
        and "libexec/vc-frame" not in lowered
    ):
        return [
            _Finding(
                "fail",
                "vc-frame:path",
                f"vc-frame on PATH ({path}) is not a Windows product .cmd "
                "wrapper that launches libexec\\vc-frame.exe. Reinstall the "
                "verified Runtime Pack.",
            )
        ]
    root = path.resolve(strict=False).parent.parent
    native = root / "libexec" / "vc-frame.exe"
    if not native.is_file():
        native = root / "libexec" / "vc-frame"
    if not native.is_file():
        return [
            _Finding(
                "fail",
                "vc-frame:path",
                f"Windows product wrapper on PATH ({path}) has no native "
                f"vc-frame beside the generation at {root / 'libexec'}. "
                "Reinstall the verified Runtime Pack.",
            )
        ]
    return [
        _Finding(
            "ok",
            "vc-frame:path",
            f"Windows product wrapper on PATH ({path} -> {native})",
        )
    ]


def _vc_frame_launcher_findings(
    which: Callable[[str], str | None] = shutil.which,
) -> list[_Finding]:
    """Check the platform entry and use installer admission for external macOS Frame."""
    resolved = which("vc-frame")
    if not resolved:
        return [
            _Finding(
                "warn",
                "vc-frame:path",
                (
                    "optional: vc-frame (cockpit) not on PATH — headless runs work "
                    "without it; it ships with the Vibecrafted desktop app, or "
                    "maintainers build it via `make install` with the vc-frame "
                    "checkout beside this repo"
                ),
            )
        ]
    path = Path(resolved)
    if path.suffix.lower() in {".cmd", ".bat"}:
        return _vc_frame_windows_launcher_findings(path)
    try:
        target = path.resolve()
    except OSError:
        target = path
    try:
        with path.open("rb") as stream:
            head = stream.read(4096).decode("utf-8", errors="ignore")
    except OSError as exc:
        return [_Finding("warn", "vc-frame:path", f"cannot read {path}: {exc}")]
    if not head.lstrip().startswith("#!"):
        if sys.platform == "darwin" and _is_native_executable(target):
            from .external_products import ProductUnavailable, resolve_frame

            # Validate precisely this PATH winner. The resolver checks Developer ID
            # before running --version and skips runtime-owned launchers.
            try:
                native = resolve_frame(search_path=str(path.absolute().parent))
            except ProductUnavailable as exc:
                return [_Finding("fail", "vc-frame:path", str(exc))]
            if native != target:
                return [
                    _Finding("fail", "vc-frame:path", f"Frame path changed: {path}")
                ]
            return [
                _Finding(
                    "ok", "vc-frame:path", f"verified external vc-frame at {native}"
                )
            ]
        if sys.platform == "win32":
            return [
                _Finding(
                    "fail",
                    "vc-frame:path",
                    f"vc-frame on PATH ({path}) is not a Windows product .cmd "
                    "wrapper that launches libexec\\vc-frame.exe. Reinstall the "
                    "verified Runtime Pack.",
                )
            ]
        return [
            _Finding(
                "fail",
                "vc-frame:path",
                f"vc-frame on PATH ({path}) is a raw binary, not the product "
                "wrapper. Claude/CLI will use TMPDIR sockets and overflow "
                "macOS sockaddr_un. Reinstall the verified Runtime Pack.",
            )
        ]
    pin_owner = path
    if "pin_darwin_socket_dir" not in head:
        exec_target = _launcher_exec_target(head)
        runtime_home = _runtime_home_root()
        target_head = ""
        if exec_target is not None and _is_inside(exec_target, runtime_home):
            try:
                target_head = exec_target.read_text(encoding="utf-8", errors="ignore")[
                    :4096
                ]
            except OSError:
                target_head = ""
        if "pin_darwin_socket_dir" not in target_head:
            return [
                _Finding(
                    "fail",
                    "vc-frame:path",
                    f"vc-frame on PATH ({path}) is a wrapper without the Darwin "
                    "/tmp socket pin. Update scripts/vc-frame-product-entry.sh "
                    "and reinstall the product entry.",
                )
            ]
        pin_owner = exec_target
    native = pin_owner.parent.parent / "libexec" / "vc-frame"
    if not _is_native_executable(native):
        return [
            _Finding(
                "fail",
                "vc-frame:path",
                f"product wrapper on PATH resolves through {pin_owner}, but its "
                f"generation has no native vc-frame at {native}. The wrapper is "
                "not a usable installation; install a complete Runtime Pack.",
            )
        ]
    kind = "symlink" if path.is_symlink() else "file"
    return [
        _Finding(
            "ok",
            "vc-frame:path",
            f"product wrapper on PATH ({kind} {path} -> {target}; pin={pin_owner})",
        )
    ]


def _is_native_executable(path: Path) -> bool:
    """Recognise the native provider without executing a potentially live TUI."""
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            return False
        with path.open("rb") as stream:
            magic = stream.read(4)
    except OSError:
        return False
    return magic == b"\x7fELF" or magic in {
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
    }


def _uv_tool_shim() -> Path:
    """Return the expected path of the uv-tool-installed `vibecrafted` shim."""
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / "uv" / "tools" / "vibecrafted" / "bin" / "vibecrafted"


def _loaded_checkout_root(package_dir: Path) -> Path | None:
    """Return the git checkout root when the loaded package is a living tree.

    A living tree is a monorepo layout (``<root>/vibecrafted-core/vibecrafted_core``
    plus ``<root>/scripts/vetcoders_install.py``) that still carries ``.git``.
    Staged generations copy the same layout without ``.git``, so the git probe is
    what separates "imported from the checkout" (cwd or an editable ``.pth``
    pointing at the source tree) from a genuine editable install elsewhere.
    """
    from .runtime_receipt import find_git_dir

    if package_dir.parent.name != "vibecrafted-core":
        return None
    root = package_dir.parent.parent
    if not (root / "scripts" / "vetcoders_install.py").is_file():
        return None
    return root if find_git_dir(package_dir) is not None else None


def _runtime_home_root() -> Path:
    """The installed runtime home, resolved — the ownership boundary for PATH.

    `docs/runtime/INSTALLED_RUNTIME_CAPSULE.md` states the gate in exactly these
    terms: doctor fails "when the public launcher resolves outside
    `~/.local/share/vibecrafted`". Ownership is the directory a launcher lands
    in, never the shape of its name.
    """
    from .runtime_paths import vibecrafted_runtime_home

    home = vibecrafted_runtime_home()
    try:
        return home.resolve(strict=True)
    except OSError:
        return home


def _is_inside(candidate: Path, root: Path) -> bool:
    """True when `candidate` is `root` itself or lives beneath it."""
    return candidate == root or root in candidate.parents


def _launcher_exec_target(head: str) -> Path | None:
    """Resolve the executable a generated bash launcher hands control to.

    `Vibecrafted.app` writes `~/.local/bin/<tool>` as a small env preamble ending
    in `exec '<runtime_root>/bin/<tool>' "$@"`. That wrapper is a regular file,
    so `resolve()` never reaches the runtime it actually runs — the `exec` line
    is its only honest statement of ownership. It is believed only when the
    named target really exists and is executable, so a wrapper cannot talk its
    way into an installed root it does not enter.
    """
    for line in reversed(head.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("exec "):
            continue
        try:
            argv = shlex.split(stripped)
        except ValueError:
            return None
        if len(argv) < 2:
            return None
        target = Path(argv[1])
        if not target.is_file() or not os.access(target, os.X_OK):
            return None
        try:
            return target.resolve(strict=True)
        except OSError:
            return None
    return None


def _entered_runtime_version(
    target: Path, runtime_home: Path
) -> tuple[Path, str] | None:
    """Read the VERSION of the runtime root the PATH launcher actually enters.

    Walks up from the exec target to the nearest ancestor inside the runtime
    home that carries a `VERSION` file — `releases/<version>/VERSION` for the
    app channel, the generation directory for the `make install` channel.
    """
    from .runtime_paths import read_version_file

    node = target.parent
    while _is_inside(node, runtime_home) and node != runtime_home:
        if (node / "VERSION").is_file():
            return node, read_version_file(node)
        node = node.parent
    return None


def _launcher_shim_findings(
    which: Callable[[str], str | None] = shutil.which,
) -> list[_Finding]:
    """Verify that `vibecrafted` enters an installed owner, never a checkout."""
    resolved = which("vibecrafted")
    if not resolved:
        return [
            _Finding(
                "warn",
                "launcher",
                "vibecrafted not found on PATH — run the installer or "
                "`uv tool install vibecrafted`",
            )
        ]
    path = Path(resolved)
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError as exc:
        return [_Finding("warn", "launcher", f"cannot read {path}: {exc}")]

    findings: list[_Finding] = []
    entered: tuple[Path, str] | None = None
    if "vibecrafted_core.cli" in head and "import main" in head:
        findings.append(
            _Finding("ok", "launcher", f"Python package entrypoint on PATH -> {path}")
        )
    elif head.lstrip().startswith("#!") and "bash" in head.splitlines()[0]:
        try:
            deck = path.resolve(strict=True)
        except OSError:
            deck = path
        runtime_home = _runtime_home_root()
        target = _launcher_exec_target(head)
        if _is_inside(deck, runtime_home):
            findings.append(
                _Finding(
                    "ok",
                    "launcher",
                    f"immutable runtime command deck on PATH -> {deck}",
                )
            )
        elif target is not None and _is_inside(target, runtime_home):
            findings.append(
                _Finding(
                    "ok",
                    "launcher",
                    f"installed runtime launcher on PATH -> {path} -> {target}",
                )
            )
            entered = _entered_runtime_version(target, runtime_home)
        else:
            shim = _uv_tool_shim()
            shim_hint = f" (uv-tool shim lives at {shim})" if shim.exists() else ""
            return [
                _Finding(
                    "fail",
                    "launcher",
                    f"vibecrafted on PATH ({path}) is a checkout/legacy bash deck: "
                    f"neither it nor the launcher it execs lands inside the "
                    f"installed runtime home ({runtime_home}){shim_hint}. "
                    "Reinstall so an installed owner wins PATH.",
                )
            ]
    else:
        findings.append(
            _Finding(
                "warn",
                "launcher",
                f"vibecrafted on PATH ({path}) is neither a package entrypoint "
                f"nor the known deck — verify the install channel",
            )
        )

    # Version identity: bare package VERSION (no +gSHA) means an unstamped
    # editable / living-tree checkout. Even when resolve lifts to the staged
    # stamp for --version honesty, surface the PATH shadow so doctor is not
    # "190 ok" while Homebrew editable wins the binary.
    from . import __file__ as package_file
    from . import __version__ as resolved_version
    from .runtime_paths import (
        read_staged_tools_version,
        read_version_file,
        version_is_stamped,
        vibecrafted_tools_home,
    )

    staged = read_staged_tools_version()
    package_dir = Path(package_file).resolve().parent
    package_version = read_version_file(package_dir)
    tools_home = vibecrafted_tools_home().resolve()
    package_outside_tools = tools_home not in package_dir.parents
    checkout_root = _loaded_checkout_root(package_dir)

    if not version_is_stamped(resolved_version):
        staged_hint = (
            f" Staged install stamp is {staged}."
            if version_is_stamped(staged)
            else " Run `make install` to stamp tools/vibecrafted-current."
        )
        cause_hint = (
            f"Cause: this process imported the living tree at {checkout_root} "
            f"(cwd inside the checkout, or an editable .pth pointing at it) — "
            f"re-run doctor from outside the checkout to read the installed "
            f"launcher."
            if checkout_root is not None
            else "Common cause: Homebrew/pip editable install of the living "
            "tree shadows ~/.local/bin (PATH order). Uninstall the "
            "editable package or put ~/.local/bin first."
        )
        findings.append(
            _Finding(
                "fail",
                "version",
                f"vibecrafted --version is unstamped ({resolved_version}) — "
                f"install identity must be X.Y.Z+gSHORTSHA.{staged_hint} "
                f"{cause_hint}",
            )
        )
    elif entered is not None and entered[1] not in ("unknown", resolved_version):
        entered_root, entered_version = entered
        findings.append(
            _Finding(
                "warn",
                "version",
                f"doctor resolves install identity {resolved_version}, but the "
                f"PATH launcher enters {entered_root} which is stamped "
                f"{entered_version}. Two installed runtimes are live and the "
                f"reported version is not the one that runs. Re-run the "
                f"installer for the channel you want to own PATH.",
            )
        )
    else:
        findings.append(
            _Finding("ok", "version", f"stamped install identity {resolved_version}")
        )

    if (
        package_outside_tools
        and not version_is_stamped(package_version)
        and version_is_stamped(staged)
    ):
        if checkout_root is None:
            findings.append(
                _Finding(
                    "fail",
                    "launcher",
                    f"loaded package tree is unstamped ({package_version} at "
                    f"{package_dir}) while make-install stamp is {staged}. "
                    f"PATH winner {path} is almost certainly a pip/Homebrew "
                    f"editable living-tree install. Uninstall it "
                    f"(`python3 -m pip uninstall vibecrafted`) or ensure "
                    f"~/.local/bin precedes Homebrew on PATH.",
                )
            )
        else:
            # Import came from the source checkout, not from a rogue install:
            # doctor cannot see the installed package while cwd (or an editable
            # .pth) puts the living tree first on sys.path. Never tell the
            # operator to uninstall a healthy install over a cwd artefact.
            launcher_is_installed_owner = any(
                finding.component == "launcher" and finding.level == "ok"
                for finding in findings
            )
            cwd_shadow_only = launcher_is_installed_owner and version_is_stamped(
                resolved_version
            )
            tail = (
                f"PATH launcher {path} itself resolves the stamped identity "
                f"{resolved_version}, so the install looks healthy — re-run "
                f"doctor from outside the checkout (e.g. `cd ~ && vibecrafted "
                f"doctor`) to verify the installed launcher. Do not uninstall "
                f"anything based on this finding."
                if cwd_shadow_only
                else f"PATH winner {path} is not a proven installed owner "
                f"either — re-run doctor from outside the checkout to verify "
                f"the installed launcher, and reinstall only if it still "
                f"reports an unstamped identity."
            )
            findings.append(
                _Finding(
                    "warn" if cwd_shadow_only else "fail",
                    "launcher",
                    f"loaded package tree is the living checkout at "
                    f"{checkout_root} ({package_version} at {package_dir}), "
                    f"not the make-install stamp {staged}. {tail}",
                )
            )
    elif version_is_stamped(staged) and resolved_version != staged:
        findings.append(
            _Finding(
                "warn",
                "version",
                f"resolved version {resolved_version} differs from staged "
                f"tools stamp {staged} — re-run make install or clear an "
                f"editable PATH shadow",
            )
        )

    return findings


def _codex_mcp_config_findings(config_path: Path | None = None) -> list[_Finding]:
    """Reject the known streamable-HTTP-to-SSE endpoint mismatch before startup."""

    path = (
        config_path
        or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    )
    if not path.is_file():
        return []
    try:
        payload = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [_Finding("warn", "codex:mcp-config", f"cannot parse {path}: {exc}")]
    servers = payload.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    findings: list[_Finding] = []
    for name, raw in sorted(servers.items()):
        if not isinstance(raw, dict):
            continue
        transport = str(raw.get("transport") or raw.get("type") or "").lower()
        url = str(raw.get("url") or "").rstrip("/")
        if transport == "streamable_http" and url.endswith(("/messages", "/sse")):
            findings.append(
                _Finding(
                    "fail",
                    "codex:mcp-config",
                    f"mcp_servers.{name} uses streamable_http with SSE-style endpoint "
                    f"{url}. Disable this alias or configure the server's real "
                    "streamable-HTTP endpoint; keep a verified stdio entry when that "
                    "is the service's supported transport.",
                )
            )
    if not findings:
        findings.append(
            _Finding("ok", "codex:mcp-config", "no obvious HTTP/SSE transport mismatch")
        )
    return findings


_LOCTREE_GUARD = "loctree_first_guard_v2"
_FOREIGN_HOME = re.compile(r"(?<![\w/])/(?:Users|home)/")
_GUARD_REFERENCE = re.compile(r"\bloctree_first_guard_v2\b")
_JSONC_TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_JSONC_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')

_PRIMARY_GUARD_CONFIGS = {
    "claude": (
        ".claude/settings.json",
        ({"Bash", "Grep"},),
        ({"Edit", "Write"},),
        (),
    ),
    "codex": (
        ".codex/hooks.json",
        ({"Bash"}, {"bash"}, {"exec_command"}),
        ({"Edit"}, {"edit"}, {"apply_patch"}),
        (),
    ),
    "agy": (
        ".gemini/config/hooks.json",
        ({"run_command", "grep_search"},),
        ({"edit_file", "write_file"}, {"replace_file_content", "write_to_file"}),
        ({"run_command", "call_mcp_tool"},),
    ),
}
_SECONDARY_GUARD_CONFIGS = {
    "gemini": (".gemini/settings.json",),
    "grok": (".grok/hooks", ".grok/settings.json"),
    "kimi": (".kimi-code/hooks", ".kimi/settings.json"),
    "junie": (".junie/settings.json",),
    "cursor": (".cursor/hooks.json",),
    "copilot": (".copilot/settings.json",),
    "omp": (".omp",),
    "opencode": (".config/opencode/opencode.json", ".config/opencode/opencode.jsonc"),
}


def _read_hook_config(path: Path) -> dict[str, Any]:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("config is not a regular file")
    source = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonc":
        source = _JSONC_TOKENS.sub(
            lambda token: " " if token[0].startswith("/") else token[0], source
        )
        source = _JSONC_TRAILING_COMMA.sub(
            lambda token: "" if token[0] == "," else token[0], source
        )
    try:
        payload = json.loads(source)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("invalid JSON") from None
    if not isinstance(payload, dict):
        raise TypeError("expected a JSON object")
    return payload


def _hook_enabled(value: dict[str, Any]) -> bool:
    return value.get("enabled") is not False and value.get("disabled") is not True


def _hook_commands(hooks: Any, matcher: str = "*") -> Iterator[tuple[str, str]]:
    """Read enabled command entries, including nested matcher groups."""
    if isinstance(hooks, list):
        for entry in hooks:
            yield from _hook_commands(entry, matcher)
    elif isinstance(hooks, dict) and _hook_enabled(hooks):
        selected = hooks.get("matcher") or matcher
        if not isinstance(selected, str):
            return
        command = hooks.get("command") or hooks.get("bash")
        if isinstance(command, str) and hooks.get("type", "command") == "command":
            yield selected, command
        elif "hooks" in hooks:
            yield from _hook_commands(hooks["hooks"], selected)


def _has_foreign_hook_home(value: str, home: Path) -> bool:
    return any(
        not value.startswith(f"{home}/", match.start())
        for match in _FOREIGN_HOME.finditer(value)
    )


def _local_guard_adapter(source: str, home: Path) -> str:
    """Read a local adapter as text without importing it or following it outside HOME."""
    if source.startswith(("~/", "$HOME/", "${HOME}/")):
        source = source.split("/", 1)[1]
    try:
        path = (home / source).resolve()
        if not path.is_relative_to(home) or not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")
    except (OSError, ValueError, RuntimeError):
        return ""


def _references_guard(source: str) -> bool:
    return any(
        _GUARD_REFERENCE.search(line)
        for line in source.splitlines()
        if not line.lstrip().startswith("#")
    )


def _guard_hook_command(command: str, home: Path) -> tuple[bool, bool, bool]:
    """Return whether the command invokes v2, requests recording, and names another HOME."""
    foreign = _has_foreign_hook_home(command, home)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return False, False, foreign
    invokes_guard = records = False
    for separator, words in groupby(tokens, lambda token: token.strip(";&|") == ""):
        if separator:
            continue
        argv = iter(words)
        program = next(argv)
        while (
            Path(program).name in {"env", "command"}
            or program in {"then", "else", "do", "*)"}
            or re.match(r"[A-Za-z_][A-Za-z0-9_]*=", program)
        ):
            program = next(argv, "")
        if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", Path(program).name):
            program = next(argv, "")
            while program in {"-B", "-E", "-I", "-s", "-S", "-u", "-m", "--"}:
                program = next(argv, "")
        is_guard = Path(program).name in {_LOCTREE_GUARD, f"{_LOCTREE_GUARD}.py"}
        if not is_guard and program.endswith(".py"):
            source = _local_guard_adapter(program, home)
            is_guard = _references_guard(source)
            if is_guard:
                foreign |= _has_foreign_hook_home(source, home)
        if is_guard:
            invokes_guard = True
            records |= any(flag in {"--record", "--context"} for flag in argv)
    return invokes_guard, records, foreign


def _primary_guard_problems(
    path: Path,
    home: Path,
    *,
    family: str,
    search: tuple[set[str], ...],
    edit: tuple[set[str], ...],
    record: tuple[set[str], ...],
) -> list[str]:
    config = _read_hook_config(path)
    hooks = config.get("hooks")
    if not _hook_enabled(config):
        bundles = []
    elif isinstance(hooks, dict):
        bundles = [hooks]
    else:
        # Agy also supports a file of named hook bundles.
        bundles = list(config.values()) if family == "agy" else []

    covered: dict[str, set[str]] = {"PreToolUse": set(), "PostToolUse": set()}
    foreign = False
    for event, tools in covered.items():
        for bundle in bundles:
            if not isinstance(bundle, dict) or not _hook_enabled(bundle):
                continue
            for matcher, command in _hook_commands(bundle.get(event)):
                invokes_guard, records, foreign_path = _guard_hook_command(
                    command, home
                )
                foreign |= foreign_path
                if invokes_guard and (event == "PreToolUse" or records):
                    pattern = matcher.strip().removeprefix("^").removesuffix("$")
                    tools.update(
                        tool.strip()
                        for tool in pattern.strip("()").removeprefix("?:").split("|")
                    )

    pre, post = covered["PreToolUse"], covered["PostToolUse"]
    problems = []
    if not ("*" in pre or ".*" in pre or any(required <= pre for required in search)):
        problems.append("missing PreToolUse search matcher invoking v2")
    if not ("*" in pre or ".*" in pre or any(required <= pre for required in edit)):
        problems.append("missing PreToolUse High Fan-In edit matcher invoking v2")
    if not post or (
        record
        and not (
            "*" in post or ".*" in post or any(required <= post for required in record)
        )
    ):
        problems.append("missing PostToolUse --record matcher invoking v2")
    if foreign:
        problems.append("foreign home path in hook command or adapter")
    return problems


def _secondary_guard_active(path: Path, home: Path) -> bool:
    if path.is_dir():
        candidates = sorted(path.iterdir())
        if path.name != "hooks" and (path / "hooks").is_dir():
            candidates.extend(sorted((path / "hooks").iterdir()))
        error = None
        for entry in candidates:
            if entry.suffix not in {".json", ".jsonc", ".py", ".sh"}:
                continue
            try:
                if entry.is_file() and _secondary_guard_active(entry, home):
                    return True
            except (OSError, RecursionError, TypeError, ValueError) as exc:
                error = exc
        if error is not None:
            raise error
        return False
    if path.suffix in {".py", ".sh"}:
        adapter = _local_guard_adapter(str(path), home)
        return bool(
            (path.stem == _LOCTREE_GUARD or _references_guard(adapter))
            and not _has_foreign_hook_home(adapter, home)
            and path.resolve().is_relative_to(home)
        )
    config = _read_hook_config(path)
    if not _hook_enabled(config):
        return False
    hooks = config.get("hooks", {})
    groups = hooks.values() if isinstance(hooks, dict) else [hooks]
    for group in groups:
        for _, command in _hook_commands(group):
            invokes_guard, _, foreign = _guard_hook_command(command, home)
            if invokes_guard and not foreign:
                return True
    plugins = config.get("plugin")
    return isinstance(plugins, list) and any(
        isinstance(plugin, str)
        and Path(plugin).stem == _LOCTREE_GUARD
        and not _has_foreign_hook_home(plugin, home)
        for plugin in plugins
    )


def _loctree_guard_parity_findings(
    *,
    home: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    guard_path: Path | None = None,
) -> list[_Finding]:
    """Check optional Loctree v2 hook coverage without running provider hooks."""
    resolved_home = (home or Path.home()).resolve()
    override = os.environ.get("LOCTREE_GUARD_PATH")
    script = guard_path or (
        Path(override).expanduser()
        if override
        else resolved_home / ".vibecrafted/hooks" / f"{_LOCTREE_GUARD}.py"
    )
    try:
        if not stat.S_ISREG(script.stat().st_mode):
            raise OSError("not a regular file")
        with script.open("rb"):
            pass
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return [
            _Finding(
                "fail",
                "loctree-guard:script",
                "v2 guard must be a readable regular file",
            )
        ]

    findings: list[_Finding] = []
    for family, (relative, search, edit, record) in _PRIMARY_GUARD_CONFIGS.items():
        try:
            problems = _primary_guard_problems(
                resolved_home / relative,
                resolved_home,
                family=family,
                search=search,
                edit=edit,
                record=record,
            )
        except FileNotFoundError:
            if not which(family):
                continue
            problems = ["config missing"]
        except (OSError, UnicodeError, RecursionError):
            problems = ["config unreadable or malformed"]
        except (TypeError, ValueError) as exc:
            problems = [str(exc)]
        findings.append(
            _Finding(
                "fail" if problems else "ok",
                f"loctree-guard:{family}",
                f"{relative}: "
                + (
                    ", ".join(problems)
                    if problems
                    else "v2 search, edit and recording hooks configured"
                ),
            )
        )

    for family, paths in _SECONDARY_GUARD_CONFIGS.items():
        if not which(family):
            continue
        problems = []
        for relative in paths:
            try:
                if _secondary_guard_active(resolved_home / relative, resolved_home):
                    findings.append(
                        _Finding(
                            "ok",
                            f"loctree-guard:{family}",
                            f"{relative}: v2 hook configured",
                        )
                    )
                    break
            except FileNotFoundError:
                continue
            except (OSError, UnicodeError, RecursionError):
                problems.append(f"{relative}: config unreadable or malformed")
            except (TypeError, ValueError) as exc:
                problems.append(f"{relative}: {exc}")
        else:
            message = f"{family} CLI is installed but has no active {_LOCTREE_GUARD} hook configured"
            if problems:
                message += f" ({', '.join(problems)})"
            findings.append(_Finding("warn", f"loctree-guard:{family}", message))
    return findings


def _server_supervision_findings(
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    config_factory: Callable[..., Any] | None = None,
    status_reader: Callable[[Any], Any] | None = None,
) -> list[_Finding]:
    """Fail closed when the macOS control-plane service is not truly supervised."""
    resolved_platform = sys.platform if platform is None else platform
    if resolved_platform != "darwin":
        return [
            _Finding(
                "ok",
                "server-supervisor",
                f"LaunchAgent supervision not applicable on {resolved_platform}",
            )
        ]

    # The public wrapper records the launcher used before it prepends the
    # immutable generation's bin directory to PATH and execs the Python CLI.
    # Re-running `which` after that handoff finds the inner deck, whose hash is
    # intentionally different from the LaunchAgent's declared launcher.
    declared_launcher = os.environ.get("VIBECRAFTED_DECLARED_LAUNCHER", "").strip()
    resolved_launcher = (
        declared_launcher
        if declared_launcher and Path(declared_launcher).is_file()
        else which("vibecrafted")
    )
    if not resolved_launcher:
        return [
            _Finding(
                "fail",
                "server-supervisor",
                "cannot verify supervised control plane because `vibecrafted` is "
                "not on PATH — reinstall Vibecrafted",
            )
        ]

    if config_factory is None or status_reader is None:
        from .server_supervisor import default_config, service_status

        config_factory = config_factory or default_config
        status_reader = status_reader or service_status

    try:
        # The launcher that wins PATH is the installed runtime authority.  A
        # leftover uv-tool shim may point at an older generation and must not
        # make doctor inspect a different service identity than the public
        # `vibecrafted server service status` command.
        service_launcher = Path(resolved_launcher)
        config = config_factory(launcher=service_launcher)
        status = status_reader(config)
    except (
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        ExpatError,
    ) as exc:
        return [
            _Finding(
                "fail",
                "server-supervisor",
                "cannot prove the installed control-plane supervisor healthy: "
                f"{exc}. Run `vibecrafted server service install`",
            )
        ]

    supervisor_pid = getattr(status, "supervisor_pid", None)
    if not bool(getattr(status, "installed", False)):
        # Never installed is not a broken install. Headless runs, observe,
        # await and reports work without the LaunchAgent; only the live
        # dashboard/server surface needs it. A stranger who never asked for a
        # daemon must not see a red line for one.
        return [
            _Finding(
                "warn",
                "server-supervisor",
                "optional: control-plane server service is not installed — "
                "headless runs, observe/await and reports work without it; "
                "for the live server/dashboard run "
                "`vibecrafted server service install`",
            )
        ]
    required = {
        "installed": True,
        "loaded": bool(getattr(status, "loaded", False)),
        "supervisor_live": bool(getattr(status, "supervisor_live", False)),
        "supervisor_verified": bool(getattr(status, "supervisor_verified", False)),
        "supervisor_service_managed": bool(
            getattr(status, "supervisor_service_managed", False)
        ),
        "build_current": bool(getattr(status, "build_current", False)),
        "pair_healthy": bool(getattr(status, "pair_healthy", False)),
        "supervisor_pid": supervisor_pid is not None,
    }
    failed = [name for name, healthy in required.items() if not healthy]
    if failed:
        return [
            _Finding(
                "fail",
                "server-supervisor",
                "control plane is not durably supervised "
                f"(failed: {', '.join(failed)}). Run "
                "`vibecrafted server service install` and re-run doctor",
            )
        ]

    return [
        _Finding(
            "ok",
            "server-supervisor",
            "verified LaunchAgent-managed supervisor and healthy server/guardian "
            f"pair (pid={supervisor_pid}, current build)",
        )
    ]


def _repo_root_from_source() -> Path | None:
    """Return the monorepo root when this package is loaded from a checkout."""
    package_root = Path(__file__).resolve().parents[1]
    candidate = package_root.parent if package_root.name == "vibecrafted-core" else None
    if candidate and (candidate / "scripts" / "vetcoders_install.py").is_file():
        return candidate
    return None


def _installer_module() -> Any:
    """Lazily load and cache the `vetcoders_install` module (checkout or import)."""
    global _INSTALLER_MODULE
    if _INSTALLER_MODULE is not None:
        return _INSTALLER_MODULE

    repo_root = _repo_root_from_source()
    if repo_root is not None:
        installer_path = repo_root / "scripts" / "vetcoders_install.py"
        spec = importlib.util.spec_from_file_location(
            "vibecrafted_runtime_vetcoders_install", installer_path
        )
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(f"Cannot load installer module: {installer_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        previous_path = list(sys.path)
        try:
            sys.path.insert(0, str(repo_root))
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec.name, None)
            raise
        finally:
            sys.path[:] = previous_path
        _INSTALLER_MODULE = module
        return module

    import vetcoders_install

    _INSTALLER_MODULE = vetcoders_install
    return vetcoders_install


def _packaged_asset_findings() -> list[_Finding]:
    """Verify runtime, UI and release-trust assets under the installed package."""
    checks = [
        (
            "runtime",
            runtime_path() / "scripts" / "await.sh",
            "packaged runtime scripts present",
        ),
        (
            "skills",
            skills_path() / "vc-justdo" / "SKILL.md",
            "packaged canonical skills present",
        ),
        ("deck", deck_path(), "packaged command deck present"),
    ]
    release_assets = release_contract_paths()
    checks.extend(
        (
            "release-contract",
            path,
            f"packaged release contract present: {path.name}",
        )
        for path in release_assets
    )
    findings: list[_Finding] = []
    for component, path, ok_message in checks:
        if path.is_file() and not path.is_symlink():
            findings.append(_Finding("ok", component, ok_message))
        else:
            findings.append(
                _Finding("fail", component, f"missing package asset: {path}")
            )
    return findings


def _config_entry_matches(
    candidate: Path, expected: Path, *, local_kdl: list[str] | None = None
) -> bool:
    """Require exact shipped contents. Optionally report additional flat KDL files."""

    def inventory(root: Path) -> dict[str, tuple[str, str, int]] | None:
        if root.is_symlink():
            return None
        if root.is_file():
            try:
                return {
                    ".": (
                        "file",
                        hashlib.sha256(root.read_bytes()).hexdigest(),
                        root.stat().st_mode & 0o777,
                    )
                }
            except OSError:
                return None
        if not root.is_dir():
            return None
        entries: dict[str, tuple[str, str, int]] = {}
        for path in sorted(root.rglob("*")):
            if path.name == ".DS_Store":
                continue
            if path.is_symlink():
                return None
            relative = path.relative_to(root).as_posix()
            if path.is_dir():
                entries[relative] = ("dir", "", path.stat().st_mode & 0o777)
            elif path.is_file():
                try:
                    entries[relative] = (
                        "file",
                        hashlib.sha256(path.read_bytes()).hexdigest(),
                        path.stat().st_mode & 0o777,
                    )
                except OSError:
                    return None
            else:
                return None
        return entries

    try:
        candidate_inventory = inventory(candidate)
        defaults = inventory(expected)
        if candidate_inventory is None or defaults is None:
            return False
        if local_kdl is None:
            return candidate_inventory == defaults
        extras = candidate_inventory.keys() - defaults.keys()
        if any(
            "/" in name
            or not name.endswith(".kdl")
            or candidate_inventory[name][0] != "file"
            for name in extras
        ):
            return False
        if not defaults.items() <= candidate_inventory.items():
            return False
        local_kdl.extend(sorted(extras))
        return True
    except OSError:
        return False


def _runtime_config_generation(tools_home: Path | None = None) -> Path:
    """Inspect the launcher's selected generation; never select a dev config."""
    selected = (
        os.environ.get("VIBECRAFTED_RUNTIME_ROOT") if tools_home is None else None
    )
    root = Path(selected).expanduser() if selected else tools_current_path(tools_home)
    if not root.is_absolute():
        raise OSError(f"selected runtime path is not absolute: {root}")
    return root.resolve(strict=True)


def _vc_frame_delivery_findings(
    *,
    home: Path | None = None,
    tools_home: Path | None = None,
    path_env: str | None = None,
) -> list[_Finding]:
    """Check shipped assets and distinguish additional local KDL files."""
    findings: list[_Finding] = []
    view = vc_frame_user_config_dir(home)
    repair = (
        "run make install from the Vibecrafted checkout with your verified Runtime Pack"
    )
    try:
        generation = _runtime_config_generation(tools_home)
    except (OSError, RuntimeError) as exc:
        return [
            _Finding(
                "fail",
                "vc-frame:runtime",
                f"selected runtime unavailable: {exc}; {repair}",
            )
        ]
    generated = (
        generation / "vibecrafted-core/vibecrafted_core/runtime/generated/vc-frame"
    )
    for root in (view, generated):
        if not root.is_dir() or any(p.is_symlink() for p in (root, *root.parents)):
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:view",
                    f"missing or aliased physical config tree: {root}; {repair}",
                )
            )
    if findings:
        return findings
    for variable, expected in (
        ("VC_FRAME_CONFIG_DIR", view),
        ("VC_FRAME_CONFIG_FILE", view / "config.kdl"),
    ):
        selected = os.environ.get(variable)
        if selected and Path(selected).expanduser().absolute() != expected.absolute():
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:view",
                    f"{variable} routes outside product configuration at {expected}",
                )
            )

    names = {"config.kdl", "layouts", "themes", *OPERATOR_SCRIPT_NAMES}
    names.update(path.name for path in generated.iterdir() if path.name != ".DS_Store")
    for name in sorted(names):
        path, default = view / name, generated / name
        local_kdl = [] if name in {"layouts", "themes"} else None
        if name in {"layouts", "themes"}:
            expected_type = default.is_dir()
        elif name in {"config.kdl", *OPERATOR_SCRIPT_NAMES}:
            expected_type = default.is_file()
        else:
            expected_type = default.is_dir() or default.is_file()
        if (
            not expected_type
            or default.is_symlink()
            or (name in OPERATOR_SCRIPT_NAMES and not os.access(default, os.X_OK))
        ):
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:runtime",
                    f"missing, unusable or aliased shipped asset: {default}; {repair}",
                )
            )
            continue
        if name == "config.kdl":
            try:
                if not path.is_file() or path.is_symlink():
                    raise OSError("expected a physical config.kdl")
                text = path.read_text(encoding="utf-8")
                if not text.strip() or "\0" in text:
                    raise OSError("empty or invalid config text")
            except (OSError, UnicodeError) as exc:
                findings.append(
                    _Finding("fail", "vc-frame:view", f"{path}: {exc}; {repair}")
                )
                continue
            detail = (
                "shipped defaults"
                if _config_entry_matches(path, default)
                else "user preferences (configuration syntax not validated)"
            )
            findings.append(
                _Finding("ok", "vc-frame:view", f"physical {path}: {detail}")
            )
        elif not _config_entry_matches(path, default, local_kdl=local_kdl):
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:view",
                    f"missing, modified or misrouted owned asset: {path}; {repair}",
                )
            )
        elif local_kdl:
            findings.append(
                _Finding(
                    "warn",
                    "vc-frame:view",
                    f"shipped assets match at {path}, additional local KDL files: {', '.join(local_kdl)}",
                )
            )
        else:
            findings.append(
                _Finding(
                    "ok",
                    "vc-frame:view",
                    f"installed physical asset matches selected generation: {path}",
                )
            )
    findings.extend(_vc_frame_interaction_contract_findings(view, repair=repair))
    return findings


_REQUIRED_TERMINAL_SWITCHER_CHARS: tuple[tuple[str, str], ...] = (
    ("Cmd+Left", "\u001b[1;9D"),
    ("Cmd+Right", "\u001b[1;9C"),
    ("Cmd+Up", "\u001b[1;9A"),
    ("Cmd+Down", "\u001b[1;9B"),
    ("Cmd+Shift+.", "\u001b[46;10u"),
    ("Cmd+E", "\u001b[101;9u"),
    ("Cmd+N", "\u001b[110;9u"),
)


def _vc_frame_interaction_contract_findings(
    view: Path,
    *,
    repair: str,
) -> list[_Finding]:
    """Detect mouse-reporting, keyboard-protocol, and terminal-policy regressions."""
    findings: list[_Finding] = []
    config_toml = view / "config.toml"
    if config_toml.exists() or config_toml.is_symlink():
        try:
            if config_toml.is_symlink() or not config_toml.is_file():
                raise OSError("expected a physical config.toml")
            raw_toml = config_toml.read_text(encoding="utf-8")
            parsed_toml = tomllib.loads(raw_toml) if raw_toml.strip() else {}
        except (OSError, UnicodeError, ValueError) as exc:
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:mouse-mode",
                    f"{config_toml}: unreadable or invalid operator preferences ({exc}); {repair}",
                )
            )
        else:
            prefs = parsed_toml.get("preferences")
            if isinstance(prefs, dict) and prefs.get("mouse_mode") is False:
                findings.append(
                    _Finding(
                        "fail",
                        "vc-frame:mouse-mode",
                        f"{config_toml}: preferences.mouse_mode = false overrides config.kdl, "
                        "disabling clickable Sessions rail/tabs/buttons and turning wheel scroll "
                        f"into Up/Down arrows; set mouse_mode = true or {repair}",
                    )
                )

    config_kdl = view / "config.kdl"
    if config_kdl.is_file() and not config_kdl.is_symlink():
        try:
            active_kdl = "\n".join(
                line.split("//", 1)[0].strip()
                for line in config_kdl.read_text(encoding="utf-8").splitlines()
            )
        except (OSError, UnicodeError):
            active_kdl = ""
        if re.search(r"(?m)^mouse_mode\s+false\b", active_kdl):
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:mouse-mode",
                    f"{config_kdl}: mouse_mode false disables clickable Sessions rail/tabs/buttons "
                    f"and wheel scrolling; restore mouse_mode true or {repair}",
                )
            )
        if re.search(r"(?m)^support_kitty_keyboard_protocol\s+false\b", active_kdl):
            findings.append(
                _Finding(
                    "fail",
                    "vc-frame:mouse-mode",
                    f"{config_kdl}: support_kitty_keyboard_protocol false strands Cmd/Super "
                    f"navigation shortcuts; restore support_kitty_keyboard_protocol true or {repair}",
                )
            )

    policy_toml = view.parent / "terminal-policy.toml"
    if policy_toml.is_file() and not policy_toml.is_symlink():
        try:
            policy = tomllib.loads(policy_toml.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            findings.append(
                _Finding(
                    "fail",
                    "vc-terminal:policy",
                    f"{policy_toml}: invalid TOML ({exc}); {repair}",
                )
            )
        else:
            window = policy.get("window")
            if not isinstance(window, dict) or window.get("option_as_alt") != "Both":
                findings.append(
                    _Finding(
                        "warn",
                        "vc-terminal:policy",
                        f'{policy_toml}: window.option_as_alt is not "Both"; {repair}',
                    )
                )
            kb = policy.get("keyboard")
            bindings = kb.get("bindings", []) if isinstance(kb, dict) else []
            emitted = {
                b.get("chars")
                for b in bindings
                if isinstance(b, dict) and isinstance(b.get("chars"), str)
            }
            missing_keys = [
                label
                for label, seq in _REQUIRED_TERMINAL_SWITCHER_CHARS
                if seq not in emitted
            ]
            if missing_keys:
                findings.append(
                    _Finding(
                        "warn",
                        "vc-terminal:policy",
                        f"{policy_toml}: missing Cmd switcher bindings ({', '.join(missing_keys)}); {repair}",
                    )
                )
            mouse = policy.get("mouse")
            mouse_bindings = (
                mouse.get("bindings", []) if isinstance(mouse, dict) else []
            )
            if not mouse_bindings:
                findings.append(
                    _Finding(
                        "warn",
                        "vc-terminal:policy",
                        f"{policy_toml}: [mouse].bindings missing; {repair}",
                    )
                )
    return findings


def _vc_frame_truth_drift_findings(
    *,
    home: Path | None = None,
    tools_home: Path | None = None,
) -> list[_Finding]:
    """Verify sealed defaults against the generation's existing manifest.

    Host adaptation happened at install time. Today's PATH or checkout cannot
    redefine those defaults; doctor neither rematerializes nor repairs them.
    Product preferences are checked separately from immutable generation bytes.
    """
    try:
        generation = _runtime_config_generation(tools_home)
        installer = _installer_module()
        manifest, error = installer._load_runtime_generation_manifest(generation)
        if manifest is None:
            raise OSError(error or "missing runtime generation manifest")
        relative = (
            "vibecrafted-core/vibecrafted_core/runtime/generated/vc-frame/config.kdl"
        )
        path = generation / relative
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise OSError(f"aliased shipped defaults: {path}")
        expected = manifest["hashes"].get(relative)
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if not expected or actual != expected:
            raise OSError(
                f"shipped config.kdl differs from its generation manifest: {path}"
            )
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        return [
            _Finding(
                "fail",
                "vc-frame:truth",
                f"{exc}; reinstall the verified Runtime Pack",
            )
        ]
    return [
        _Finding(
            "ok",
            "vc-frame:truth",
            "shipped config.kdl matches the sealed generation manifest "
            f"at {generation}",
        )
    ]


_PS_SCAN_TIMEOUT_SEC = 10


def _run_ps_scan(runner: Callable[..., Any]) -> tuple[int, str, str]:
    """Run one process-table scan and return (rc, stdout, stderr). Never raises."""
    try:
        completed = runner(
            ["ps", "-axo", "pid=,comm="],
            check=False,
            capture_output=True,
            text=True,
            timeout=_PS_SCAN_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"ps timed out after {_PS_SCAN_TIMEOUT_SEC}s"
    except OSError as exc:
        return 127, "", str(exc)
    return (
        int(getattr(completed, "returncode", 1) or 0),
        str(getattr(completed, "stdout", "") or ""),
        str(getattr(completed, "stderr", "") or ""),
    )


def _live_vc_frame_servers(ps_output: str) -> tuple[list[tuple[int, str]], list[int]]:
    """Extract vc-frame server rows: (pid, path) pairs plus unresolvable pids.

    A row whose executable carries no path separator (Linux ``comm`` truncates
    to the bare command name) cannot be attributed to a generation directory;
    its pid is returned separately so the caller degrades honestly instead of
    guessing.
    """
    servers: list[tuple[int, str]] = []
    unresolved: list[int] = []
    for line in ps_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        pid_text, _, exe = stripped.partition(" ")
        exe = exe.strip()
        if not exe:
            continue
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if Path(exe).name != "vc-frame":
            continue
        if "/" in exe:
            servers.append((pid, exe))
        else:
            unresolved.append(pid)
    return servers, unresolved


def _vc_frame_server_generation(exe: str) -> str:
    """Name the generation a live vc-frame executable runs from.

    The app channel lays servers out as ``releases/<generation>/libexec/
    vc-frame``; for any other installed layout the generation directory is the
    nearest ancestor carrying a ``VERSION`` file. An executable that matches
    neither shape reports ``unknown`` rather than a guess.
    """
    parts = Path(exe).parts
    if "releases" in parts:
        index = parts.index("releases")
        if index + 1 < len(parts):
            return parts[index + 1]
    exe_path = Path(exe)
    if exe_path.is_file():
        for ancestor in exe_path.parents:
            if (ancestor / "VERSION").is_file():
                return ancestor.name
    return "unknown"


def _vc_frame_generation_split_findings(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] | None = None,
    generation_resolver: Callable[[], Path] | None = None,
) -> list[_Finding]:
    """Tripwire: live vc-frame servers must run from the active generation.

    Sessions silently outlive generations — the launcher already points at a
    newer release while every live vc-frame server still runs older bytes, so
    shipped fixes never reach the screen. Doctor measures and reports the
    split; restarting anything or refusing the stale server is a separate cut.
    """
    from .runtime_paths import GenerationResolutionError, resolve_active_generation

    hint = ""
    if which("diagnose-which"):
        hint = " A deeper report is available: run `diagnose-which vc-frame`."

    resolver = generation_resolver or resolve_active_generation
    try:
        active = resolver()
    except (GenerationResolutionError, OSError, RuntimeError) as exc:
        return [
            _Finding(
                "warn",
                "vc-frame:generation-split",
                f"inconclusive: cannot resolve the active generation ({exc}), "
                "so the generation-split tripwire cannot prove anything about "
                f"live vc-frame servers.{hint}",
            )
        ]

    rc, out, err = _run_ps_scan(runner or subprocess.run)
    if rc != 0:
        detail = (err or out).strip() or f"exit {rc}"
        return [
            _Finding(
                "warn",
                "vc-frame:generation-split",
                f"inconclusive: process scan unavailable ({detail}) — cannot "
                "prove live vc-frame servers match the active generation "
                f"{active.name}.{hint}",
            )
        ]

    servers, unresolved = _live_vc_frame_servers(out)
    if unresolved:
        return [
            _Finding(
                "warn",
                "vc-frame:generation-split",
                f"inconclusive: {len(unresolved)} live vc-frame process(es) "
                f"(pids {', '.join(str(pid) for pid in unresolved)}) have no "
                "resolvable executable path in the process scan — cannot "
                f"prove they match the active generation {active.name}.{hint}",
            )
        ]
    if not servers:
        return [
            _Finding(
                "ok",
                "vc-frame:generation-split",
                f"no live vc-frame servers — nothing claimed "
                f"(active generation {active.name})",
            )
        ]

    stale = [
        (pid, _vc_frame_server_generation(exe), exe)
        for pid, exe in servers
        if not _is_inside(Path(exe), active)
    ]
    if stale:
        rows = "; ".join(
            f"pid {pid} runs generation {generation} ({exe})"
            for pid, generation, exe in stale
        )
        return [
            _Finding(
                "warn",
                "vc-frame:generation-split",
                f"SPLIT: active generation is {active.name} but "
                f"{len(stale)} of {len(servers)} live vc-frame server(s) run "
                f"stale generations: {rows}. Sessions outlive generations "
                "and retain their original runtime. Open the active generation "
                "beside them with vc-start --new-host; existing sessions stay "
                f"intact. Doctor only reports.{hint}",
            )
        ]
    return [
        _Finding(
            "ok",
            "vc-frame:generation-split",
            f"all {len(servers)} live vc-frame server(s) match the active "
            f"generation {active.name}.{hint}",
        )
    ]


_RELEASE_REPO_DEFAULT = "vetcoders/vibecrafted"
_RELEASE_SOURCE_GATE_WORKFLOW = "Release source gate"
_RELEASE_OPERATOR_BUTTON = (
    "operator button: tag/publish "
    "(git tag -a v<VERSION> && git push origin v<VERSION>; "
    "wait for Release source gate green; then "
    "scripts/publish-vibecrafted-release.sh)"
)
_GH_TIMEOUT_SEC = 20


def _release_tag_from_version(version: str) -> str:
    """Map a VERSION file or GitHub tagName onto a comparable ``vX.Y.Z`` tag."""
    raw = version.strip()
    if not raw or raw == "unknown":
        return ""
    if raw[0] in "vV" and len(raw) > 1 and raw[1].isdigit():
        raw = raw[1:]
    plus = raw.find("+")
    if plus >= 0:
        raw = raw[:plus]
    raw = raw.strip()
    return f"v{raw}" if raw else ""


def _invoke_gh(
    argv: Sequence[str],
    *,
    runner: Callable[..., Any],
) -> tuple[int, str, str]:
    """Run one ``gh`` argv and return (rc, stdout, stderr). Never raises."""
    try:
        completed = runner(
            list(argv),
            check=False,
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"gh timed out after {_GH_TIMEOUT_SEC}s"
    except OSError as exc:
        return 127, "", str(exc)
    return (
        int(getattr(completed, "returncode", 1) or 0),
        str(getattr(completed, "stdout", "") or ""),
        str(getattr(completed, "stderr", "") or ""),
    )


def _release_drift_findings(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] | None = None,
    repo_root: Path | None = None,
    release_repo: str | None = None,
) -> list[_Finding]:
    """Compare local VERSION to GitHub Latest and the last source-gate run.

    This is the C7 release valve: doctor must not stay green while Latest is
    stuck on an old tag (last successful source gate was v3.5.0). Missing
    ``gh`` is a loud warn, never a fake pass. A mismatch or a non-success
    gate conclusion is red and names the tag/publish operator button.
    """
    run = runner or subprocess.run
    repo = (
        release_repo
        or os.environ.get("VIBECRAFTED_RELEASE_REPO")
        or _RELEASE_REPO_DEFAULT
    )
    root = repo_root if repo_root is not None else _repo_root_from_source()
    findings: list[_Finding] = []

    version = "unknown"
    version_path = (root / "VERSION") if root is not None else None
    if version_path is not None and version_path.is_file():
        try:
            version = version_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            findings.append(
                _Finding(
                    "fail",
                    "release:version",
                    f"cannot read {version_path}: {exc}. {_RELEASE_OPERATOR_BUTTON}",
                )
            )
            version = "unknown"
    expected_tag = _release_tag_from_version(version)
    if expected_tag:
        findings.append(
            _Finding(
                "ok",
                "release:version",
                f"local VERSION {version} ({version_path}) → expected tag {expected_tag}",
            )
        )
    else:
        findings.append(
            _Finding(
                "fail",
                "release:version",
                "local VERSION missing or empty "
                f"at {version_path or '(no checkout)'}. {_RELEASE_OPERATOR_BUTTON}",
            )
        )

    gh = which("gh")
    if not gh:
        missing = (
            "gh is not on PATH — cannot probe GitHub Latest vs VERSION. "
            "This is not a green pass; the release valve is unproven. "
            "Install GitHub CLI (https://cli.github.com/). "
            f"{_RELEASE_OPERATOR_BUTTON}"
        )
        findings.append(_Finding("warn", "release:github-latest", missing))
        findings.append(
            _Finding(
                "warn",
                "release:source-gate",
                "gh is not on PATH — cannot probe the latest "
                f"{_RELEASE_SOURCE_GATE_WORKFLOW} conclusion. "
                f"{_RELEASE_OPERATOR_BUTTON}",
            )
        )
        return findings

    latest_rc, latest_out, latest_err = _invoke_gh(
        [gh, "release", "view", "--repo", repo, "--json", "tagName"],
        runner=run,
    )
    latest_tag = ""
    if latest_rc == 0:
        try:
            payload = json.loads(latest_out)
        except json.JSONDecodeError as exc:
            findings.append(
                _Finding(
                    "fail",
                    "release:github-latest",
                    "gh release view returned unreadable JSON "
                    f"({exc}). {_RELEASE_OPERATOR_BUTTON}",
                )
            )
        else:
            if isinstance(payload, dict):
                latest_tag = str(payload.get("tagName") or "").strip()
            if not latest_tag:
                findings.append(
                    _Finding(
                        "fail",
                        "release:github-latest",
                        "gh release view returned no tagName. "
                        f"{_RELEASE_OPERATOR_BUTTON}",
                    )
                )
    else:
        detail = (latest_err or latest_out).strip() or f"exit {latest_rc}"
        findings.append(
            _Finding(
                "fail",
                "release:github-latest",
                f"gh release view failed ({detail}). {_RELEASE_OPERATOR_BUTTON}",
            )
        )

    if latest_tag:
        latest_norm = _release_tag_from_version(latest_tag)
        if expected_tag and latest_norm == expected_tag:
            findings.append(
                _Finding(
                    "ok",
                    "release:github-latest",
                    f"VERSION {version} matches GitHub Latest {latest_tag}",
                )
            )
        else:
            findings.append(
                _Finding(
                    "fail",
                    "release:github-latest",
                    f"VERSION {version} ≠ GitHub Latest {latest_tag} "
                    f"(expected {expected_tag or 'v<VERSION>'}). "
                    f"{_RELEASE_OPERATOR_BUTTON}",
                )
            )

    gate_rc, gate_out, gate_err = _invoke_gh(
        [
            gh,
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            _RELEASE_SOURCE_GATE_WORKFLOW,
            "--limit",
            "1",
            "--json",
            "conclusion,status,displayTitle,databaseId,headSha",
        ],
        runner=run,
    )
    if gate_rc != 0:
        detail = (gate_err or gate_out).strip() or f"exit {gate_rc}"
        findings.append(
            _Finding(
                "fail",
                "release:source-gate",
                f"gh run list for {_RELEASE_SOURCE_GATE_WORKFLOW} failed "
                f"({detail}). {_RELEASE_OPERATOR_BUTTON}",
            )
        )
        return findings
    try:
        gate_payload = json.loads(gate_out)
    except json.JSONDecodeError as exc:
        findings.append(
            _Finding(
                "fail",
                "release:source-gate",
                "gh run list returned unreadable JSON "
                f"({exc}). {_RELEASE_OPERATOR_BUTTON}",
            )
        )
        return findings
    if not isinstance(gate_payload, list) or not gate_payload:
        findings.append(
            _Finding(
                "fail",
                "release:source-gate",
                f"no {_RELEASE_SOURCE_GATE_WORKFLOW} run exists. "
                f"{_RELEASE_OPERATOR_BUTTON}",
            )
        )
        return findings
    row = gate_payload[0] if isinstance(gate_payload[0], dict) else {}
    conclusion = str(row.get("conclusion") or "").strip().lower()
    status = str(row.get("status") or "").strip().lower()
    title = str(row.get("displayTitle") or "").strip() or "(untitled)"
    run_id = row.get("databaseId")
    if conclusion == "success" and status in ("", "completed"):
        findings.append(
            _Finding(
                "ok",
                "release:source-gate",
                f"{_RELEASE_SOURCE_GATE_WORKFLOW} latest is success "
                f"({title}, run={run_id})",
            )
        )
    else:
        findings.append(
            _Finding(
                "fail",
                "release:source-gate",
                f"{_RELEASE_SOURCE_GATE_WORKFLOW} latest is "
                f"{conclusion or status or 'unknown'} ({title}, run={run_id}). "
                f"{_RELEASE_OPERATOR_BUTTON}",
            )
        )
    return findings


def _windows_unsupported_surface_findings(
    platform: str | None = None,
) -> list[_Finding]:
    """Declare POSIX-only surfaces explicitly on native Windows (never silent).

    These are informational ``ok`` findings so a clean Windows Runtime Pack
    install still reports 0 fail, while doctor text names the gap the same way
    LaunchAgent supervision is declared non-applicable off Darwin.
    """

    resolved_platform = sys.platform if platform is None else platform
    if resolved_platform != "win32":
        return []
    surfaces = (
        ("windows:pty", "PTY host shells"),
        ("windows:zsh", "zsh product profile / zsh plugins"),
        ("windows:flock", "fcntl flock install leases"),
        ("windows:rescue", "POSIX rescue/flock recovery path"),
        ("windows:voc", "voc / vc-o radio (Unix-domain mux transport)"),
        ("windows:vc-admin", "vc-admin (not shipped in the Windows Runtime Pack)"),
        ("windows:vc-procs", "vc-procs (not shipped in the Windows Runtime Pack)"),
        ("windows:vc-start", "vc-start (not shipped in the Windows Runtime Pack)"),
    )
    return [
        _Finding(
            "ok",
            component,
            f"{label}: not supported on Windows "
            "(use WSL2 for the POSIX path, or stay on the native Runtime Pack surfaces)",
        )
        for component, label in surfaces
    ]


def doctor_run(
    store_path: str | Path | None = None,
    state: Any | None = None,
    *,
    release: bool = False,
) -> list[Any]:
    """Run the existing Vibecrafted installer doctor through a package API."""
    try:
        installer = _installer_module()
    except ModuleNotFoundError:
        findings = _packaged_asset_findings()
    else:
        resolved_store = (
            Path(store_path)
            if store_path is not None
            else installer._canonical_store_path(installer.vibecrafted_home())
        )
        resolved_state = (
            state if state is not None else installer.InstallState.load(resolved_store)
        )
        findings = list(installer.run_doctor(resolved_store, resolved_state))
        findings.extend(_packaged_asset_findings())
    findings.extend(_launcher_shim_findings())
    findings.extend(_vc_frame_launcher_findings())
    findings.extend(_vc_frame_generation_split_findings())
    findings.extend(_codex_mcp_config_findings())
    findings.extend(_loctree_guard_parity_findings())
    findings.extend(_server_supervision_findings())
    findings.extend(_vc_frame_delivery_findings())
    findings.extend(_vc_frame_truth_drift_findings())
    findings.extend(_windows_unsupported_surface_findings())
    if release:
        findings.extend(_release_drift_findings())
    return findings


def doctor_summary(findings: Sequence[Any]) -> dict[str, Any]:
    """Reduce a findings sequence to ok/warn/fail counts plus a serialized list."""
    oks = sum(1 for finding in findings if finding.level == "ok")
    warnings = sum(1 for finding in findings if finding.level == "warn")
    failures = sum(1 for finding in findings if finding.level == "fail")
    healthy = failures == 0
    return {
        "ok": oks,
        "warnings": warnings,
        "failures": failures,
        "healthy": healthy,
        "authority": {
            "available": True,
            "healthy": healthy,
            "ok_count": oks,
            "failure_count": failures,
            "warning_count": warnings,
        },
        "findings": [
            {
                "level": finding.level,
                "component": finding.component,
                "message": finding.message,
            }
            for finding in findings
        ],
    }
