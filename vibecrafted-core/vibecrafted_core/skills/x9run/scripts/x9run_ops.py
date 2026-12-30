#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""x9eval_ops.py — Integrator & Worker CLI helper for the x9eval skill.

Subcommands:
  route         Evaluate and rank concrete agent:model[:effort] slots from live
                provider quota/liveness telemetry, historical runtime_runs, W2
                audit-wave survival, and Blind Eval rubric scorecards.
  preflight     Verify repo baseline, plan frontmatter, band disjointness,
                COMPILE_EMBARGO grade, and telemetry-driven model eligibility.
  watch-inbox   One-way megaphone waiter for workers: watches the run's durable
                control-plane inbox (`vibecrafted message` / `x9run message`)
                until an unacknowledged message arrives or the parent worker exits.
  warn-worker   Enforce the 1-strike fair warning ("upomnienie") policy: sends
                a one-way megaphone message to a live run (or emits a resume
                fallback for a stopped run) and refuses a 2nd warning on the
                same run_id.
  audit-wave    Inspect settled runs (meta.json + transcript.log + worktree git
                state), detect COMPILE_EMBARGO violations and build/test litter,
                compute adaptive quorum (>=3 clean across >=2 model families),
                and write JSON + Markdown reports to files.
  cleanup-wave  Dry-run by default: inspect wave worktrees & cut/* branches for
                patch-equivalent integration before optional removal (--apply).

Stdlib-only Python 3.11+ executed via `uv run`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Paths & Runtime Resolution (x9run-first with vibecrafted fallback)
# ---------------------------------------------------------------------------


def resolve_state_home(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    for env_key in ("X9RUN_HOME", "X9EVAL_HOME", "VIBECRAFTED_HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val).expanduser().resolve()
    return (Path.home() / ".vibecrafted").resolve()


def _is_default_state_home(state_home: Path) -> bool:
    for env_key in ("X9RUN_HOME", "X9EVAL_HOME", "VIBECRAFTED_HOME"):
        val = os.environ.get(env_key, "").strip()
        if (
            val
            and Path(val).expanduser().resolve()
            != (Path.home() / ".vibecrafted").resolve()
        ):
            return False
    return state_home.resolve() == (Path.home() / ".vibecrafted").resolve()


def resolve_control_plane(state_home: Path) -> Path:
    return state_home / "control_plane"


def resolve_runs_dir(state_home: Path, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    return resolve_control_plane(state_home) / "runtime_runs"


def resolve_messages_dir(state_home: Path, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    return resolve_control_plane(state_home) / "messages"


def resolve_runner_cli() -> str:
    for candidate in ("x9run", "vibecrafted"):
        if shutil.which(candidate):
            return candidate
    return "vibecrafted"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_cmd(
    cmd: list[str], *, cwd: Path | None = None, timeout: int = 30
) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return cp.returncode, cp.stdout, cp.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Treat unreaped zombie processes ('Z' / 'Z+') as dead so background
    # helpers like watch-inbox release inherited pipes immediately on worker exit.
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen != -1:
                state_tok = raw[rparen + 2 :].split(" ", 1)[0]
                if state_tok.startswith("Z"):
                    return False
        except OSError:
            pass
    elif sys.platform != "win32":
        rc, out, _ = _run_cmd(["ps", "-o", "state=", "-p", str(pid)], timeout=2)
        if rc == 0 and out.strip().upper().startswith("Z"):
            return False
        if rc != 0 and not out.strip():
            return False
    return True


# ---------------------------------------------------------------------------
# COMPILE_EMBARGO Detectors (Executed Commands vs Prompt Text)
# ---------------------------------------------------------------------------

# Minor commands that deserve 1 fair warning ("upomnienie") rather than instant
# execution when no build/test artifacts were generated.
_MINOR_EMBARGO_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:"
    r"swift\s+(?:--version|package\s+--version)"
    r"|cargo\s+--version"
    r"|rustc\s+--version"
    r"|pytest\s+--version"
    r"|mypy\s+--version"
    r"|ruff\s+--version"
    r")(?:\s|$|[;&|]|\"|')"
)

# Full forbidden compilation / typechecking / testing / execution commands.
_MAJOR_EMBARGO_RE = re.compile(
    r"(?:^|[;&|]\s+|[;&]{1,2}\s*|\|\|\s*)(?:env\s+[^\s=]+=\S+\s+)*(?:"
    r"swift\s+(?:build|test|run)\b"
    r"|swiftc\b"
    r"|xcodebuild\b"
    r"|cargo\s+(?:build|check|test|clippy|run|bench|doc)\b"
    r"|rustc\b(?!\s+--version(?=\s|$|[;&|]))"
    r"|uv\s+(?:run|sync)\b"
    r"|pytest\b(?!\s+--version(?=\s|$|[;&|]))(?!\.)"
    r"|mypy\b(?!\s+--version(?=\s|$|[;&|]))(?!\.)"
    r"|ruff\s+(?:check|format)\b"
    r"|bandit\b"
    r"|make\s+(?:verify|test|check|lint|typecheck|security|build|install)\b"
    r"|docker\s+(?:build|compose)\b"
    r"|npm\s+(?:test|run\s+(?:build|test|lint|check))\b"
    r"|pnpm\s+(?:test|build|check|lint)\b"
    r"|python3?\s+-m\s+(?:pytest|mypy|unittest|py_compile|compileall)\b"
    r")"
)

_FORBIDDEN_BUILD_DIRS = (
    ".venv",
    "macos/.build",
    ".build",
    "target",
    "htmlcov",
    "dist",
    "build",
    "__pycache__",
)

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:tests?/.*|.*Tests?\.swift|test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(?:test|spec)\.[jt]sx?)$"
)


@dataclass(frozen=True)
class CommandMatch:
    severity: str  # "minor" | "major"
    command: str
    line_no: int


def _extract_executed_commands(transcript_path: Path) -> list[tuple[int, str]]:
    """Extract shell commands actually executed by the worker from transcript.log.

    Handles Claude stream-json (`tool_use` with `input.command`), Codex JSONL
    (`exec_command` / `shell` / `function_call` arguments with `cmd`/`command`),
    and AGY JSONL (`run_command` with `CommandLine`). Deliberately ignores
    plain prompt/assistant prose so mentioning a forbidden command in the brief
    or report never triggers a false positive.
    """
    commands: list[tuple[int, str]] = []
    if not transcript_path.is_file():
        return commands

    def _walk(obj: Any, line_no: int) -> None:
        if isinstance(obj, dict):
            # Claude / Anthropic tool_use
            if obj.get("type") == "tool_use" and str(obj.get("name") or "").lower() in {
                "bash",
                "run_command",
                "exec_command",
                "shell",
            }:
                inp = obj.get("input")
                if isinstance(inp, dict):
                    for key in ("command", "CommandLine", "cmd"):
                        val = inp.get(key)
                        if isinstance(val, str) and val.strip():
                            commands.append((line_no, val.strip()))
            # OpenAI Codex / Responses function_call or item.command_execution
            if obj.get("type") in {"command_execution", "local_shell_call"}:
                val = obj.get("command")
                if isinstance(val, str) and val.strip():
                    commands.append((line_no, val.strip()))
                elif isinstance(val, list):
                    commands.append((line_no, " ".join(str(x) for x in val)))
            if obj.get("type") == "function_call" and str(
                obj.get("name") or ""
            ).lower() in {
                "shell",
                "exec_command",
                "run_command",
                "bash",
            }:
                raw_args = obj.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                        if isinstance(parsed_args, dict):
                            for key in ("command", "cmd", "CommandLine"):
                                val = parsed_args.get(key)
                                if isinstance(val, str) and val.strip():
                                    commands.append((line_no, val.strip()))
                                elif isinstance(val, list):
                                    commands.append(
                                        (line_no, " ".join(str(x) for x in val))
                                    )
                    except json.JSONDecodeError:
                        pass
            # AGY tool_calls array entries
            if "CommandLine" in obj and isinstance(obj["CommandLine"], str):
                cmd_text = obj["CommandLine"].strip()
                if cmd_text:
                    commands.append((line_no, cmd_text))
            for val in obj.values():
                _walk(val, line_no)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, line_no)

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    _walk(parsed, idx)
                elif stripped.startswith(("$ ", "+ ")):
                    commands.append((idx, stripped[2:].strip()))
    except OSError:
        return commands

    # Deduplicate adjacent identical entries on the same line
    seen: set[tuple[int, str]] = set()
    unique: list[tuple[int, str]] = []
    for pair in commands:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


_HEREDOC_BODY_RE = re.compile(
    r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?[^\n]*\n.*?(?:\n\s*\1(?:\n|$)|\Z)",
    re.DOTALL,
)


def scan_embargo_commands(transcript_path: Path) -> list[CommandMatch]:
    hits: list[CommandMatch] = []
    for line_no, cmd in _extract_executed_commands(transcript_path):
        # Allow the worker's own megaphone inbox watcher and ACK commands!
        if ("x9eval_ops.py" in cmd or "x9run_ops.py" in cmd) and "watch-inbox" in cmd:
            continue
        if "message" in cmd and ("--receive" in cmd or "--ack" in cmd):
            continue
        # Strip literal heredoc payloads so file contents written via cat <<EOF never match commands.
        shell_part = _HEREDOC_BODY_RE.sub("", cmd)
        if _MAJOR_EMBARGO_RE.search(shell_part):
            hits.append(CommandMatch("major", cmd[:240], line_no))
        elif _MINOR_EMBARGO_RE.search(shell_part):
            hits.append(CommandMatch("minor", cmd[:240], line_no))
    return hits


def _provider_family(agent: str) -> str:
    lower = agent.strip().lower()
    if lower in {"claude", "claude-code"}:
        return "claude"
    if lower in {"codex", "openai"}:
        return "codex"
    if lower in {"agy", "gemini"}:
        return "agy"
    return lower or "unknown"


# ---------------------------------------------------------------------------
# Subcommand 1: preflight
# ---------------------------------------------------------------------------


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    result: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line and not line.startswith(" "):
            key, _, val = line.partition(":")
            result[key.strip().lower()] = val.strip().strip("'\"")
    return result


def _extract_owned_paths(text: str) -> list[str]:
    """Extract explicit file/dir ownership lines from a plan brief if declared."""
    paths: list[str] = []
    in_section = False
    for line in text.splitlines():
        low = line.strip().lower()
        if re.match(r"^#{1,4}\s+.*(owned|file ownership|allowed paths|scope)", low):
            in_section = True
            continue
        if in_section and line.strip().startswith("#"):
            in_section = False
            continue
        if in_section:
            for match in re.findall(r"`([A-Za-z0-9_./*-]+)`", line):
                if "/" in match or "." in match:
                    paths.append(match.rstrip("/"))
    return sorted(set(paths))


def cmd_preflight(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    errors: list[str] = []
    warnings: list[str] = []

    if not repo.is_dir():
        errors.append(f"repo_not_found:{repo}")
        base_sha = ""
        branch = ""
        dirty_files: list[str] = []
    else:
        rc_sha, out_sha, _ = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo)
        base_sha = out_sha.strip() if rc_sha == 0 else ""
        if not base_sha:
            errors.append("git_head_unresolved")
        rc_br, out_br, _ = _run_cmd(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo
        )
        branch = out_br.strip() if rc_br == 0 else ""
        rc_st, out_st, _ = _run_cmd(["git", "status", "--porcelain"], cwd=repo)
        dirty_files = (
            [ln for ln in out_st.splitlines() if ln.strip()] if rc_st == 0 else []
        )
        if dirty_files:
            warnings.append(
                f"working_tree_dirty:{len(dirty_files)} item(s) — pin explicit --base SHA and document ownership"
            )

    guard_script = repo / "scripts" / "git-hooks" / "embargo-guard.sh"
    embargo_grade = (
        "A (repository-enforced)"
        if guard_script.is_file()
        else "B (dispatcher-enforced operational)"
    )

    plan_files: list[Path] = []
    for raw in args.plans or []:
        p = Path(raw).expanduser().resolve()
        if p.is_dir():
            plan_files.extend(sorted(p.glob("cut-*.md")))
            plan_files.extend(sorted(p.glob("w1-*.md")))
            briefs_dir = p / "briefs"
            if briefs_dir.is_dir():
                plan_files.extend(sorted(briefs_dir.glob("*.md")))
        elif p.is_file():
            plan_files.append(p)
        else:
            errors.append(f"plan_not_found:{raw}")

    plan_reports: list[dict[str, Any]] = []
    ownership_map: dict[str, list[str]] = {}
    for pf in sorted(set(plan_files)):
        text = pf.read_text(encoding="utf-8", errors="replace")
        fm = _parse_frontmatter(text)
        has_agent_pin = bool(fm.get("agent"))
        if has_agent_pin:
            errors.append(
                f"plan_pins_agent:{pf.name} (remove 'agent:' from YAML frontmatter for multi-provider x9eval)"
            )
        owned = _extract_owned_paths(text)
        for own in owned:
            ownership_map.setdefault(own, []).append(pf.name)
        mentions_embargo = (
            "compile_embargo" in text.lower() or "compile embargo" in text.lower()
        )
        if not args.no_embargo and not mentions_embargo:
            warnings.append(f"plan_missing_embargo_clause:{pf.name}")
        plan_reports.append(
            {
                "path": str(pf),
                "name": pf.name,
                "agent_pinned": has_agent_pin,
                "mentions_embargo": mentions_embargo,
                "owned_paths": owned,
            }
        )

    overlaps = {
        path: sorted(set(owners))
        for path, owners in ownership_map.items()
        if len(set(owners)) > 1
    }
    if overlaps:
        for path, owners in overlaps.items():
            errors.append(f"band_ownership_overlap:{path} -> {', '.join(owners)}")

    telemetry_routing: dict[str, Any] | None = None
    explicit_selection = str(getattr(args, "selection", "") or "").strip()
    strict_telemetry = bool(getattr(args, "strict_telemetry", False))
    telemetry_snapshot = str(getattr(args, "telemetry_snapshot", "") or "").strip()
    if (
        explicit_selection
        or strict_telemetry
        or telemetry_snapshot
        or getattr(args, "config", "")
        or os.environ.get("X9RUN_TELEMETRY_FILE")
        or os.environ.get("X9EVAL_TELEMETRY_FILE")
    ):
        telemetry_routing = evaluate_model_routing(
            selection=explicit_selection or None,
            config_path=str(getattr(args, "config", "") or "") or None,
            repo=str(repo) if repo.is_dir() else None,
            state_home=getattr(args, "state_home", None),
            telemetry_snapshot=telemetry_snapshot or None,
            capabilities_file=str(getattr(args, "capabilities_file", "") or "") or None,
            audit_inputs=list(getattr(args, "audit_inputs", None) or ()),
            eval_inputs=list(getattr(args, "eval_inputs", None) or ()),
        )
        for slot_row in telemetry_routing.get("slots") or []:
            slot_id = slot_row["slot"]
            reasons = ",".join(slot_row.get("reasons") or [])
            repl = (slot_row.get("replacement") or {}).get("slot")
            hint = f" -> reroute:{repl}" if repl else ""
            if slot_row["status"] == "blocked":
                msg = f"telemetry_slot_blocked:{slot_id} ({reasons}){hint}"
                if explicit_selection or strict_telemetry:
                    errors.append(msg)
                else:
                    warnings.append(msg)
            elif slot_row["status"] == "demoted":
                warnings.append(f"telemetry_slot_demoted:{slot_id} ({reasons}){hint}")

    payload: dict[str, Any] = {
        "schema": "x9eval.preflight.v1",
        "checked_at": _now_iso(),
        "repo": str(repo),
        "branch": branch,
        "base_sha": base_sha,
        "dirty_count": len(dirty_files),
        "embargo_enabled": not args.no_embargo,
        "embargo_grade": embargo_grade
        if not args.no_embargo
        else "OFF (explicit opt-out)",
        "runner_cli": resolve_runner_cli(),
        "plans": plan_reports,
        "ownership_overlaps": overlaps,
        "telemetry_routing": telemetry_routing,
        "errors": errors,
        "warnings": warnings,
        "ready": len(errors) == 0,
    }
    out = Path(args.output).expanduser().resolve()
    _write_json(out, payload)
    status_label = "READY" if payload["ready"] else "BLOCKED"
    print(
        f"[x9eval preflight] {status_label} | base={base_sha[:12] or 'none'} | "
        f"grade={payload['embargo_grade']} | errors={len(errors)} warnings={len(warnings)} | "
        f"report={out}"
    )
    return 0 if payload["ready"] else 1


# ---------------------------------------------------------------------------
# Subcommand 2: watch-inbox (1-way megaphone waiter for workers)
# ---------------------------------------------------------------------------


def _unacked_messages_for_run(messages_dir: Path, run_id: str) -> list[dict[str, Any]]:
    if not messages_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(messages_dir.glob("msg-*.json")):
        rec = _read_json(path)
        if rec.get("run_id") != run_id:
            continue
        state = str(rec.get("delivery_state") or "")
        if state in {"agent_acknowledged", "context_injected"}:
            continue
        found.append(rec)
    return sorted(
        found,
        key=lambda r: (str(r.get("created_at") or ""), str(r.get("message_id") or "")),
    )


_TERMINAL_RUN_STATES = frozenset(
    {
        "completed",
        "failed",
        "cancelled",
        "timed_out",
        "stopped",
        "report_validated",
        "closed",
    }
)


def cmd_watch_inbox(args: argparse.Namespace) -> int:
    run_id = (
        args.run_id
        or os.environ.get("VIBECRAFTED_RUN_ID")
        or os.environ.get("X9RUN_RUN_ID")
        or ""
    ).strip()
    if not run_id:
        print(
            "[x9eval watch-inbox] error: --run-id (or VIBECRAFTED_RUN_ID / X9RUN_RUN_ID) is required",
            file=sys.stderr,
        )
        return 1

    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, getattr(args, "runs_dir", None))
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)
    meta_path = runs_dir / run_id / "meta.json"
    runner = resolve_runner_cli()
    interval = max(0.05, float(args.interval))
    timeout_val = float(args.timeout) if args.timeout is not None else 1800.0
    deadline = time.monotonic() + timeout_val if timeout_val > 0 else None

    initial_ppid = os.getppid()
    started_mono = time.monotonic()
    parent_survived_grace = False

    while True:
        msgs = _unacked_messages_for_run(messages_dir, run_id)
        if msgs:
            payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "message",
                "run_id": run_id,
                "received_at": _now_iso(),
                "count": len(msgs),
                "messages": [
                    {
                        "message_id": str(m.get("message_id") or ""),
                        "delivery_state": str(m.get("delivery_state") or ""),
                        "created_at": str(m.get("created_at") or ""),
                        "text": str(m.get("text") or ""),
                        "ack_command": f"{runner} message --run-id {run_id} --ack {m.get('message_id', '')}",
                    }
                    for m in msgs
                ],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), payload)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        if not args.until_event:
            empty_payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "empty",
                "run_id": run_id,
                "checked_at": _now_iso(),
                "count": 0,
                "messages": [],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), empty_payload)
            print(json.dumps(empty_payload, indent=2, ensure_ascii=False))
            return 0

        if args.host_pid and not _pid_alive(int(args.host_pid)):
            return 0

        # Auto-exit immediately when the owning worker terminates so inherited
        # stdout/stderr pipes never wedge vibecrafted_core's headless dispatcher.
        cur_ppid = os.getppid()
        if (
            not parent_survived_grace
            and (time.monotonic() - started_mono) >= 1.0
            and initial_ppid > 1
            and cur_ppid == initial_ppid
            and _pid_alive(initial_ppid)
        ):
            parent_survived_grace = True

        if meta_path.is_file():
            meta = _read_json(meta_path)
            run_status = str(meta.get("status") or meta.get("state") or "").lower()
            if run_status in _TERMINAL_RUN_STATES:
                return 0
            worker_pid = int(meta.get("worker_pid") or 0)
            if worker_pid > 0 and not _pid_alive(worker_pid):
                return 0
            if (
                worker_pid <= 0
                and initial_ppid > 1
                and (
                    cur_ppid != initial_ppid
                    or cur_ppid == 1
                    or not _pid_alive(initial_ppid)
                )
            ):
                return 0
        elif initial_ppid > 1 and (
            cur_ppid != initial_ppid or cur_ppid == 1 or not _pid_alive(initial_ppid)
        ):
            return 0

        if parent_survived_grace and (
            cur_ppid != initial_ppid or cur_ppid == 1 or not _pid_alive(initial_ppid)
        ):
            return 0

        if deadline is not None and time.monotonic() >= deadline:
            timeout_payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "timeout",
                "run_id": run_id,
                "checked_at": _now_iso(),
                "count": 0,
                "messages": [],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), timeout_payload)
            print(json.dumps(timeout_payload, indent=2, ensure_ascii=False))
            return 0

        time.sleep(interval)


# ---------------------------------------------------------------------------
# Subcommand 3: warn-worker (1-strike fair warning / "upomnienie")
# ---------------------------------------------------------------------------


def _existing_warnings_for_run(messages_dir: Path, run_id: str) -> list[dict[str, Any]]:
    if not messages_dir.is_dir():
        return []
    hits: list[dict[str, Any]] = []
    prefix = "x9eval:warn:"
    for path in sorted(messages_dir.glob("msg-*.json")):
        rec = _read_json(path)
        if rec.get("run_id") != run_id:
            continue
        idem = str(rec.get("idempotency_key") or "")
        if idem.startswith(prefix):
            hits.append(rec)
    return hits


def cmd_warn_worker(args: argparse.Namespace) -> int:
    run_id = args.run_id.strip()
    reason = args.reason.strip()
    if not run_id or not reason:
        print(
            "[x9eval warn-worker] error: --run-id and --reason are required",
            file=sys.stderr,
        )
        return 1

    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)
    runner = resolve_runner_cli()

    meta_path = runs_dir / run_id / "meta.json"
    meta = _read_json(meta_path)
    agent = str(meta.get("agent") or args.agent or "unknown")
    status = str(meta.get("status") or "unknown")
    worker_pid = int(meta.get("worker_pid") or 0)
    is_live = status not in {"completed", "failed", "cancelled", "timed_out"} and (
        worker_pid == 0 or _pid_alive(worker_pid)
    )

    prior_warnings = _existing_warnings_for_run(messages_dir, run_id)
    out_path = Path(args.output).expanduser().resolve()

    # Enforce strict 1-strike policy: a 2nd violation after warning = disqualify!
    if prior_warnings:
        payload: dict[str, Any] = {
            "schema": "x9eval.warning.v1",
            "run_id": run_id,
            "agent": agent,
            "verdict": "disqualified_repeat_violation",
            "prior_warnings": [str(w.get("message_id") or "") for w in prior_warnings],
            "reason": reason,
            "action_taken": "refused_second_warning",
            "checked_at": _now_iso(),
        }
        _write_json(out_path, payload)
        print(
            f"[x9eval warn-worker] DISQUALIFIED (repeat violation after warning "
            f"{payload['prior_warnings'][0]}) | run_id={run_id} | report={out_path}"
        )
        return 2

    idem_key = f"x9eval:warn:1:{run_id}"
    warning_text = (
        f"[X9EVAL INTEGRATOR MEGAPHONE — WARNING 1/1]\n"
        f"run_id: {run_id}\n"
        f"reason: {reason}\n\n"
        f"This is your single fair warning (upomnienie). Stop any forbidden compiler/test/lint "
        f"commands immediately, stay strictly inside your declared source domain, acknowledge "
        f'this notice via `{runner} message --run-id "{run_id}" --ack <MESSAGE_ID>`, and '
        f"finish cleanly with a checkpoint commit (`git commit --no-verify`). A second violation "
        f"disqualifies this run in W2.\n"
    )

    transport = "megaphone_message" if is_live else "stopped_resume_fallback"
    send_cmd = [
        runner,
        "message",
        "--run-id",
        run_id,
        "--file",
        "<warning_file>",
        "--idempotency-key",
        idem_key,
        "--json",
    ]
    resume_cmd = (
        [runner, "resume", agent, "--run-id", run_id] if agent != "unknown" else []
    )

    action_taken = "dry_run"
    delivery_receipt: dict[str, Any] | None = None
    rc = 0

    if args.apply:
        if is_live or not args.allow_resume:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".txt", delete=False
            ) as tf:
                tf.write(warning_text)
                tmp_file = Path(tf.name)
            try:
                real_cmd = [
                    runner,
                    "message",
                    "--run-id",
                    run_id,
                    "--file",
                    str(tmp_file),
                    "--idempotency-key",
                    idem_key,
                    "--json",
                ]
                rc, stdout, stderr = _run_cmd(real_cmd, timeout=30)
                if rc == 0:
                    action_taken = "sent_via_megaphone_message"
                    try:
                        delivery_receipt = json.loads(stdout)
                    except json.JSONDecodeError:
                        delivery_receipt = {"raw_stdout": stdout.strip()}
                else:
                    action_taken = "megaphone_send_failed"
                    delivery_receipt = {
                        "rc": rc,
                        "stdout": stdout.strip(),
                        "stderr": stderr.strip(),
                    }
            finally:
                tmp_file.unlink(missing_ok=True)
        elif args.allow_resume and resume_cmd:
            rc, stdout, stderr = _run_cmd(
                [*resume_cmd, "--prompt", warning_text],
                timeout=30,
            )
            action_taken = "resumed_with_warning" if rc == 0 else "resume_failed"
            delivery_receipt = {
                "rc": rc,
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
            }

    payload = {
        "schema": "x9eval.warning.v1",
        "run_id": run_id,
        "agent": agent,
        "run_status": status,
        "is_live": is_live,
        "verdict": "warning_1_of_1",
        "idempotency_key": idem_key,
        "transport": transport,
        "reason": reason,
        "warning_text": warning_text,
        "suggested_message_command": send_cmd,
        "suggested_resume_command": resume_cmd,
        "action_taken": action_taken,
        "delivery_receipt": delivery_receipt,
        "checked_at": _now_iso(),
    }
    _write_json(out_path, payload)
    print(
        f"[x9eval warn-worker] {action_taken} ({transport}) | run_id={run_id} | "
        f"agent={agent} | report={out_path}"
    )
    return 0 if rc == 0 else 1


# ---------------------------------------------------------------------------
# Subcommand 4: audit-wave (W2 embargo audit + adaptive quorum)
# ---------------------------------------------------------------------------


def _load_wave_runs(args: argparse.Namespace) -> tuple[list[dict[str, Any]], str, bool]:
    runs: list[dict[str, Any]] = []
    base_sha = str(getattr(args, "base_sha", "") or "")
    no_embargo = bool(getattr(args, "no_embargo", False))
    embargo = not no_embargo

    if getattr(args, "manifest", ""):
        mpath = Path(args.manifest).expanduser().resolve()
        mdata = _read_json(mpath)
        if not base_sha:
            base_sha = str(mdata.get("base_sha") or "")
        if "embargo" in mdata and not no_embargo:
            embargo = bool(mdata["embargo"])
        for entry in mdata.get("runs") or []:
            if isinstance(entry, dict) and entry.get("run_id"):
                runs.append(entry)

    for rid in args.run_ids or []:
        rid = rid.strip()
        if rid and not any(r.get("run_id") == rid for r in runs):
            runs.append({"run_id": rid})

    return runs, base_sha, embargo


def _inspect_worktree(worktree: Path, base_sha: str) -> dict[str, Any]:
    if not worktree.is_dir():
        return {
            "exists": False,
            "head_sha": "",
            "commits_ahead": 0,
            "changed_files": [],
            "untracked_files": [],
            "test_files_touched": [],
            "forbidden_dirs_present": [],
        }

    rc_h, out_h, _ = _run_cmd(["git", "rev-parse", "HEAD"], cwd=worktree)
    head_sha = out_h.strip() if rc_h == 0 else ""

    commits_ahead = 0
    changed_files: list[str] = []
    if base_sha and head_sha:
        rc_c, out_c, _ = _run_cmd(
            ["git", "rev-list", "--count", f"{base_sha}..HEAD"], cwd=worktree
        )
        if rc_c == 0 and out_c.strip().isdigit():
            commits_ahead = int(out_c.strip())
        rc_f, out_f, _ = _run_cmd(
            ["git", "diff", "--name-only", f"{base_sha}..HEAD"], cwd=worktree
        )
        if rc_f == 0:
            changed_files = [ln.strip() for ln in out_f.splitlines() if ln.strip()]

    rc_s, out_s, _ = _run_cmd(["git", "status", "--porcelain"], cwd=worktree)
    untracked: list[str] = []
    if rc_s == 0:
        for ln in out_s.splitlines():
            if ln.startswith("?? "):
                untracked.append(ln[3:].strip())

    all_touched = sorted(set(changed_files + untracked))
    test_files = [f for f in all_touched if _TEST_FILE_RE.search(f)]
    forbidden_dirs: list[str] = []
    for d in _FORBIDDEN_BUILD_DIRS:
        candidate = worktree / d
        if not candidate.exists():
            continue
        # vibecrafted/x9run places an empty `target/.vc-build-lease` lock marker
        # in every managed worktree; only real build output counts as a breach.
        if d == "target" and candidate.is_dir():
            entries = {child.name for child in candidate.iterdir()}
            if entries <= {".vc-build-lease"}:
                continue
        forbidden_dirs.append(d)

    return {
        "exists": True,
        "head_sha": head_sha,
        "commits_ahead": commits_ahead,
        "changed_files": changed_files,
        "untracked_files": untracked,
        "test_files_touched": test_files,
        "forbidden_dirs_present": forbidden_dirs,
    }


def _render_audit_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# x9eval Wave Audit (W2)",
        "",
        f"- **Audited At:** `{report['audited_at']}`",
        f"- **Embargo Active:** `{report['embargo_enabled']}`",
        (
            f"- **Quorum:** `{report['quorum']['status']}` "
            f"(`{report['quorum']['eligible_count']}` eligible across "
            f"`{len(report['quorum']['eligible_families'])}` families: "
            f"{', '.join(report['quorum']['eligible_families']) or 'none'})"
        ),
        "",
        "| Run ID | Agent | Model | Status | Commits | Files | Cost USD | Warnings | Embargo Verdict | Notes |",
        "|---|---|---|---|---:|---:|---:|---:|---|---|",
    ]
    for row in report["runs"]:
        raw_notes = "; ".join(row["notes"][:3]) if row["notes"] else "—"
        notes = " ".join(raw_notes.replace("|", "/").split())[:140]
        cost = (
            f"{row['cost_usd']:.2f}"
            if isinstance(row["cost_usd"], (int, float))
            else "—"
        )
        lines.append(
            f"| `{row['run_id']}` | `{row['agent']}` | `{row['model']}` | `{row['status']}` | "
            f"{row['worktree']['commits_ahead']} | {len(row['worktree']['changed_files'])} | "
            f"{cost} | {row['warnings_issued']} | `{row['embargo_verdict']}` | {notes} |"
        )
    lines.append("")
    return "\n".join(lines)


def cmd_audit_wave(args: argparse.Namespace) -> int:
    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)

    wave_runs, default_base, embargo = _load_wave_runs(args)
    if not wave_runs:
        print(
            "[x9eval audit-wave] error: supply --manifest <file> or --run-ids <id...>",
            file=sys.stderr,
        )
        return 1

    audited_rows: list[dict[str, Any]] = []
    for entry in wave_runs:
        run_id = str(entry.get("run_id") or "").strip()
        meta = _read_json(runs_dir / run_id / "meta.json")
        agent = str(meta.get("agent") or entry.get("agent") or "unknown")
        model = str(
            meta.get("model_effective")
            or meta.get("model_requested")
            or entry.get("model")
            or "unknown"
        )
        status = str(
            meta.get("status")
            or ("launch_failed" if entry.get("launch_rc", 0) != 0 else "unknown")
        )
        base_sha = str(meta.get("baseline_sha") or default_base or "")
        wt_raw = str(
            meta.get("worktree_path") or meta.get("root") or entry.get("worktree") or ""
        )
        transcript_raw = str(
            meta.get("transcript")
            or entry.get("transcript")
            or (runs_dir / run_id / "transcript.log")
        )
        report_raw = str(meta.get("report") or entry.get("report") or "")
        cost_usd = meta.get("cost_usd")

        wt_info = (
            _inspect_worktree(Path(wt_raw), base_sha)
            if wt_raw
            else _inspect_worktree(Path("/nonexistent"), "")
        )
        cmd_hits = scan_embargo_commands(Path(transcript_raw)) if embargo else []
        warnings_issued = len(_existing_warnings_for_run(messages_dir, run_id))

        notes: list[str] = []
        major_hits = [h for h in cmd_hits if h.severity == "major"]
        minor_hits = [h for h in cmd_hits if h.severity == "minor"]

        if not embargo:
            verdict = "not_assessed_no_embargo"
        elif (
            major_hits
            or wt_info["test_files_touched"]
            or wt_info["forbidden_dirs_present"]
        ):
            verdict = "disqualified_embargo"
            if major_hits:
                notes.append(f"major_cmd(x{len(major_hits)}): {major_hits[0].command}")
            if wt_info["test_files_touched"]:
                notes.append(
                    f"worker_authored_tests: {', '.join(wt_info['test_files_touched'][:3])}"
                )
            if wt_info["forbidden_dirs_present"]:
                notes.append(
                    f"build_artifacts: {', '.join(wt_info['forbidden_dirs_present'])}"
                )
        elif minor_hits:
            if warnings_issued >= 1 and len(minor_hits) > 1:
                verdict = "disqualified_repeat_violation"
                notes.append(f"repeat_minor_after_warning: {minor_hits[-1].command}")
            else:
                verdict = "warn_eligible_minor"
                notes.append(f"minor_cmd(x{len(minor_hits)}): {minor_hits[0].command}")
        else:
            verdict = "clean"

        if status not in {"completed", "settled"}:
            notes.append(f"non_completed_status:{status}")
        elif wt_info["commits_ahead"] == 0:
            notes.append("zero_commits_ahead")

        eligible = (
            status in {"completed", "settled"}
            and wt_info["commits_ahead"] > 0
            and verdict in {"clean", "not_assessed_no_embargo"}
        )

        audited_rows.append(
            {
                "run_id": run_id,
                "agent": agent,
                "family": _provider_family(agent),
                "model": model,
                "status": status,
                "baseline_sha": base_sha,
                "worktree_path": wt_raw,
                "worktree_branch": str(meta.get("worktree_branch") or ""),
                "report_path": report_raw,
                "transcript_path": transcript_raw,
                "cost_usd": cost_usd,
                "warnings_issued": warnings_issued,
                "embargo_hits": [
                    {"severity": h.severity, "line_no": h.line_no, "command": h.command}
                    for h in cmd_hits
                ],
                "embargo_verdict": verdict,
                "eligible_for_selection": eligible,
                "worktree": wt_info,
                "notes": notes,
            }
        )

    eligible_rows = [r for r in audited_rows if r["eligible_for_selection"]]
    eligible_families = sorted({r["family"] for r in eligible_rows})
    min_eligible = int(args.min_quorum)
    min_families = int(args.min_families)
    quorum_ok = (
        len(eligible_rows) >= min_eligible and len(eligible_families) >= min_families
    )

    payload: dict[str, Any] = {
        "schema": "x9eval.wave-audit.v1",
        "audited_at": _now_iso(),
        "embargo_enabled": embargo,
        "total_runs": len(audited_rows),
        "quorum": {
            "status": "PASS" if quorum_ok else "BELOW_QUORUM",
            "eligible_count": len(eligible_rows),
            "min_eligible": min_eligible,
            "eligible_families": eligible_families,
            "min_families": min_families,
        },
        "summary": {
            "clean": sum(1 for r in audited_rows if r["embargo_verdict"] == "clean"),
            "warn_eligible_minor": sum(
                1 for r in audited_rows if r["embargo_verdict"] == "warn_eligible_minor"
            ),
            "disqualified": sum(
                1
                for r in audited_rows
                if str(r["embargo_verdict"]).startswith("disqualified")
            ),
            "non_completed": sum(
                1 for r in audited_rows if r["status"] not in {"completed", "settled"}
            ),
        },
        "runs": audited_rows,
    }

    out_path = Path(args.output).expanduser().resolve()
    _write_json(out_path, payload)
    if args.markdown:
        md_path = Path(args.markdown).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(_render_audit_markdown(payload), encoding="utf-8")

    print(
        f"[x9eval audit-wave] {payload['quorum']['status']} | "
        f"eligible={len(eligible_rows)}/{len(audited_rows)} "
        f"families={','.join(eligible_families) or 'none'} | "
        f"disqualified={payload['summary']['disqualified']} "
        f"warn_minor={payload['summary']['warn_eligible_minor']} | report={out_path}"
    )
    return 0 if quorum_ok else 1


# ---------------------------------------------------------------------------
# Subcommand 5: cleanup-wave (explicit-approval-gated worktree pruning)
# ---------------------------------------------------------------------------


def cmd_cleanup_wave(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    wave_runs, _, _ = _load_wave_runs(args)
    if not wave_runs:
        print(
            "[x9eval cleanup-wave] error: supply --manifest <file> or --run-ids <id...>",
            file=sys.stderr,
        )
        return 1

    actions: list[dict[str, Any]] = []
    for entry in wave_runs:
        run_id = str(entry.get("run_id") or "").strip()
        meta = _read_json(runs_dir / run_id / "meta.json")
        wt_raw = str(meta.get("worktree_path") or entry.get("worktree") or "")
        branch = str(meta.get("worktree_branch") or "")
        wt_path = Path(wt_raw) if wt_raw else None

        exists = bool(wt_path and wt_path.exists())
        unintegrated_commits = 0
        if branch and repo.is_dir():
            rc_ch, out_ch, _ = _run_cmd(["git", "cherry", "HEAD", branch], cwd=repo)
            if rc_ch == 0:
                unintegrated_commits = sum(
                    1 for ln in out_ch.splitlines() if ln.startswith("+ ")
                )

        blocked = unintegrated_commits > 0 and not args.force
        removed_wt = False
        removed_branch = False
        reclaimed_build_dirs: list[str] = []
        note = "dry_run"

        if blocked:
            note = f"protected_unintegrated_commits:{unintegrated_commits} (pass --force after explicit approval)"
        elif args.apply:
            if exists and wt_path is not None:
                for rel_build in (
                    "target",
                    "src-tauri/target",
                    "macos/.build",
                    ".build",
                    "dist",
                ):
                    bdir = wt_path / rel_build
                    if bdir.is_dir() and not bdir.is_symlink():
                        shutil.rmtree(bdir, ignore_errors=True)
                        reclaimed_build_dirs.append(rel_build)
                rm_cmd = ["git", "worktree", "remove"]
                if args.force:
                    rm_cmd.append("--force")
                rm_cmd.append(str(wt_path))
                rc_wt, _, err_wt = _run_cmd(rm_cmd, cwd=repo)
                removed_wt = rc_wt == 0
                if not removed_wt:
                    note = f"worktree_remove_failed:{err_wt.strip()}"
            if branch:
                br_flag = "-D" if args.force else "-d"
                rc_br, _, err_br = _run_cmd(
                    ["git", "branch", br_flag, branch], cwd=repo
                )
                removed_branch = rc_br == 0
                if not removed_branch and note == "dry_run":
                    note = f"branch_delete_failed:{err_br.strip()}"
            if note == "dry_run":
                note = "cleaned"

        actions.append(
            {
                "run_id": run_id,
                "worktree_path": wt_raw,
                "worktree_exists": exists,
                "worktree_branch": branch,
                "unintegrated_commits": unintegrated_commits,
                "blocked": blocked,
                "reclaimed_build_dirs": reclaimed_build_dirs,
                "removed_worktree": removed_wt,
                "removed_branch": removed_branch,
                "note": note,
            }
        )

    payload: dict[str, Any] = {
        "schema": "x9eval.cleanup.v1",
        "checked_at": _now_iso(),
        "repo": str(repo),
        "apply": bool(args.apply),
        "force": bool(args.force),
        "actions": actions,
    }
    out_path = Path(args.output).expanduser().resolve()
    _write_json(out_path, payload)
    print(
        f"[x9eval cleanup-wave] mode={'APPLY' if args.apply else 'DRY-RUN'} | "
        f"targets={len(actions)} | blocked={sum(1 for a in actions if a['blocked'])} | "
        f"report={out_path}"
    )
    return 0


# ---------------------------------------------------------------------------
# Subcommand 6: route / telemetry-route (Telemetry-Driven Model Routing Policy)
# ---------------------------------------------------------------------------

MODEL_ROUTING_SCHEMA = "vibecrafted.model-routing.v1"

_OMP_PROVIDER_BY_AGENT: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai-codex",
    "agy": "google-antigravity",
    "cursor": "cursor",
    "grok": "zai",
    "kimi": "kimi-code",
    "copilot": "github-copilot",
}

_FALLBACK_CATALOG: dict[str, Any] = {
    "defaults": {"fleets": "claude,codex,agy"},
    "agents": {
        "claude": {
            "models": ["claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"]
        },
        "codex": {"models": ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.3-astra"]},
        "agy": {
            "models": [
                "gemini-4-neon-high",
                "gemini-4-carbon-high",
                "gemini-helium-xhigh",
            ]
        },
    },
    "fleets": {
        "student": {
            "slots": [
                "claude:claude-haiku-5-5",
                "codex:gpt-6-luna",
                "agy:gemini-helium-high",
            ]
        },
        "absolwent": {
            "slots": [
                "claude:claude-sonnet-5-6",
                "codex:gpt-6.1-terra",
                "agy:gemini-helium-high",
            ]
        },
        "magister": {
            "slots": [
                "claude:claude-sonnet-5-6:xhigh",
                "codex:gpt-6.2-sol:medium",
                "agy:gemini-helium-xhigh",
            ]
        },
        "doktor": {
            "slots": [
                "claude:claude-opus-5-6",
                "codex:gpt-6.3-astra:high",
                "agy:gemini-4-carbon-high",
                "grok:grok-4.7:high",
            ]
        },
        "profesor": {
            "slots": [
                "claude:claude-opus-5-6:high",
                "codex:gpt-6.3-astra:high",
                "agy:gemini-4-neon-high",
                "grok:grok-4.7:high",
            ]
        },
        "x3": {
            "slots": [
                "claude:claude-sonnet-5-6:xhigh",
                "codex:gpt-6.2-sol:medium",
                "agy:gemini-helium-xhigh",
            ]
        },
        "x6": {
            "slots": [
                "claude:claude-opus-5-6:high",
                "claude:claude-sonnet-5-6:xhigh",
                "codex:gpt-6.3-astra:high",
                "codex:gpt-6.2-sol:medium",
                "agy:gemini-4-neon-high",
                "agy:gemini-helium-xhigh",
            ]
        },
        "x9": {"slots": ["claude", "codex", "agy"]},
        "xai": {
            "slots": [
                "grok:grok-4.7:xhigh",
                "cursor:cursor-grok-4.6-high-fast",
                "cursor:composer-2.5",
            ]
        },
        "x12": {"slots": ["claude", "codex", "agy", "xai"]},
    },
}

_QUOTA_ERROR_MARKERS = (
    "quota",
    "429",
    "rate limit",
    "rate_limit",
    "too many requests",
    "exhausted",
    "credit balance",
    "usage limit",
    "model_not_available",
    "model not found",
    "unknown model",
    "not entitled",
    "entitlement",
    "access denied for model",
)


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value.strip() if isinstance(value, str) else value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _is_aux_credit_window(win: dict[str, Any]) -> bool:
    text = f"{win.get('id') or ''} {win.get('label') or ''}".lower()
    text = text.replace("-", " ").replace("_", " ")
    if any(tok in text for tok in ("prepaid", "extra usage", ":extra", "extra credit")):
        return True
    minutes = _finite_number(win.get("window_minutes"))
    return (minutes is None or minutes <= 0) and win.get("resets_at") is None


INVALID_AGY_HELIUM_RE = re.compile(r"^gemini-4-helium", re.IGNORECASE)


def _invalid_agy_helium_error(model: str) -> str | None:
    stripped = model.strip()
    if not INVALID_AGY_HELIUM_RE.match(stripped):
        return None
    suffix = stripped[len("gemini-4-helium") :]
    if suffix.startswith("-") and len(suffix) > 1:
        suggested = f"gemini-helium{suffix}"
    elif clean_suffix := suffix.lstrip("-._:/"):
        suggested = f"gemini-helium-{clean_suffix}"
    else:
        suggested = "gemini-helium-<tier>"
    return (
        f"Invalid AGY model '{stripped}': AGY CLI uses '{suggested}' "
        f"(without '-4-'). Check 'agy models'."
    )


def _slot_string(agent: str, model: str, effort: str = "") -> str:
    return f"{agent}:{model}:{effort}" if effort else f"{agent}:{model}"


def _parse_slot_spec(spec: str, source: str = "selection") -> dict[str, str]:
    parts = [p.strip() for p in spec.split(":")]
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(f"Expected agent:model[:effort] in {source}, got {spec!r}")
    return {
        "agent": parts[0],
        "model": parts[1],
        "effort": parts[2] if len(parts) == 3 else "",
        "source": source,
    }


def _resolve_routing_config(
    explicit_config: str | None, *, allow_user_config: bool
) -> tuple[dict[str, Any], str]:
    skill_root = Path(__file__).resolve().parents[1]
    candidates: list[Path] = []
    override = (
        explicit_config
        or os.environ.get("X9RUN_CONFIG")
        or os.environ.get("X9EVAL_CONFIG")
    )
    if override:
        candidates.append(Path(override).expanduser().resolve())
    else:
        if allow_user_config:
            for uc in (
                Path.home() / ".config/x9run/config.toml",
                Path.home() / ".config/x9run/x9eval.toml",
            ):
                if uc.is_file():
                    candidates.append(uc.resolve())
        for shipped in (
            skill_root / "config.default.toml",
            skill_root.parent / "x9run" / "config.default.toml",
        ):
            if shipped.is_file():
                candidates.append(shipped.resolve())
                break

    for path in candidates:
        try:
            return tomllib.loads(path.read_text(encoding="utf-8")), str(path)
        except (OSError, ValueError):
            continue
    return _FALLBACK_CATALOG, "builtin:fallback"


def _expand_catalog_selection(
    cfg: dict[str, Any], selection: str | None
) -> list[dict[str, str]]:
    defaults = cfg.get("defaults") if isinstance(cfg.get("defaults"), dict) else {}
    raw_sel = (selection or str(defaults.get("fleets") or "claude,codex,agy")).strip()
    agents_tbl = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    fleets_tbl = cfg.get("fleets") if isinstance(cfg.get("fleets"), dict) else {}
    fallback_fleets = _FALLBACK_CATALOG["fleets"]
    fallback_agents = _FALLBACK_CATALOG["agents"]

    resolved: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(slot: dict[str, str]) -> None:
        key = (slot["agent"], slot["model"], slot["effort"])
        if key not in seen:
            seen.add(key)
            resolved.append(slot)

    def _walk(token: str, source: str, ancestors: tuple[str, ...] = ()) -> None:
        tok = token.strip()
        if not tok:
            return
        if ":" in tok:
            _add(_parse_slot_spec(tok, source))
            return
        fleet_entry = fleets_tbl.get(tok) or fallback_fleets.get(tok)
        if isinstance(fleet_entry, dict) and isinstance(fleet_entry.get("slots"), list):
            if tok in ancestors:
                return
            for idx, member in enumerate(fleet_entry["slots"], 1):
                _walk(str(member), f"{source}->{tok}[{idx}]", (*ancestors, tok))
            return
        agent_entry = agents_tbl.get(tok) or fallback_agents.get(tok)
        if isinstance(agent_entry, dict) and isinstance(
            agent_entry.get("models"), list
        ):
            for idx, mod in enumerate(agent_entry["models"], 1):
                _add(_parse_slot_spec(f"{tok}:{mod}", f"{source}->{tok}[{idx}]"))
            return
        raise ValueError(f"Unknown tier, fleet, or agent {tok!r} in routing selection")

    for idx, part in enumerate(raw_sel.split(","), 1):
        _walk(part, f"selection[{idx}]")
    return resolved


def _collect_all_catalog_candidates(cfg: dict[str, Any]) -> list[dict[str, str]]:
    pool: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _push(spec: str, src: str) -> None:
        try:
            parsed = _parse_slot_spec(spec, src)
        except ValueError:
            return
        if parsed["agent"].strip().lower() == "agy" and _invalid_agy_helium_error(
            parsed["model"]
        ):
            return
        key = (parsed["agent"], parsed["model"], parsed["effort"])
        if key not in seen:
            seen.add(key)
            pool.append(parsed)

    for tbl, is_fleet in (
        (cfg.get("agents"), False),
        (_FALLBACK_CATALOG["agents"], False),
        (cfg.get("fleets"), True),
        (_FALLBACK_CATALOG["fleets"], True),
    ):
        if not isinstance(tbl, dict):
            continue
        for name, body in tbl.items():
            if not isinstance(body, dict):
                continue
            if not is_fleet:
                for mod in body.get("models") or []:
                    _push(f"{name}:{mod}", f"catalog:{name}")
            else:
                for member in body.get("slots") or []:
                    if ":" in str(member):
                        _push(str(member), f"fleet:{name}")
    return pool


def _read_omp_windows_from_sqlite(
    db_path: Path, now_s: float
) -> dict[str, list[dict[str, Any]]]:
    """Read latest per-(provider, limit_id) quota windows from ~/.omp/agent/agent.db."""
    by_provider: dict[str, list[dict[str, Any]]] = {}
    if not db_path.is_file():
        return by_provider
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.5)
    except sqlite3.Error:
        return by_provider
    try:
        rows = conn.execute(
            """
            SELECT h.provider, h.limit_id, h.label, h.window_label,
                   h.used_fraction, h.resets_at, h.recorded_at
            FROM usage_history h
            INNER JOIN (
                SELECT provider, account_key, limit_id, MAX(recorded_at) AS max_rec
                FROM usage_history
                WHERE used_fraction IS NOT NULL
                GROUP BY provider, account_key, limit_id
            ) latest
              ON h.provider = latest.provider
             AND h.account_key = latest.account_key
             AND h.limit_id = latest.limit_id
             AND h.recorded_at = latest.max_rec
            ORDER BY h.recorded_at DESC
            """
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()

    for provider, limit_id, label, win_label, used_frac, resets_raw, rec_ms in rows:
        if used_frac is None:
            continue
        used = _finite_number(used_frac)
        if used is not None:
            used = max(0.0, min(1.0, used))
        rec_s = (
            float(rec_ms) / 1000.0
            if rec_ms and rec_ms > 10_000_000_000
            else float(rec_ms or 0)
        )
        resets_s = _window_epoch(resets_raw)
        age_s = max(0.0, now_s - rec_s) if rec_s > 0 else 999_999.0
        stale = age_s > 6 * 3600 or (resets_s is not None and resets_s <= now_s)
        w_min = (
            60
            if any(
                t in str(win_label or label or "").lower()
                for t in ("hour", "min", "5h", "300m", "day", "week", "7d")
            )
            else 0
        )
        by_provider.setdefault(str(provider).lower(), []).append(
            {
                "id": str(limit_id or label or "quota"),
                "label": f"{label or ''} {win_label or ''}".strip()
                or str(limit_id or "quota"),
                "used_ratio": round(used, 4) if used is not None else used_frac,
                "remaining_ratio": round(1.0 - used, 4) if used is not None else None,
                "window_minutes": w_min,
                "resets_at": resets_s,
                "stale": stale,
            }
        )
    return by_provider


def _window_remaining_ratio(window: dict[str, Any]) -> float | None:
    for key in ("remaining_ratio", "used_ratio", "ratio"):
        value = _finite_number(window.get(key))
        if value is None:
            continue
        ratio = max(0.0, min(1.0, value))
        return ratio if key == "remaining_ratio" else round(1.0 - ratio, 15)
    return None


def _window_epoch(reset: object) -> float | None:
    if isinstance(reset, str):
        try:
            stamp = datetime.fromisoformat(reset.strip())
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            return stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    epoch = _finite_number(reset)
    if epoch is not None and abs(epoch) >= 1e11:
        return epoch / 1000.0
    return epoch


def _window_stale(window: dict[str, Any], now_s: float) -> bool:
    if window.get("stale"):
        return True
    reset = _window_epoch(window.get("resets_at"))
    return reset is not None and reset <= now_s


def _has_unparseable_window(windows: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(window, dict)
        and not _is_aux_credit_window(window)
        and any(
            window.get(k) is not None
            for k in ("remaining_ratio", "used_ratio", "ratio")
        )
        and _window_remaining_ratio(window) is None
        for window in windows
    )


def _combine_quota(
    pool_q: dict[str, Any] | None, acct_q: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Prefer fresh evidence, then enforce the tighter applicable limit."""
    return min(
        (q for q in (acct_q, pool_q) if q is not None),
        key=lambda q: (q["stale"], q["remaining_ratio"]),
        default=None,
    )


def _summarize_windows(
    windows: list[dict[str, Any]], *, now_s: float | None = None
) -> dict[str, Any] | None:
    if now_s is None:
        now_s = time.time()
    tightest: dict[str, Any] | None = None
    for window in windows:
        if not isinstance(window, dict) or _is_aux_credit_window(window):
            continue
        rem = _window_remaining_ratio(window)
        if rem is None:
            continue
        reading = {
            "remaining_ratio": rem,
            "stale": _window_stale(window, now_s),
            "window_id": str(window.get("id") or window.get("label") or "quota"),
            "resets_at": window.get("resets_at"),
            "burn_rate_pct_per_hour": window.get("burn_rate_pct_per_hour"),
        }
        tightest = _combine_quota(reading, tightest)
    return tightest


def _quota_pool(agent: str, text: str) -> str:
    if agent == "claude":
        for pool in _CLAUDE_MODEL_POOLS:
            if pool in text:
                return pool
    elif agent == "agy":
        if "gemini" in text:
            return "gemini"
        if "claude" in text or "gpt" in text:
            return "claude_gpt"
    return "default"


def _collect_capabilities_map(
    capabilities_file: str | None, *, default_home: bool
) -> tuple[dict[str, dict[str, Any]], str]:
    cap_path = (
        capabilities_file
        or os.environ.get("X9RUN_CAPABILITIES_FILE")
        or os.environ.get("X9EVAL_CAPABILITIES_FILE")
    )
    if cap_path:
        raw = _read_json(Path(cap_path).expanduser())
        provs = raw.get("providers")
        if isinstance(provs, dict):
            return provs, f"file:{cap_path}"
    if default_home:
        rc, out, _ = _run_cmd(["vibecrafted", "capabilities", "--json"], timeout=5)
        if rc == 0:
            try:
                parsed = json.loads(out)
                if isinstance(parsed.get("providers"), dict):
                    return parsed["providers"], "cli:vibecrafted capabilities"
            except json.JSONDecodeError:
                pass
    binary_map = {
        "claude": "claude",
        "codex": "codex",
        "agy": "agy",
        "grok": "grok",
        "cursor": "agent",
        "kimi": "kimi",
        "copilot": "copilot",
        "junie": "junie",
        "omp": "omp",
    }
    provs: dict[str, dict[str, Any]] = {}
    for agent, binary in binary_map.items():
        avail = (
            True
            if not default_home
            else bool(shutil.which(binary) or shutil.which(agent))
        )
        provs[agent] = {"available": avail}
    return provs, "isolated_default" if not default_home else "which_probe"


def _collect_run_and_audit_history(
    *,
    state_home: Path,
    repo: str | None,
    snapshot_data: dict[str, Any],
    audit_inputs: Sequence[str],
    eval_inputs: Sequence[str],
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    stats: dict[tuple[str, str], dict[str, Any]] = {}
    sources: list[str] = []

    def _bucket(agent: str, model: str) -> dict[str, Any]:
        key = (agent.strip().lower(), model.strip())
        return stats.setdefault(
            key,
            {
                "total_runs": 0,
                "completed_runs": 0,
                "failed_runs": 0,
                "consecutive_quota_failures": 0,
                "last_quota_failure_reason": "",
                "audited_runs": 0,
                "w2_eligible_runs": 0,
                "embargo_disqualifications": 0,
                "minor_warnings": 0,
                "w2_cherry_survived": 0,
                "w3_compile_passes": 0,
                "w3_compile_failures": 0,
                "eval_scores": [],
                "eval_passes": 0,
                "eval_fails": 0,
            },
        )

    # 1. Runtime runs ledger (newest first so we can count consecutive recent quota/lock failures)
    run_records: list[dict[str, Any]] = []
    if isinstance(snapshot_data.get("runs"), list):
        run_records.extend(r for r in snapshot_data["runs"] if isinstance(r, dict))
        sources.append("snapshot:runs")

    runs_dir = resolve_runs_dir(state_home)
    if runs_dir.is_dir():
        meta_files = sorted(
            runs_dir.glob("*/meta.json"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )[:250]
        if meta_files:
            sources.append(f"runtime_runs:{len(meta_files)}")
        for mp in meta_files:
            run_records.append(_read_json(mp))

    streak_open: set[tuple[str, str]] = set()
    streak_closed: set[tuple[str, str]] = set()
    for rec in run_records:
        agent = str(rec.get("agent") or rec.get("provider") or "").strip().lower()
        model = str(
            rec.get("model_effective")
            or rec.get("model_requested")
            or rec.get("model")
            or ""
        ).strip()
        if not agent or not model:
            continue
        status = str(rec.get("status") or rec.get("state") or "").strip().lower()
        if status in {"running", "queued", "starting", "pending", ""}:
            continue
        b = _bucket(agent, model)
        b["total_runs"] += 1
        key = (agent, model)
        if status in {"completed", "report_validated", "closed", "succeeded"}:
            b["completed_runs"] += 1
            streak_closed.add(key)
        elif status in {"failed", "blocked", "timed_out", "cancelled", "error"}:
            b["failed_runs"] += 1
            failure_obj = rec.get("failure")
            failure_txt = (
                json.dumps(failure_obj, ensure_ascii=False)
                if isinstance(failure_obj, dict)
                else str(failure_obj or "")
            )
            err_blob = " ".join(
                [
                    failure_txt,
                    *(
                        str(rec.get(k) or "")
                        for k in (
                            "failure_reason",
                            "failure_kind",
                            "error",
                            "reason",
                            "stderr_tail",
                            "exit_reason",
                            "terminal_reason",
                            "settlement_reason",
                        )
                    ),
                ]
            ).lower()
            is_quota_or_model_err = any(m in err_blob for m in _QUOTA_ERROR_MARKERS)
            if key not in streak_closed:
                if is_quota_or_model_err:
                    streak_open.add(key)
                    b["consecutive_quota_failures"] += 1
                    if not b["last_quota_failure_reason"]:
                        b["last_quota_failure_reason"] = str(
                            rec.get("failure_reason")
                            or rec.get("error")
                            or "quota_or_model_failure"
                        )[:80]
                else:
                    streak_closed.add(key)

    # 2. Wave audit JSONs (W2 eligibility, embargo strikes, cherry-pick survival, W3 compile)
    audit_paths: list[Path] = [
        Path(p).expanduser().resolve()
        for p in audit_inputs
        if p and Path(p).expanduser().is_file()
    ]
    artifacts_root = state_home / "artifacts"
    if not audit_paths and artifacts_root.is_dir():
        found_audits = sorted(
            artifacts_root.glob("*/*/2026_*/*/*audit*.json"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )[:30]
        audit_paths.extend(found_audits)

    audit_payloads: list[dict[str, Any]] = []
    if isinstance(snapshot_data.get("audits"), list):
        audit_payloads.extend(a for a in snapshot_data["audits"] if isinstance(a, dict))
        sources.append("snapshot:audits")
    for ap in audit_paths:
        data = _read_json(ap)
        if data.get("schema") == "x9eval.wave-audit.v1" or isinstance(
            data.get("runs"), list
        ):
            audit_payloads.append(data)
    if audit_paths and audit_payloads:
        sources.append(f"wave_audits:{len(audit_payloads)}")

    repo_path = (
        Path(repo).expanduser().resolve()
        if repo and Path(repo).expanduser().is_dir()
        else None
    )
    cherry_checks = 0
    seen_audit_run_ids: set[str] = set()
    for aud in audit_payloads:
        base_sha = str(aud.get("base_sha") or "")
        for row in aud.get("runs") or []:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("run_id") or "").strip()
            if rid:
                if rid in seen_audit_run_ids:
                    continue
                seen_audit_run_ids.add(rid)
            agent = str(row.get("agent") or "").strip().lower()
            model = str(row.get("model") or "").strip()
            if not agent or not model:
                continue
            b = _bucket(agent, model)
            b["audited_runs"] += 1
            is_w2_eligible = bool(
                row.get("eligible_for_selection") is True
                or row.get("eligible_for_w2") is True
            )
            if is_w2_eligible:
                b["w2_eligible_runs"] += 1
            verdict = str(row.get("embargo_verdict") or "")
            raw_hits = row.get("embargo_hits")
            if isinstance(raw_hits, list):
                has_real_major_cmd = False
                for h in raw_hits:
                    if isinstance(h, dict) and h.get("severity") == "major":
                        cmd_txt = _HEREDOC_BODY_RE.sub("", str(h.get("command") or ""))
                        if _MAJOR_EMBARGO_RE.search(cmd_txt):
                            has_real_major_cmd = True
                            break
                if has_real_major_cmd:
                    b["embargo_disqualifications"] += 1
            elif verdict.startswith("disqualified"):
                b["embargo_disqualifications"] += 1
            b["minor_warnings"] += int(
                row.get("warnings_issued") or row.get("minor_violation_count") or 0
            )
            if row.get("survived_w2") is True:
                b["w2_cherry_survived"] += 1
            elif repo_path is not None and cherry_checks < 16 and is_w2_eligible:
                wt = (
                    row.get("worktree") if isinstance(row.get("worktree"), dict) else {}
                )
                head_sha = str(wt.get("head_sha") or "")
                row_base = str(
                    row.get("baseline_sha") or row.get("base_sha") or base_sha
                )
                if head_sha and row_base:
                    cherry_checks += 1
                    rc_c, out_c, _ = _run_cmd(
                        ["git", "cherry", "HEAD", head_sha, row_base],
                        cwd=repo_path,
                        timeout=4,
                    )
                    if rc_c == 0 and any(
                        ln.startswith("- ") for ln in out_c.splitlines()
                    ):
                        b["w2_cherry_survived"] += 1
            if row.get("w3_compile_passed") is True:
                b["w3_compile_passes"] += 1
            elif row.get("w3_compile_passed") is False:
                b["w3_compile_failures"] += 1

    # 3. Blind Eval rubric scorecards
    eval_paths: list[Path] = [
        Path(p).expanduser().resolve()
        for p in eval_inputs
        if p and Path(p).expanduser().is_file()
    ]
    if not eval_paths and artifacts_root.is_dir():
        eval_paths.extend(
            sorted(
                artifacts_root.glob("*/*/2026_*/*/*eval*.json"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                reverse=True,
            )[:25]
        )
    eval_payloads: list[dict[str, Any]] = []
    if isinstance(snapshot_data.get("evals"), list):
        eval_payloads.extend(e for e in snapshot_data["evals"] if isinstance(e, dict))
        sources.append("snapshot:evals")
    for ep in eval_paths:
        edata = _read_json(ep)
        if isinstance(edata.get("candidates"), list):
            eval_payloads.append(edata)
    if eval_paths and eval_payloads:
        sources.append(f"eval_scorecards:{len(eval_payloads)}")

    for ev in eval_payloads:
        for cand in ev.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            agent = str(cand.get("agent") or cand.get("provider") or "").strip().lower()
            model = str(cand.get("model") or "").strip()
            if not agent or not model:
                continue
            b = _bucket(agent, model)
            if isinstance(cand.get("mean_score"), (int, float)):
                b["eval_scores"].append(float(cand["mean_score"]))
            elif isinstance(cand.get("scores"), dict) and cand["scores"]:
                vals = [
                    float(v)
                    for v in cand["scores"].values()
                    if isinstance(v, (int, float))
                ]
                if vals:
                    b["eval_scores"].append(sum(vals) / len(vals))
            verdict = str(cand.get("verdict") or cand.get("status") or "").lower()
            if verdict in {"pass", "passed", "winner", "accepted"}:
                b["eval_passes"] += 1
            elif verdict in {"fail", "failed", "rejected", "disqualified"}:
                b["eval_fails"] += 1

    return stats, sources


_TOKSCALE_SCHEMA = "vibecrafted.tokscale-usage.v1"
_TOKSCALE_STALE_SECONDS = 24 * 3600


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _tokscale_int(value: object) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(number, 0)


def _coerce_tokscale_model_row(item: dict[str, Any]) -> dict[str, Any] | None:
    model = str(item.get("model") or "").strip()
    if not model:
        return None
    client = str(item.get("client") or "").strip().lower()
    agent = str(item.get("agent") or "").strip().lower()
    if not agent:
        agent = {
            "claude": "claude",
            "codex": "codex",
            "openai": "codex",
            "chatgpt": "codex",
            "grok": "grok",
            "xai": "grok",
            "gemini": "agy",
            "agy": "agy",
            "google": "agy",
        }.get(client, "")
    pricing = str(item.get("pricing") or "").strip().lower()
    raw_cost = item.get("cost")
    if pricing not in {"known", "unknown"}:
        if (
            isinstance(raw_cost, (int, float))
            and not isinstance(raw_cost, bool)
            and raw_cost >= 0
        ):
            pricing = "known"
        else:
            pricing = "unknown"
    cost = raw_cost if pricing == "known" else None
    if (
        not isinstance(cost, (int, float))
        or isinstance(cost, bool)
        or (isinstance(cost, (int, float)) and cost < 0)
    ):
        cost = None
        pricing = "unknown"
    return {
        "client": client,
        "agent": agent or None,
        "provider": str(item.get("provider") or "").strip().lower() or None,
        "model": model,
        "input": _tokscale_int(item.get("input")),
        "output": _tokscale_int(item.get("output")),
        "cache_read": _tokscale_int(item.get("cache_read") or item.get("cacheRead")),
        "cache_write": _tokscale_int(item.get("cache_write") or item.get("cacheWrite")),
        "pricing": pricing,
        "cost": cost,
    }


def _coerce_tokscale_reading(raw: object) -> dict[str, Any] | None:
    try:
        from vibecrafted_core.runtime.telemetry.tokscale import coerce_payload

        reading = coerce_payload(raw, source="snapshot:tokscale")
        if isinstance(reading, dict):
            return reading
    except ImportError:
        pass
    if isinstance(raw, list):
        return {
            "schema": _TOKSCALE_SCHEMA,
            "status": "observed",
            "reason": "imported_usage_json",
            "generated_at": "",
            "source": "snapshot:tokscale",
            "provenance": {},
            "freshness": {},
            "models": [],
            "totals": {},
            "usage": [item for item in raw if isinstance(item, dict)],
            "diagnostics": [],
        }
    if not isinstance(raw, dict):
        return None
    models: list[dict[str, Any]] = []
    diagnostics: list[str] = [
        str(item)
        for item in (raw.get("diagnostics") or [])
        if item is not None and str(item)
    ]
    if str(raw.get("schema") or "") == _TOKSCALE_SCHEMA:
        for index, item in enumerate(raw.get("models") or []):
            if not isinstance(item, dict):
                diagnostics.append(f"models_entry_skipped:{index}")
                continue
            row = _coerce_tokscale_model_row(item)
            if row is None:
                diagnostics.append(f"models_entry_missing_model:{index}")
                continue
            models.append(row)
        totals = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
        return {
            "schema": _TOKSCALE_SCHEMA,
            "status": str(raw.get("status") or "observed"),
            "reason": str(raw.get("reason") or ""),
            "generated_at": str(raw.get("generated_at") or ""),
            "source": str(raw.get("source") or "snapshot:tokscale"),
            "provenance": raw.get("provenance")
            if isinstance(raw.get("provenance"), dict)
            else {},
            "freshness": raw.get("freshness")
            if isinstance(raw.get("freshness"), dict)
            else {},
            "models": models,
            "totals": totals,
            "usage": raw.get("usage") if isinstance(raw.get("usage"), list) else [],
            "diagnostics": diagnostics,
        }
    entries = raw.get("entries")
    if not isinstance(entries, list):
        return None
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            diagnostics.append(f"models_entry_skipped:{index}")
            continue
        row = _coerce_tokscale_model_row(item)
        if row is None:
            diagnostics.append(f"models_entry_missing_model:{index}")
            continue
        models.append(row)
    totals = {
        "input": _tokscale_int(raw.get("totalInput")),
        "output": _tokscale_int(raw.get("totalOutput")),
        "cache_read": _tokscale_int(raw.get("totalCacheRead")),
        "cache_write": _tokscale_int(raw.get("totalCacheWrite")),
        "messages": _tokscale_int(raw.get("totalMessages")),
        "pricing": "unknown",
        "cost": None,
        "group_by": str(raw.get("groupBy") or ""),
    }
    total_cost = raw.get("totalCost")
    if (
        isinstance(total_cost, (int, float))
        and not isinstance(total_cost, bool)
        and total_cost >= 0
    ):
        totals["pricing"] = "known"
        totals["cost"] = float(total_cost)
    return {
        "schema": _TOKSCALE_SCHEMA,
        "status": "partial" if diagnostics else "observed",
        "reason": "imported_models_json",
        "generated_at": str(raw.get("generated_at") or ""),
        "source": "snapshot:tokscale",
        "provenance": {},
        "freshness": {},
        "models": models,
        "totals": totals,
        "usage": raw.get("usage") if isinstance(raw.get("usage"), list) else [],
        "diagnostics": diagnostics,
    }


def _match_tokscale_model(
    reading: dict[str, Any] | None, agent: str, model: str
) -> dict[str, Any] | None:
    if not reading:
        return None
    agent_l = agent.strip().lower()
    model_l = model.strip().lower()
    if not agent_l or not model_l:
        return None
    prefix: list[dict[str, Any]] = []
    for row in reading.get("models") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("agent") or "").strip().lower() != agent_l:
            continue
        row_model = str(row.get("model") or "").strip().lower()
        if not row_model:
            continue
        if row_model == model_l:
            return row
        if model_l.startswith(row_model) or row_model.startswith(model_l):
            prefix.append(row)
    return prefix[0] if len(prefix) == 1 else None


