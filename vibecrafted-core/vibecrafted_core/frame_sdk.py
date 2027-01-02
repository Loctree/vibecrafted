"""Atomic client SDK helpers for `x9run frame` and `x9run sessions`.

Single canonical owner of:
- `x9run frame sessions --json` (`vibecrafted.frame_sessions.v1`)
- `x9run frame open --session <name> [--cwd <root>] [--json]` (`vibecrafted.frame_open.v1`)
- `x9run sessions --repo <root> [--agent <A>] [--limit N] --json` (`vibecrafted.sessions.v1`)

Reuses existing owners (`external_products`, `control_plane`, `aicx_session_chain`,
`vc-terminal-product-entry.sh`, `vc-frame-product-entry.sh`) without creating any
parallel runtime path.

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any
from xml.parsers.expat import ExpatError

from .control_plane import control_plane_home
from .external_products import ProductUnavailable, resolve_frame, resolve_terminal
from .server_config import config_path

FRAME_SESSIONS_SCHEMA = "vibecrafted.frame_sessions.v1"
FRAME_OPEN_SCHEMA = "vibecrafted.frame_open.v1"
SESSIONS_SCHEMA = "vibecrafted.sessions.v1"

_UNIFIED_URL_SESSION_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SESSION_NAME_RESERVED = frozenset({"operator", "vibecrafted", "resume"})


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _valid_frame_session_name(name: str) -> bool:
    trimmed = name.strip()
    if not trimmed or len(trimmed) > 24 or trimmed.startswith("-"):
        return False
    if "/" in trimmed or "\\" in trimmed or any(ord(ch) < 32 for ch in trimmed):
        return False
    return trimmed not in _SESSION_NAME_RESERVED


def _frame_env() -> dict[str, str]:
    env = dict(os.environ)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    sock_dir = (
        env.get("VC_FRAME_SOCKET_DIR")
        or env.get("ZELLIJ_SOCKET_DIR")
        or f"/tmp/vc-frame-{uid}"
    )
    env["VC_FRAME_SOCKET_DIR"] = sock_dir
    env["ZELLIJ_SOCKET_DIR"] = sock_dir
    config_dir = env.get("VC_FRAME_CONFIG_DIR") or str(
        Path.home() / ".config" / "vibecrafted" / "vc-frame"
    )
    env["VC_FRAME_CONFIG_DIR"] = config_dir
    config_file = env.get("VC_FRAME_CONFIG_FILE") or str(
        Path(config_dir) / "config.kdl"
    )
    if Path(config_file).is_file():
        env["VC_FRAME_CONFIG_FILE"] = config_file
    return env


def _parse_live_sessions(stdout: str) -> list[str]:
    sessions: list[str] = []
    seen: set[str] = set()
    for raw_line in _strip_ansi(stdout).splitlines():
        line = raw_line.strip()
        if not line or "EXITED" in line:
            continue
        first = line.split()[0]
        if first and first not in seen:
            seen.add(first)
            sessions.append(first)
    return sessions


def _parse_client_ids(stdout: str) -> list[int]:
    """Parse `vc-frame --session <S> action list-clients` rows cleanly."""
    clean = _strip_ansi(stdout)
    saw_header = False
    clients: list[int] = []
    for raw_line in clean.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not saw_header:
            if line.startswith("CLIENT_ID") and "PANE_ID" in line:
                saw_header = True
            continue
        token = line.split()[0]
        if token.isdigit():
            cid = int(token)
            if 1 <= cid <= 65535:
                clients.append(cid)
    return clients


def _session_client_ids(vc_frame: Path, session: str, env: dict[str, str]) -> list[int]:
    try:
        res = subprocess.run(
            [str(vc_frame), "--session", session, "action", "list-clients"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []
    return _parse_client_ids(res.stdout)


def _activate_vc_terminal_app() -> None:
    if sys.platform != "darwin":
        return
    app = Path("/Applications/vc-terminal.app")
    if app.is_dir():
        subprocess.run(
            ["/usr/bin/open", "-a", str(app)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )


def _resolve_product_entry_scripts() -> tuple[Path | None, Path | None]:
    """Locate canonical vc-terminal / vc-frame entry wrappers in runtime or checkout."""
    package_root = Path(__file__).resolve().parents[2]
    candidates = [
        package_root / "scripts",
        package_root.parent / "scripts",
        Path.home()
        / ".local"
        / "share"
        / "vibecrafted"
        / "tools"
        / "vibecrafted-current"
        / "scripts",
    ]
    term_entry: Path | None = None
    frame_entry: Path | None = None
    for scripts_dir in candidates:
        t = scripts_dir / "vc-terminal-product-entry.sh"
        f = scripts_dir / "vc-frame-product-entry.sh"
        if term_entry is None and t.is_file():
            term_entry = t
        if frame_entry is None and f.is_file():
            frame_entry = f
    return term_entry, frame_entry


def list_frame_sessions() -> dict[str, Any]:
    """Return canonical `vibecrafted.frame_sessions.v1` payload."""
    try:
        vc_frame = resolve_frame()
    except ProductUnavailable as exc:
        return {
            "schema": FRAME_SESSIONS_SCHEMA,
            "available": False,
            "sessions": [],
            "reason": str(exc),
        }
    env = _frame_env()
    try:
        res = subprocess.run(
            [str(vc_frame), "list-sessions"],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "schema": FRAME_SESSIONS_SCHEMA,
            "available": False,
            "sessions": [],
            "reason": str(exc),
        }
    # No running server exits non-zero on zellij/vc-frame; empty list is normal.
    sessions = _parse_live_sessions(res.stdout) if res.returncode == 0 else []
    return {
        "schema": FRAME_SESSIONS_SCHEMA,
        "available": True,
        "sessions": sessions,
    }


def _stable_frame_web_origin_configured() -> bool:
    """Mirror ToolDestinationConfiguration.parse, including errors in other tools."""

    def unquote(value: str) -> str:
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            return value[1:-1]
        return value

    destinations: dict[str, urllib.parse.SplitResult] = {}
    current_key = None
    inside_tools = False
    try:
        for line in config_path().read_text(encoding="utf-8").splitlines():
            quoted = False
            for index, char in enumerate(line):
                if char == '"':
                    quoted = not quoted
                elif char == "#" and not quoted:
                    line = line[:index]
                    break
            line = line.strip()
            if not line:
                continue
            if line.startswith("["):
                if not line.endswith("]"):
                    return False
                header = line[1:-1].strip()
                if header.startswith("[") and header.endswith("]"):
                    return False
                current_key = None
                inside_tools = header == "tools"
                if header.startswith("tools."):
                    current_key = unquote(header.removeprefix("tools.").strip())
                    if current_key not in {"slack-console", "vc-frame"}:
                        return False
                continue

            name, equals, value = line.partition("=")
            if not equals or inside_tools:
                return False
            if current_key is None:
                continue
            value = value.strip()
            if (
                unquote(name.strip()) != "url"
                or len(value) < 2
                or not (value.startswith('"') and value.endswith('"'))
            ):
                return False
            raw = value[1:-1]
            if not raw:
                continue
            if any(
                ch.isspace() or unicodedata.category(ch) in {"Cc", "Cf"} for ch in raw
            ):
                return False
            origin = urllib.parse.urlsplit(raw)
            if (
                origin.scheme not in {"http", "https"}
                or not origin.hostname
                or origin.username is not None
                or origin.password is not None
                or origin.port == 0
                or "?" in raw
                or "#" in raw
            ):
                return False
            destinations[current_key] = origin
    except (OSError, ValueError):
        return False

    frame = destinations.get("vc-frame")
    return frame is not None and frame.hostname in {"localhost", "127.0.0.1", "::1"}


def _supports_frame_open(plist_path: Path, scheme: str) -> bool:
    try:
        plist = plistlib.loads(plist_path.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError, ExpatError):
        return False
    if not isinstance(plist, dict) or plist.get("VCFrameOpenURLSupported") is not True:
        return False
    types = plist.get("CFBundleURLTypes")
    return isinstance(types, list) and any(
        isinstance(entry, dict)
        and isinstance(entry.get("CFBundleURLSchemes"), list)
        and scheme in entry["CFBundleURLSchemes"]
        for entry in types
    )


def _running_unified_vibecrafted_app() -> tuple[str, str] | None:
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "comm="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if result.returncode:
        return None
    processes = result.stdout.splitlines()
    for name, bundle_id, scheme in (
        (
            "Vibecrafted Nightly",
            "io.vetcoders.vibecrafted.nightly",
            "vibecrafted-nightly",
        ),
        ("Vibecrafted", "io.vetcoders.vibecrafted", "vibecrafted"),
    ):
        for path in processes:
            path = path.strip()
            if not path.endswith(f"/{name}.app/Contents/MacOS/{name}"):
                continue
            if not _supports_frame_open(
                Path(path).parent.parent / "Info.plist", scheme
            ):
                continue
            if (
                bundle_id == "io.vetcoders.vibecrafted"
                and not _stable_frame_web_origin_configured()
            ):
                continue
            return bundle_id, scheme
    return None


def open_frame_session(session: str, *, cwd: str = "") -> tuple[int, dict[str, Any]]:
    """Prefer a running unified app, then focus, switch, or open vc-terminal."""
    target = session.strip()
    if not _valid_frame_session_name(target):
        return 2, {
            "schema": FRAME_OPEN_SCHEMA,
            "ok": False,
            "session": target,
            "error": f"invalid vc-frame session name: {session!r}",
        }
    listing = list_frame_sessions()
    live_sessions: list[str] = list(listing.get("sessions") or [])
    unified = (
        _running_unified_vibecrafted_app()
        if target not in {".", ".."}
        and _UNIFIED_URL_SESSION_RE.fullmatch(target)
        and target in live_sessions
        else None
    )
    if unified is not None:
        bundle_id, scheme = unified
        url = f"{scheme}://frame/open?session={urllib.parse.quote(target, safe='')}"
        try:
            opened = subprocess.run(
                ["/usr/bin/open", "-b", bundle_id, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        else:
            if opened.returncode == 0:
                return 0, {
                    "schema": FRAME_OPEN_SCHEMA,
                    "ok": True,
                    "action": "focused",
                    "host": bundle_id,
                    "session": target,
                }

    try:
        vc_frame = resolve_frame()
    except ProductUnavailable as exc:
        return 1, {
            "schema": FRAME_OPEN_SCHEMA,
            "ok": False,
            "session": target,
            "error": str(exc),
        }
    env = _frame_env()

    # 1. If target session already has an attached viewer client -> focus host.
    if target in live_sessions:
        target_clients = _session_client_ids(vc_frame, target, env)
        if target_clients:
            _activate_vc_terminal_app()
            return 0, {
                "schema": FRAME_OPEN_SCHEMA,
                "ok": True,
                "action": "focused",
                "session": target,
                "client_ids": target_clients,
            }

    # 2. If another live session has a single attached viewer client -> switch cleanly.
    for other in live_sessions:
        if other == target:
            continue
        other_clients = _session_client_ids(vc_frame, other, env)
        if len(other_clients) == 1:
            cid = other_clients[0]
            try:
                switched = subprocess.run(
                    [
                        str(vc_frame),
                        "--session",
                        other,
                        "--client-id",
                        str(cid),
                        "action",
                        "switch-session",
                        target,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    env=env,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                switched = None
            if switched is not None and switched.returncode == 0:
                _activate_vc_terminal_app()
                return 0, {
                    "schema": FRAME_OPEN_SCHEMA,
                    "ok": True,
                    "action": "switched",
                    "session": target,
                    "from_session": other,
                    "client_id": cid,
                }

    # 3. Launch or admit a window through the canonical vc-terminal product entry.
    work_dir = Path(cwd).expanduser().resolve() if cwd.strip() else Path.cwd()
    if not work_dir.is_dir():
        work_dir = Path.home()
    term_entry, frame_entry = _resolve_product_entry_scripts()
    try:
        resolve_terminal()
    except ProductUnavailable as exc:
        return 1, {
            "schema": FRAME_OPEN_SCHEMA,
            "ok": False,
            "session": target,
            "error": str(exc),
        }

    frame_cmd: list[str] = (
        ["/bin/bash", str(frame_entry), "attach", "--create", target]
        if frame_entry is not None
        else [str(vc_frame), "attach", "--create", target]
    )
    if term_entry is None:
        return 1, {
            "schema": FRAME_OPEN_SCHEMA,
            "ok": False,
            "session": target,
            "error": "vc-terminal-product-entry.sh not found in installed runtime",
        }
    launch_argv = [
        "/bin/bash",
        str(term_entry),
        "--working-directory",
        str(work_dir),
        "-e",
        *frame_cmd,
    ]
    clean_env = {
        k: v for k, v in env.items() if not k.startswith(("VC_FRAME", "ZELLIJ"))
    }
    try:
        subprocess.Popen(
            launch_argv,
            cwd=str(work_dir),
            env=clean_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        return 1, {
            "schema": FRAME_OPEN_SCHEMA,
            "ok": False,
            "session": target,
            "error": f"could not spawn vc-terminal entry: {exc}",
        }
    return 0, {
        "schema": FRAME_OPEN_SCHEMA,
        "ok": True,
        "action": "opened",
        "session": target,
        "cwd": str(work_dir),
    }


def _same_repo_path(candidate: str, target_resolved: Path) -> bool:
    raw = candidate.strip()
    if not raw:
        return False
    try:
        resolved = Path(raw).expanduser().resolve()
    except OSError:
        return False
    return resolved == target_resolved


def _extract_session_title(row: dict[str, Any], agent: str, session_id: str) -> str:
    for key in ("title", "summary", "prompt_preview", "skill"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            cleaned = " ".join(val.strip().split())
            return cleaned[:100]
    return f"{agent} · {session_id[:12]}" if agent else session_id[:12]


def discover_repo_sessions(
    repo: str,
    *,
    agent: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    """Merge control-plane `runtime_runs/*/meta.json` and `aicx` session history."""
    bounded_limit = max(1, min(int(limit or 20), 50))
    target_root = Path(repo).expanduser().resolve()
    agent_filter = agent.strip().lower()

    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    runs_dir = control_plane_home() / "runtime_runs"
    if runs_dir.is_dir():
        meta_files = sorted(
            runs_dir.glob("*/meta.json"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )[:400]
        for meta_path in meta_files:
            try:
                row = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            row_agent = str(row.get("agent") or "").strip().lower()
            if agent_filter and row_agent != agent_filter:
                continue
            row_root = str(row.get("root") or row.get("repo") or row.get("cwd") or "")
            if not _same_repo_path(row_root, target_root):
                continue
            sid = ""
            for key in ("provider_session_id", "agent_session_id", "session_id"):
                val = str(row.get(key) or "").strip()
                if val:
                    sid = val
                    break
            if not sid:
                continue
            updated = str(
                row.get("updated_at")
                or row.get("finished_at")
                or row.get("started_at")
                or ""
            ).strip()
            run_id = str(row.get("run_id") or meta_path.parent.name).strip()
            title = _extract_session_title(row, row_agent, sid)
            dedupe_key = (row_agent, sid)
            existing = by_key.get(dedupe_key)
            if existing is None or updated > str(existing.get("updated_at") or ""):
                by_key[dedupe_key] = {
                    "session_id": sid,
                    "agent": row_agent,
                    "run_id": run_id,
                    "title": title,
                    "updated_at": updated,
                    "source": "control_plane",
                }

    # Merge native provider catalog from `aicx` when available (carries titles).
    aicx_bin = shutil.which("aicx")
    if aicx_bin:
        try:
            from .aicx_session_chain import CliSessionChain

            chain = CliSessionChain(aicx_bin)
            records = chain.list_sessions(
                project="",
                root=target_root,
                agent=agent_filter or None,
                hours=24 * 30,
                limit=bounded_limit,
            )
            for rec in records:
                rec_agent = str(rec.agent or "").strip().lower()
                if agent_filter and rec_agent != agent_filter:
                    continue
                sid = str(rec.session_id or "").strip()
                if not sid:
                    continue
                updated = str(rec.updated_at or "").strip()
                title = " ".join(str(rec.title or "").strip().split())[:100]
                dedupe_key = (rec_agent, sid)
                existing = by_key.get(dedupe_key)
                if existing is None:
                    by_key[dedupe_key] = {
                        "session_id": sid,
                        "agent": rec_agent,
                        "run_id": None,
                        "title": title or f"{rec_agent} · {sid[:12]}",
                        "updated_at": updated,
                        "source": "aicx",
                    }
                else:
                    if title and (
                        not existing.get("title")
                        or str(existing["title"]).startswith(f"{rec_agent} · ")
                    ):
                        existing["title"] = title
                    if updated > str(existing.get("updated_at") or ""):
                        existing["updated_at"] = updated
        except (OSError, RuntimeError, ValueError, TypeError):
            pass

    ordered = sorted(
        by_key.values(),
        key=lambda item: str(item.get("updated_at") or ""),
        reverse=True,
    )[:bounded_limit]
    return {
        "schema": SESSIONS_SCHEMA,
        "repo": str(target_root),
        "sessions": ordered,
    }