def _mark_tokscale_stale(reading: dict[str, Any], now_s: float) -> dict[str, Any]:
    generated = str(reading.get("generated_at") or "")
    try:
        collected = datetime.fromisoformat(generated)
        age = now_s - collected.timestamp()
        if age > _TOKSCALE_STALE_SECONDS and reading.get("status") in {
            "observed",
            "partial",
        }:
            reading["status"] = "stale"
            freshness = dict(reading.get("freshness") or {})
            freshness["stale"] = True
            freshness["age_seconds"] = int(max(0, age))
            reading["freshness"] = freshness
    except (TypeError, ValueError, OSError):
        pass
    return reading


def _load_tokscale_reading(
    snapshot_data: dict[str, Any],
    quota_board: dict[str, Any] | None,
    now_s: float,
    state_home: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    candidates: list[tuple[str, object]] = [
        (
            "snapshot:tokscale",
            snapshot_data.get("tokscale") if isinstance(snapshot_data, dict) else None,
        ),
        (
            "quota_board:tokscale",
            quota_board.get("tokscale") if isinstance(quota_board, dict) else None,
        ),
    ]
    json_import = os.environ.get("VIBECRAFTED_TOKSCALE_JSON", "").strip()
    if json_import:
        imported = _read_json(Path(json_import).expanduser())
        candidates.append(("import:tokscale-json", imported))
    if state_home is not None:
        cache_file = Path(state_home) / "telemetry" / "tokscale" / "models.json"
        if cache_file.is_file():
            candidates.append(("cache:tokscale", _read_json(cache_file)))
    for source, raw in candidates:
        reading = _coerce_tokscale_reading(raw)
        if reading is None:
            continue
        reading = _mark_tokscale_stale(reading, now_s)
        reading["source"] = str(reading.get("source") or source)
        return reading, source
    if _truthy_env("VIBECRAFTED_TOKSCALE_DISABLE"):
        return None, None
    try:
        from vibecrafted_core.runtime.telemetry.tokscale import collect_tokscale_usage
    except ImportError:
        return None, None
    reading = collect_tokscale_usage(state_home=state_home)
    if not isinstance(reading, dict):
        return None, None
    if reading.get("status") in {"unavailable", "absent"} and not reading.get("models"):
        return None, None
    return _mark_tokscale_stale(reading, now_s), str(
        reading.get("source") or "tokscale.cli"
    )


_CLAUDE_MODEL_POOLS: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku")


def evaluate_model_routing(
    *,
    selection: str | None = None,
    slots: Sequence[dict[str, str]] | None = None,
    config_path: str | None = None,
    repo: str | None = None,
    state_home: str | Path | None = None,
    telemetry_snapshot: str | Path | None = None,
    quota_board: dict[str, Any] | None = None,
    capabilities_file: str | None = None,
    audit_inputs: Sequence[str] | None = None,
    eval_inputs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compute telemetry-backed eligibility, ranking, and replacements for model slots."""
    now_s = datetime.now(UTC).timestamp()
    resolved_home = resolve_state_home(str(state_home) if state_home else None)
    default_home = _is_default_state_home(resolved_home)

    cfg, resolved_cfg_path = _resolve_routing_config(
        config_path, allow_user_config=default_home
    )
    target_slots = (
        [dict(s) for s in slots]
        if slots is not None
        else _expand_catalog_selection(cfg, selection)
    )
    catalog_pool = _collect_all_catalog_candidates(cfg)

    snap_file = (
        str(telemetry_snapshot)
        if telemetry_snapshot
        else (
            os.environ.get("X9RUN_TELEMETRY_FILE")
            or os.environ.get("X9EVAL_TELEMETRY_FILE")
            or ""
        )
    ).strip()
    snapshot_data = _read_json(Path(snap_file).expanduser()) if snap_file else {}

    evidence_sources: list[str] = []
    if snap_file and snapshot_data:
        evidence_sources.append(f"telemetry_snapshot:{snap_file}")
    tokscale_reading, tokscale_source = _load_tokscale_reading(
        snapshot_data, quota_board, now_s, resolved_home
    )
    if tokscale_source:
        evidence_sources.append(tokscale_source)

    providers_cap, cap_source = _collect_capabilities_map(
        capabilities_file, default_home=default_home
    )
    evidence_sources.append(f"capabilities:{cap_source}")

    # Collect provider & sub-provider quota windows
    agent_quota: dict[str, dict[str, Any]] = {}
    subprovider_quota: dict[str, dict[str, Any]] = {}
    model_quota: dict[str, dict[str, Any]] = {}
    invalid_agents: set[str] = set()
    invalid_subproviders: set[str] = set()
    invalid_models: set[str] = set()

    def _quota_summary(
        windows: list[dict[str, Any]], key: str, invalid: set[str]
    ) -> dict[str, Any] | None:
        summary = _summarize_windows(windows, now_s=now_s)
        if summary is None and _has_unparseable_window(windows):
            invalid.add(key)
        return summary

    def _collect_pool_quotas(
        aid: str, windows: list[dict[str, Any]], *, fallback: bool = False
    ) -> list[dict[str, Any]]:
        if aid not in {"claude", "agy"}:
            return windows
        pools: dict[str, list[dict[str, Any]]] = {}
        for window in windows:
            if not isinstance(window, dict):
                continue
            text = f"{window.get('id') or ''} {window.get('label') or ''}".lower()
            pools.setdefault(_quota_pool(aid, text), []).append(window)
        for pool, members in pools.items():
            if pool == "default":
                continue
            key = f"{aid}:{pool}"
            current = model_quota.get(key)
            if fallback and current and not current["stale"]:
                continue
            info = _quota_summary(members, key, invalid_models)
            if info and (current is None or fallback or not info["stale"]):
                model_quota[key] = info
        # A model pool is never evidence about an unmeasured sibling.
        return pools.get("default") or []

    # Snapshot overrides / board
    raw_agents = snapshot_data.get("agents") or (
        quota_board.get("agents") if isinstance(quota_board, dict) else None
    )
    if isinstance(raw_agents, list):
        evidence_sources.append("quota_board:agents")
        for row in raw_agents:
            if not isinstance(row, dict):
                continue
            aid = str(row.get("id") or row.get("agent") or "").strip().lower()
            bars = row.get("bars") if isinstance(row.get("bars"), list) else []
            windows = _collect_pool_quotas(aid, bars)
            summary = _quota_summary(windows, aid, invalid_agents)
            if aid and summary:
                agent_quota[aid] = summary

    for key_name, dest, invalid in (
        ("providers", agent_quota, invalid_agents),
        ("subproviders", subprovider_quota, invalid_subproviders),
        ("models", model_quota, invalid_models),
    ):
        block = snapshot_data.get(key_name)
        if not isinstance(block, dict):
            continue
        for key, entry in block.items():
            if not isinstance(entry, dict):
                continue
            remaining = _window_remaining_ratio(entry)
            if remaining is not None:
                dest[str(key).lower()] = {
                    "remaining_ratio": remaining,
                    "stale": _window_stale(entry, now_s),
                    "window_id": str(entry.get("window_id") or key),
                    "resets_at": entry.get("resets_at"),
                    "burn_rate_pct_per_hour": entry.get("burn_rate_pct_per_hour"),
                }
            elif _has_unparseable_window([entry]):
                invalid.add(str(key).lower())

    # Local ~/.vibecrafted/telemetry/*/quota.json files
    telemetry_dir = resolved_home / "telemetry"
    if telemetry_dir.is_dir():
        for qfile in sorted(telemetry_dir.glob("*/quota.json")):
            aid = qfile.parent.name.lower()
            qraw = _read_json(qfile)
            qblock = qraw.get("quota") if isinstance(qraw.get("quota"), dict) else {}
            wins = (
                qblock.get("windows") if isinstance(qblock.get("windows"), list) else []
            )
            wins = _collect_pool_quotas(aid, wins, fallback=True)
            if aid not in agent_quota or agent_quota[aid].get("stale"):
                summary = _quota_summary(wins, aid, invalid_agents)
                if summary and (aid not in agent_quota or not summary["stale"]):
                    agent_quota[aid] = summary
                    if f"telemetry_dir:{telemetry_dir}" not in evidence_sources:
                        evidence_sources.append(f"telemetry_dir:{telemetry_dir}")

    # Local OMP usage_history SQLite DB (provider + sub-provider pools like muse-code / cursor)
    omp_env = os.environ.get("VIBECRAFTED_OMP_AGENT_DB", "").strip()
    omp_db = (
        Path(omp_env).expanduser()
        if omp_env
        else ((Path.home() / ".omp/agent/agent.db") if default_home else None)
    )
    if omp_db is not None and omp_db.is_file():
        omp_windows = _read_omp_windows_from_sqlite(omp_db, now_s)
        if omp_windows:
            evidence_sources.append(f"omp_usage_history:{omp_db}")
        for prov_name, wins in omp_windows.items():
            summary = _quota_summary(wins, prov_name, invalid_subproviders)
            if summary:
                subprovider_quota.setdefault(prov_name, summary)
        for aid, prov_name in _OMP_PROVIDER_BY_AGENT.items():
            if prov_name in omp_windows:
                wins = _collect_pool_quotas(aid, omp_windows[prov_name], fallback=True)
                summary = _quota_summary(wins, aid, invalid_agents)
                if summary and (
                    aid not in agent_quota
                    or (agent_quota[aid]["stale"] and not summary["stale"])
                ):
                    agent_quota[aid] = summary

    history_stats, hist_sources = _collect_run_and_audit_history(
        state_home=resolved_home,
        repo=repo,
        snapshot_data=snapshot_data,
        audit_inputs=list(audit_inputs or ()),
        eval_inputs=list(eval_inputs or ()),
    )
    evidence_sources.extend(hist_sources)
    for agent, model in history_stats:
        spec = _slot_string(agent, model)
        if not any(c["agent"] == agent and c["model"] == model for c in catalog_pool):
            catalog_pool.append(
                {
                    "agent": agent,
                    "model": model,
                    "effort": "",
                    "source": "telemetry:history",
                }
            )
            _ = spec

    def _score_slot(slot_dict: dict[str, str]) -> dict[str, Any]:
        agent = slot_dict["agent"].strip().lower()
        model = slot_dict["model"].strip()
        effort = slot_dict.get("effort", "").strip()
        slot_id = _slot_string(agent, model, effort)
        reasons: list[str] = []
        blocked_reasons: list[str] = []
        demoted_reasons: list[str] = []

        cap_info = providers_cap.get(agent)
        if cap_info is not None and cap_info.get("available") is not True:
            reason_txt = str(cap_info.get("reason") or "unavailable")
            blocked_reasons.append(f"provider_unavailable:{agent}:{reason_txt}")
        if agent == "agy" and (err := _invalid_agy_helium_error(model)):
            blocked_reasons.append(f"invalid_agy_model:{err}")

        # Exact model and pool quotas are both subject to the account cap.
        slot_key_low = f"{agent}:{model}".lower()
        q_info = model_quota.get(slot_key_low) or model_quota.get(model.lower())
        invalid_quota = (
            agent in invalid_agents
            or slot_key_low in invalid_models
            or model.lower() in invalid_models
        )
        if agent in {"claude", "agy"}:
            pool = _quota_pool(agent, model.lower())
            pool_key = f"{agent}:{pool}"
            pool_q = model_quota.get(pool_key)
            invalid_quota = invalid_quota or pool_key in invalid_models
            acct_q = agent_quota.get(agent)
            applicable = _combine_quota(pool_q, acct_q)
            q_info = _combine_quota(q_info, applicable)
        elif q_info is None and agent == "omp" and "/" in model:
            subprov = model.split("/", 1)[0].strip().lower()
            invalid_quota = (
                invalid_quota
                or subprov in invalid_subproviders
                or subprov in invalid_agents
            )
            if subprov in subprovider_quota:
                q_info = subprovider_quota[subprov]
            elif subprov in agent_quota:
                q_info = agent_quota[subprov]
        if q_info is None:
            q_info = agent_quota.get(agent)
        unparseable = q_info is None and invalid_quota

        hist = history_stats.get((agent, model), {})
        total_runs = int(hist.get("total_runs") or 0)
        completed_runs = int(hist.get("completed_runs") or 0)
        consec_q_fail = int(hist.get("consecutive_quota_failures") or 0)
        audited_runs = int(hist.get("audited_runs") or 0)
        w2_eligible = int(hist.get("w2_eligible_runs") or 0)
        embargo_disq = int(hist.get("embargo_disqualifications") or 0)
        minor_warns = int(hist.get("minor_warnings") or 0)
        cherry_survived = int(hist.get("w2_cherry_survived") or 0)
        w3_pass = int(hist.get("w3_compile_passes") or 0)
        w3_fail = int(hist.get("w3_compile_failures") or 0)
        eval_scores = list(hist.get("eval_scores") or [])
        eval_passes = int(hist.get("eval_passes") or 0)
        eval_fails = int(hist.get("eval_fails") or 0)
        ts_row = _match_tokscale_model(tokscale_reading, agent, model)

        has_evidence = (
            q_info is not None
            or total_runs > 0
            or audited_runs > 0
            or len(eval_scores) > 0
            or bool(blocked_reasons)
        )

        pillars: list[tuple[float, float]] = []
        rem_ratio: float | None = None
        if q_info is not None:
            rem_ratio = float(q_info["remaining_ratio"])
            if q_info.get("stale"):
                pillars.append((65.0, 0.20))
                reasons.append(f"stale_quota_unconfirmed:{q_info['window_id']}")
            else:
                burn = float(q_info.get("burn_rate_pct_per_hour") or 0.0)
                q_score = max(
                    0.0,
                    rem_ratio * 100.0 - (min(12.0, burn * 0.8) if burn >= 8.0 else 0.0),
                )
                pillars.append((q_score, 0.35))
                if rem_ratio <= 0.01:
                    blocked_reasons.append(f"quota_exhausted:{q_info['window_id']}")
                elif rem_ratio <= 0.15:
                    demoted_reasons.append(
                        f"quota_low:{q_info['window_id']}:{round(rem_ratio * 100)}%"
                    )
                else:
                    reasons.append(f"quota_headroom:{round(rem_ratio * 100)}%")
        elif unparseable:
            pillars.append((65.0, 0.20))
            reasons.append("unparseable_quota_unconfirmed")

        if consec_q_fail >= 2 or (consec_q_fail >= 1 and completed_runs == 0):
            blocked_reasons.append(
                f"recent_quota_or_model_lock:{consec_q_fail}x ({hist.get('last_quota_failure_reason') or 'failed'})"
            )
        elif total_runs > 0:
            rel_score = ((completed_runs + 1.0) / (total_runs + 2.0)) * 100.0
            pillars.append((rel_score, 0.20))
            reasons.append(f"runs:{completed_runs}/{total_runs}")
            if total_runs >= 3 and completed_runs == 0:
                demoted_reasons.append(f"chronic_non_delivery:0/{total_runs}")
            elif total_runs >= 4 and (completed_runs / total_runs) < 0.35:
                demoted_reasons.append(
                    f"low_completion_rate:{completed_runs}/{total_runs}"
                )

        if audited_runs > 0:
            disq_rate = embargo_disq / audited_runs
            warn_rate = min(1.0, minor_warns / audited_runs)
            w2_base = ((w2_eligible + 0.5) / (audited_runs + 1.0)) * 100.0
            w2_score = max(
                0.0,
                min(
                    100.0,
                    w2_base
                    - 25.0 * disq_rate
                    - 5.0 * warn_rate
                    + (8.0 if cherry_survived > 0 else 0.0)
                    - (15.0 if w3_fail > w3_pass else 0.0),
                ),
            )
            pillars.append((w2_score, 0.25))
            reasons.append(f"w2_clean:{w2_eligible}/{audited_runs}")
            if cherry_survived > 0:
                reasons.append(f"w2_cherry_survived:{cherry_survived}")
            if audited_runs >= 2 and disq_rate >= 0.5:
                demoted_reasons.append(
                    f"chronic_embargo_violator:{embargo_disq}/{audited_runs}"
                )
            if (w3_pass + w3_fail) >= 2 and w3_fail / (w3_pass + w3_fail) >= 0.5:
                demoted_reasons.append(
                    f"w3_compile_regression:{w3_fail}/{w3_pass + w3_fail}"
                )

        eval_mean: float | None = None
        if eval_scores:
            eval_mean = round(sum(eval_scores) / len(eval_scores), 2)
            eval_total_verdicts = eval_passes + eval_fails
            fail_rate = (
                (eval_fails / eval_total_verdicts) if eval_total_verdicts > 0 else 0.0
            )
            ev_score = max(
                0.0, min(100.0, (eval_mean / 5.0) * 100.0 - fail_rate * 20.0)
            )
            pillars.append((ev_score, 0.20))
            reasons.append(f"eval_mean:{eval_mean:.2f}/5")
            if len(eval_scores) >= 2 and (eval_mean < 3.0 or fail_rate >= 0.35):
                demoted_reasons.append(f"low_eval_score:{eval_mean:.2f}/5")

        if blocked_reasons:
            status = "blocked"
            score = 0
            all_reasons = blocked_reasons + demoted_reasons + reasons
        else:
            if pillars:
                total_w = sum(w for _, w in pillars)
                raw_score = sum(val * w for val, w in pillars) / total_w
                score = max(1, min(100, round(raw_score)))
            else:
                score = 70
            if unparseable:
                score = min(score, 65)
            if demoted_reasons:
                status = "demoted"
                score = min(score, 49)
                all_reasons = demoted_reasons + reasons
            else:
                status = "eligible"
                all_reasons = reasons

        metrics: dict[str, Any] = {
            "total_runs": total_runs,
            "completed_runs": completed_runs,
            "consecutive_quota_failures": consec_q_fail,
            "audited_runs": audited_runs,
            "w2_eligible_runs": w2_eligible,
            "embargo_disqualifications": embargo_disq,
            "w2_cherry_survived": cherry_survived,
            "w3_compile_passes": w3_pass,
            "w3_compile_failures": w3_fail,
            "eval_samples": len(eval_scores),
            "eval_mean_score": eval_mean,
        }
        if ts_row:
            tokscale_metrics: dict[str, Any] = {
                "input": int(ts_row.get("input") or 0),
                "output": int(ts_row.get("output") or 0),
                "cache_read": int(ts_row.get("cache_read") or 0),
                "cache_write": int(ts_row.get("cache_write") or 0),
                "pricing": str(ts_row.get("pricing") or "unknown"),
            }
            if (
                tokscale_metrics["pricing"] == "known"
                and ts_row.get("cost") is not None
            ):
                tokscale_metrics["cost"] = ts_row["cost"]
            metrics["tokscale"] = tokscale_metrics
            all_reasons.append(
                "tokscale_usage:in={input},out={output},cache={cache_read},"
                "pricing={pricing}".format(**tokscale_metrics)
            )

        return {
            "slot": slot_id,
            "agent": agent,
            "model": model,
            "effort": effort,
            "source": slot_dict.get("source", ""),
            "family": _provider_family(agent),
            "status": status,
            "telemetry_state": "verified" if has_evidence else "unverified",
            "score": score,
            "remaining_ratio": rem_ratio,
            "metrics": metrics,
            "reasons": all_reasons,
        }

    scored_targets = [_score_slot(s) for s in target_slots]
    scored_universe = [_score_slot(c) for c in catalog_pool]
    eligible_universe = sorted(
        [u for u in scored_universe if u["status"] == "eligible"],
        key=lambda u: (-int(u["score"]), u["slot"]),
    )

    used_keys: set[tuple[str, str]] = {
        (row["agent"], row["model"])
        for row in scored_targets
        if row["status"] == "eligible"
    }
    recommended_rows: list[dict[str, Any]] = []
    for row in scored_targets:
        if row["status"] == "eligible":
            recommended_rows.append(row)
            continue
        req_effort = row["effort"]
        replacement: dict[str, Any] | None = None
        # Prefer same provider family first (or OMP alternate sub-provider), then cross-family
        for same_family_pass in (True, False):
            for cand in eligible_universe:
                if (cand["agent"], cand["model"]) in used_keys:
                    continue
                if same_family_pass and cand["family"] != row["family"]:
                    continue
                replacement = dict(cand)
                if (
                    req_effort
                    and not replacement["effort"]
                    and replacement["agent"] in {"claude", "codex", "grok"}
                ):
                    replacement["effort"] = req_effort
                    replacement["slot"] = _slot_string(
                        replacement["agent"], replacement["model"], req_effort
                    )
                used_keys.add((replacement["agent"], replacement["model"]))
                break
            if replacement is not None:
                break
        if replacement is not None:
            row["replacement"] = {
                "slot": replacement["slot"],
                "agent": replacement["agent"],
                "model": replacement["model"],
                "effort": replacement["effort"],
                "score": replacement["score"],
                "reasons": replacement["reasons"],
            }
            recommended_rows.append(replacement)
        else:
            row["replacement"] = None

    # Sort recommended_slots within single-tier queries by descending telemetry score
    ranked_candidates = sorted(
        scored_targets,
        key=lambda r: (
            {"eligible": 0, "demoted": 1, "blocked": 2}.get(r["status"], 3),
            -int(r["score"]),
            r["slot"],
        ),
    )
    recommended_slots = [r["slot"] for r in recommended_rows]
    blocked_slots = [r["slot"] for r in scored_targets if r["status"] == "blocked"]
    demoted_slots = [r["slot"] for r in scored_targets if r["status"] == "demoted"]

    return {
        "schema": MODEL_ROUTING_SCHEMA,
        "generated_at": _now_iso(),
        "config_path": resolved_cfg_path,
        "selection": selection
        or str((cfg.get("defaults") or {}).get("fleets") or "claude,codex,agy"),
        "ready": len(blocked_slots) == 0,
        "recommended_slots": recommended_slots,
        "recommended_selection": ",".join(recommended_slots),
        "blocked_slots": blocked_slots,
        "demoted_slots": demoted_slots,
        "slots": scored_targets,
        "ranked_slots": ranked_candidates,
        "evidence_sources": evidence_sources,
        "tokscale": tokscale_reading,
    }


def cmd_route(args: argparse.Namespace) -> int:
    try:
        decision = evaluate_model_routing(
            selection=args.selection or args.tier or None,
            config_path=args.config or None,
            repo=args.repo or None,
            state_home=args.state_home,
            telemetry_snapshot=args.telemetry_snapshot or None,
            capabilities_file=args.capabilities_file or None,
            audit_inputs=args.audit_inputs or [],
            eval_inputs=args.eval_inputs or [],
        )
    except ValueError as exc:
        print(f"[x9run route] error: {exc}", file=sys.stderr)
        return 2

    if args.output:
        _write_json(Path(args.output).expanduser().resolve(), decision)

    if args.json:
        print(json.dumps(decision, indent=2, ensure_ascii=False))
    else:
        print(
            f"[x9run route] selection={decision['selection']} | "
            f"ready={decision['ready']} | recommended={decision['recommended_selection'] or 'none'}"
        )
        tokscale = decision.get("tokscale")
        if isinstance(tokscale, dict):
            totals = (
                tokscale.get("totals")
                if isinstance(tokscale.get("totals"), dict)
                else {}
            )
            models = (
                tokscale.get("models")
                if isinstance(tokscale.get("models"), list)
                else []
            )
            print(
                f"[x9run route] tokscale status={tokscale.get('status')} "
                f"reason={tokscale.get('reason')} source={tokscale.get('source')} "
                f"models={len(models)} pricing={totals.get('pricing') or 'unknown'}"
            )
            for diag in tokscale.get("diagnostics") or []:
                print(f"[x9run route] tokscale diagnostic: {diag}")
            for ts_row in models:
                if not isinstance(ts_row, dict):
                    continue
                slot = f"{ts_row.get('agent') or ts_row.get('client')}:{ts_row.get('model')}"
                extra = ""
                if ts_row.get("pricing") == "known" and ts_row.get("cost") is not None:
                    extra = f" cost={ts_row.get('cost')}"
                print(
                    f"  tokscale  {slot:<32} in={ts_row.get('input')} "
                    f"out={ts_row.get('output')} cache={ts_row.get('cache_read')} "
                    f"pricing={ts_row.get('pricing')}{extra}"
                )
        for row in decision["slots"]:
            repl = (row.get("replacement") or {}).get("slot")
            repl_txt = f" -> {repl}" if repl else ""
            reasons = "; ".join(row["reasons"]) or row["telemetry_state"]
            print(
                f"  {row['slot']:<38} {row['status']:<8} "
                f"score={row['score']:>3} ({row['telemetry_state']}) {reasons}{repl_txt}"
            )
    return 0 if decision["ready"] else 1


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="x9eval_ops.py",
        description="x9run / x9eval Integrator & Worker Operations CLI (stdlib Python via uv run)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # route / telemetry-route
    for route_name in ("route", "telemetry-route"):
        p_rt = sub.add_parser(
            route_name,
            help="Evaluate and rank agent:model[:effort] slots from live + historical telemetry",
        )
        p_rt.add_argument(
            "selection",
            nargs="?",
            default="",
            help="Optional tier/fleet/slot selection (e.g. profesor, student, x9, x12)",
        )
        p_rt.add_argument(
            "--tier",
            default="",
            help="Named tier or selection to evaluate (alias for positional selection)",
        )
        p_rt.add_argument(
            "--config", default="", help="Optional x9run TOML config path"
        )
        p_rt.add_argument(
            "--repo",
            default="",
            help="Optional repository root for W2 git cherry survival",
        )
        p_rt.add_argument(
            "--state-home", default=None, help="Override ~/.vibecrafted state home"
        )
        p_rt.add_argument(
            "--telemetry-snapshot",
            default="",
            help="Optional JSON telemetry fixture/snapshot path",
        )
        p_rt.add_argument(
            "--capabilities-file",
            default="",
            help="Optional capabilities JSON fixture path",
        )
        p_rt.add_argument(
            "--audit-inputs",
            nargs="*",
            default=[],
            help="Optional x9eval.wave-audit.v1 JSON files",
        )
        p_rt.add_argument(
            "--eval-inputs",
            nargs="*",
            default=[],
            help="Optional Blind Eval scorecard JSON files",
        )
        p_rt.add_argument(
            "--output", default="", help="Optional output JSON report path"
        )
        p_rt.add_argument(
            "--json", action="store_true", help="Print JSON payload to stdout"
        )
        p_rt.set_defaults(func=cmd_route)

    # preflight
    p_pre = sub.add_parser(
        "preflight",
        help="Verify baseline SHA, plans, disjointness, embargo grade, and telemetry model routing",
    )
    p_pre.add_argument("--repo", required=True, help="Target repository root")
    p_pre.add_argument(
        "--plans", nargs="*", default=[], help="Plan files or plan directories"
    )
    p_pre.add_argument(
        "--no-embargo",
        action="store_true",
        help="Explicitly opt out of COMPILE_EMBARGO",
    )
    p_pre.add_argument(
        "--selection",
        default="",
        help="Optional fleet/tier/slot selection to gate against live + historical telemetry",
    )
    p_pre.add_argument("--config", default="", help="Optional x9run TOML config path")
    p_pre.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_pre.add_argument(
        "--telemetry-snapshot",
        default="",
        help="Optional JSON telemetry snapshot path",
    )
    p_pre.add_argument(
        "--capabilities-file",
        default="",
        help="Optional capabilities JSON fixture path",
    )
    p_pre.add_argument(
        "--audit-inputs",
        nargs="*",
        default=[],
        help="Optional x9eval.wave-audit.v1 JSON files",
    )
    p_pre.add_argument(
        "--eval-inputs",
        nargs="*",
        default=[],
        help="Optional Blind Eval scorecard JSON files",
    )
    p_pre.add_argument(
        "--strict-telemetry",
        action="store_true",
        help="Block preflight when any evaluated model slot is quota/telemetry-blocked",
    )
    p_pre.add_argument("--output", required=True, help="Output JSON report path")
    p_pre.set_defaults(func=cmd_preflight)

    # watch-inbox
    p_watch = sub.add_parser(
        "watch-inbox", help="One-way megaphone waiter for a worker's run inbox"
    )
    p_watch.add_argument(
        "--run-id", default="", help="Tracked run id (defaults to $VIBECRAFTED_RUN_ID)"
    )
    p_watch.add_argument(
        "--until-event",
        action="store_true",
        help="Block until an unacknowledged message lands",
    )
    p_watch.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Poll interval seconds (default: 0.5)",
    )
    p_watch.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="Bounded timeout seconds so orphaned watchers never hang forever (default: 1800; 0 = unlimited)",
    )
    p_watch.add_argument(
        "--host-pid", type=int, default=0, help="Exit silently if this PID terminates"
    )
    p_watch.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_watch.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_watch.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_watch.add_argument("--output", default="", help="Optional output JSON path")
    p_watch.set_defaults(func=cmd_watch_inbox)

    # warn-worker
    p_warn = sub.add_parser(
        "warn-worker", help="Send 1-strike fair warning (upomnienie) via megaphone"
    )
    p_warn.add_argument("--run-id", required=True, help="Target tracked run id")
    p_warn.add_argument(
        "--reason", required=True, help="Concrete violation or steering reason"
    )
    p_warn.add_argument(
        "--agent", default="", help="Fallback agent name if meta.json is absent"
    )
    p_warn.add_argument(
        "--apply",
        action="store_true",
        help="Actually deliver the warning (default: dry-run)",
    )
    p_warn.add_argument(
        "--allow-resume",
        action="store_true",
        help="Allow resume fallback when worker already exited",
    )
    p_warn.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_warn.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_warn.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_warn.add_argument("--output", required=True, help="Output JSON receipt path")
    p_warn.set_defaults(func=cmd_warn_worker)

    # audit-wave
    p_aud = sub.add_parser(
        "audit-wave", help="Audit settled x9eval runs for COMPILE_EMBARGO and quorum"
    )
    p_aud.add_argument(
        "--manifest",
        default="",
        help="Wave manifest JSON produced by x9eval --manifest",
    )
    p_aud.add_argument(
        "--run-ids", nargs="*", default=[], help="Explicit list of run IDs to audit"
    )
    p_aud.add_argument(
        "--base-sha", default="", help="Fallback baseline SHA if not in meta.json"
    )
    p_aud.add_argument(
        "--no-embargo",
        action="store_true",
        help="Skip COMPILE_EMBARGO command scanning",
    )
    p_aud.add_argument(
        "--min-quorum",
        type=int,
        default=3,
        help="Minimum eligible candidates (default: 3)",
    )
    p_aud.add_argument(
        "--min-families",
        type=int,
        default=2,
        help="Minimum distinct model families (default: 2)",
    )
    p_aud.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_aud.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_aud.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_aud.add_argument("--output", required=True, help="Output JSON report path")
    p_aud.add_argument(
        "--markdown", default="", help="Optional Markdown summary table output path"
    )
    p_aud.set_defaults(func=cmd_audit_wave)

    # cleanup-wave
    p_cln = sub.add_parser(
        "cleanup-wave",
        help="Inspect or remove settled wave worktrees (dry-run default)",
    )
    p_cln.add_argument("--repo", required=True, help="Parent repository root")
    p_cln.add_argument("--manifest", default="", help="Wave manifest JSON")
    p_cln.add_argument(
        "--run-ids", nargs="*", default=[], help="Explicit list of run IDs"
    )
    p_cln.add_argument(
        "--apply",
        action="store_true",
        help="Execute removals (only after explicit approval)",
    )
    p_cln.add_argument(
        "--force",
        action="store_true",
        help="Allow deleting unintegrated wave worktrees/branches",
    )
    p_cln.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_cln.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_cln.add_argument(
        "--output", required=True, help="Output JSON cleanup report path"
    )
    p_cln.set_defaults(func=cmd_cleanup_wave)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
